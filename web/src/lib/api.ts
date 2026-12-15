// Typed fetch helper. Reads NEXT_PUBLIC_API_URL (default http://localhost:8000).
// With NEXT_PUBLIC_USE_MOCKS=1 it answers from web/mock/*.json (+ mock-extra.ts) instead.
// No business maths here or anywhere in the browser.
import { mockCosting } from "./mock-costing";
import approvalsMock from "../../mock/approvals.json";
import enquiryResultMock from "../../mock/enquiry_result.json";
import ratesMock from "../../mock/rates.json";
import runStepsMock from "../../mock/run_steps.json";
import { mockAlerts, mockExtraSteps, mockMarket, mockOutbox, mockParties, mockRuns, mockUnconfirmedRates } from "./mock-extra";
import {
  MockSimError,
  type MockWorld,
  mockDecide,
  mockDecideManual,
  mockManualSent,
  mockSimulateButton,
  mockSimulateMessage,
  mockSubmit,
  mockWhatsAppLink,
} from "./mock-simulate";
import type { AgentStep, ApprovalRequest, Capabilities, ConfirmOut, DecideOut, QuoteRow, RateRow } from "./types";

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/$/, "");
export const USE_MOCKS = process.env.NEXT_PUBLIC_USE_MOCKS === "1";
// Mocks only: NEXT_PUBLIC_MOCK_MODE=manual rehearses Assisted WhatsApp; anything else answers as the simulated demo.
const MOCK_MANUAL = process.env.NEXT_PUBLIC_MOCK_MODE === "manual";

// status 0 = the API could not be reached (the request may or may not have arrived); -1 = no answer in time.
export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

// Long agent work (an imported message or an owner instruction: 11-41 s observed with live Gemini).
export const AGENT_TIMEOUT_MS = 180_000;

// Set by AuthProvider when sign-in is on: the bearer token for every call, and what to do on a 401.
type AuthHooks = { token: () => Promise<string | null>; unauthorized: () => void };
let authHooks: AuthHooks | null = null;
export function setAuthHooks(h: AuthHooks | null) {
  authHooks = h;
}
async function authHeader(): Promise<Record<string, string>> {
  const t = authHooks ? await authHooks.token() : null;
  return t ? { Authorization: `Bearer ${t}` } : {};
}
function checkAuth(res: Response) {
  if (res.status === 401) authHooks?.unauthorized();
}

async function readError(res: Response): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body?.detail === "string") return body.detail;
    if (Array.isArray(body?.detail)) return body.detail.map((d: { msg?: string }) => d.msg).join("; ");
    return JSON.stringify(body);
  } catch {
    return res.statusText || `HTTP ${res.status}`;
  }
}

async function request<T>(method: string, path: string, body?: unknown, timeoutMs?: number): Promise<T> {
  if (USE_MOCKS) return mockRequest<T>(method, path, body);
  const abort = timeoutMs ? new AbortController() : null;
  const timer = abort ? setTimeout(() => abort.abort(), timeoutMs) : null;
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      method,
      headers: { ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...(await authHeader()) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      cache: "no-store",
      signal: abort?.signal,
    });
  } catch {
    if (abort?.signal.aborted)
      throw new ApiError(-1, `No answer from the API within ${Math.round((timeoutMs ?? 0) / 1000)} s.`);
    throw new ApiError(0, `Cannot reach the API at ${API_URL}. Is it running?`);
  } finally {
    if (timer) clearTimeout(timer);
  }
  checkAuth(res);
  if (!res.ok) throw new ApiError(res.status, await readError(res));
  return (await res.json()) as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body ?? {}),
  /** A POST that runs the agent: waits up to AGENT_TIMEOUT_MS, then fails with status -1 (outcome unknown). */
  postLong: <T>(path: string, body: unknown) => request<T>("POST", path, body, AGENT_TIMEOUT_MS),
  postAudio,
};

/** POST /assisted/import-audio: the file's bytes as the raw body (no multipart), sender and request id in the query.
 *  Transcription and the agent run take a while: same timeout as postLong. Mocks never fake a transcript: the route
 *  is not there in mock mode (404), and mock capabilities never offer it. */
async function postAudio<T>(partyId: string, requestId: string, file: Blob): Promise<T> {
  if (USE_MOCKS) throw new ApiError(404, "Voice-note import is not available with mock data.");
  const q = new URLSearchParams({ party_id: partyId, request_id: requestId });
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), AGENT_TIMEOUT_MS);
  let res: Response;
  try {
    res = await fetch(`${API_URL}/assisted/import-audio?${q}`, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream", ...(await authHeader()) },
      body: file,
      cache: "no-store",
      signal: abort.signal,
    });
  } catch {
    if (abort.signal.aborted) throw new ApiError(-1, `No answer from the API within ${Math.round(AGENT_TIMEOUT_MS / 1000)} s.`);
    throw new ApiError(0, `Cannot reach the API at ${API_URL}. Is it running?`);
  } finally {
    clearTimeout(timer);
  }
  checkAuth(res);
  if (!res.ok) throw new ApiError(res.status, await readError(res));
  return (await res.json()) as T;
}

// ---------------- mock mode
// Everything the mocks can change lives in memory (reload the page to reset): Approve / Reject removes the card,
// Confirm flips the rate's pill, and the Simulate box adds runs, steps and owner messages (mock-simulate.ts).
const MOCK_OWNER_PHONE = process.env.NEXT_PUBLIC_SIM_OWNER_PHONE || "owner";
const world: MockWorld = {
  runs: structuredClone(mockRuns),
  steps: [...(structuredClone(runStepsMock) as AgentStep[]), ...structuredClone(mockExtraSteps)],
  outbox: [...mockOutbox],
  sim: [],
  ownerPhone: MOCK_OWNER_PHONE,
  approvals: structuredClone(approvalsMock) as ApprovalRequest[],
  rates: [...(structuredClone(ratesMock) as RateRow[]), ...structuredClone(mockUnconfirmedRates)],
};

// The thrown MockSimError becomes the API error the screens handle.
function sim<T>(fn: () => T): T {
  try {
    return fn();
  } catch (e) {
    if (e instanceof MockSimError) throw new ApiError(e.status, e.message);
    throw e;
  }
}

function delay(ms: number) {
  return new Promise((r) => setTimeout(r, ms));
}

async function mockRequest<T>(method: string, path: string, body?: unknown): Promise<T> {
  await delay(150); // feel like a network call so loading states get exercised
  const url = new URL(path, "http://mock");
  const p = url.pathname;
  let m: RegExpMatchArray | null;
  if (MOCK_MANUAL && p.startsWith("/simulate/")) throw new ApiError(404, "Not Found"); // like the API in manual mode

  const costing = mockCosting(method, url, body); // Day 3: enquiries, price, settings
  if (costing) {
    if ("error" in costing) throw new ApiError(costing.error.status, costing.error.message);
    return costing.value as T;
  }

  if (method === "GET") {
    if (p === "/health") return { ok: true, time: new Date().toISOString() } as T;
    if (p === "/capabilities")
      return (
        MOCK_MANUAL
          ? { outbound_mode: "manual", assisted_import: true, owner_instructions: true, simulation: false, dry_run: true, audio_import: false }
          : { outbound_mode: "cloud", assisted_import: false, owner_instructions: false, simulation: true, dry_run: true, audio_import: false }
      ) satisfies Capabilities as T;
    if (p === "/runs") return structuredClone(world.runs) as T;
    if ((m = p.match(/^\/runs\/([^/]+)\/steps$/))) return world.steps.filter((s) => s.run_id === m![1]) as T;
    if (p === "/approvals") {
      const status = url.searchParams.get("status") ?? "pending";
      return world.approvals.filter((a) => a.status === status) as T;
    }
    if (p === "/owner/outbox") return [...world.outbox] as T;
    if (p === "/simulate/outbox") return structuredClone(world.sim) as T;
    if (p === "/quotes") {
      // Like the API: one row per send_quote approval; "sent" only when WhatsApp accepted it (never on mocks).
      return world.approvals
        .filter((a) => a.action === "send_quote")
        .map((a): QuoteRow => ({
          id: a.id,
          enquiry_id: String(a.args.enquiry_id ?? ""),
          buyer_id: a.to_party_id ?? null,
          price_per_piece: String(a.args.price_per_piece ?? ""),
          qty: 500,
          basis: "ex_works",
          valid_until: String(a.args.valid_until ?? ""),
          status: a.status === "pending" ? "pending_approval" : a.status === "rejected" ? "rejected" : "approved",
          approval_id: a.id,
          delivery_status: a.delivery_status ?? null,
          delivery_message_id: a.delivery_message_id ?? null,
          delivery_error: a.delivery_error ?? null,
        })) as T;
    }
    if (p === "/rates") {
      const withUnconfirmed = url.searchParams.get("include_unconfirmed") !== "false";
      const withRejected = url.searchParams.get("include_rejected") === "true"; // the API hides rejected rates by default
      return world.rates.filter((r) => (withUnconfirmed || r.confirmed_by_owner) && (withRejected || !r.rejected_by_owner)) as T;
    }
    if (p === "/market") {
      if (process.env.NEXT_PUBLIC_MOCK_MARKET_DOWN === "1") throw new ApiError(503, "market benchmark unavailable");
      return mockMarket as T;
    }
    if (p === "/parties") return mockParties as T;
    if (p === "/alerts") return mockAlerts as T;
    if ((m = p.match(/^\/enquiries\/([^/]+)\/result$/))) {
      // Like the API: 409 while not costed, 404 for an unknown id. Mock ids: enq_demo (costed), enq_pending (not yet).
      // (GET /enquiries and /price are in mock-costing.ts.)
      if (m[1] === enquiryResultMock.enquiry_id) return enquiryResultMock as T;
      if (m[1] === "enq_pending") throw new ApiError(409, "not costed yet");
      throw new ApiError(404, "unknown enquiry");
    }
  }

  if (method === "POST" && (m = p.match(/^\/approvals\/([^/]+)\/decide$/))) {
    // Mocks never send: an approval answers like the API with WHATSAPP_DRY_RUN=1.
    const { approved, note } = (body ?? {}) as { approved: boolean; note?: string };
    const id = m[1];
    const decideFn = MOCK_MANUAL ? mockDecideManual : mockDecide;
    return sim(() => decideFn(world, id, approved, note ?? null, "owner_dashboard")) satisfies DecideOut as T;
  }
  if (MOCK_MANUAL && method === "POST") {
    if ((m = p.match(/^\/approvals\/([^/]+)\/whatsapp-link$/))) return sim(() => mockWhatsAppLink(world, m![1])) as T;
    if ((m = p.match(/^\/approvals\/([^/]+)\/manual-sent$/))) return sim(() => mockManualSent(world, m![1])) as T;
    if (p === "/assisted/import") return sim(() => mockSubmit(world, "import", (body ?? {}) as object)) as T;
    if (p === "/owner/instruction") return sim(() => mockSubmit(world, "instruction", (body ?? {}) as object)) as T;
  }

  if (method === "POST" && (m = p.match(/^\/rates\/([^/]+)\/confirm$/))) {
    const r = world.rates.find((x) => x.id === m![1]);
    if (!r) throw new ApiError(404, "Not Found");
    if (r.rejected_by_owner) throw new ApiError(409, "rate was rejected by the owner and cannot be confirmed");
    world.rates = world.rates.map((x) => (x.id === r.id ? { ...x, confirmed_by_owner: true } : x));
    return { ok: true } satisfies ConfirmOut as T;
  }

  // Simulate box (Y4.1): scripted runs on mocks; the real API runs the agent.
  if (method === "POST" && p === "/simulate/message") {
    return mockSimulateMessage(world, (body ?? {}) as Parameters<typeof mockSimulateMessage>[1], MOCK_OWNER_PHONE) as T;
  }
  if (method === "POST" && p === "/simulate/button") {
    return sim(() => mockSimulateButton(world, (body ?? {}) as { from_phone?: string; button_id?: string })) as T;
  }

  throw new ApiError(501, `No mock for ${method} ${p}. Turn mocks off (NEXT_PUBLIC_USE_MOCKS=0) to use the API.`);
}
