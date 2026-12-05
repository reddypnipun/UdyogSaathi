// Typed fetch helper. Reads NEXT_PUBLIC_API_URL (default http://localhost:8000).
// With NEXT_PUBLIC_USE_MOCKS=1 it answers from web/mock/*.json (+ mock-extra.ts) instead.
// No business maths here or anywhere in the browser.
import { mockCosting } from "./mock-costing";
import approvalsMock from "../../mock/approvals.json";
import enquiryResultMock from "../../mock/enquiry_result.json";
import ratesMock from "../../mock/rates.json";
import runStepsMock from "../../mock/run_steps.json";
import { mockExtraSteps, mockMarket, mockOutbox, mockParties, mockRuns, mockUnconfirmedRates } from "./mock-extra";
import type { AgentStep, ApprovalRequest, ConfirmOut, DecideOut, RateRow } from "./types";

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/$/, "");
export const USE_MOCKS = process.env.NEXT_PUBLIC_USE_MOCKS === "1";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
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

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  if (USE_MOCKS) return mockRequest<T>(method, path, body);
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      method,
      headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, `Cannot reach the API at ${API_URL}. Is it running?`);
  }
  if (!res.ok) throw new ApiError(res.status, await readError(res));
  return (await res.json()) as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body ?? {}),
};

// ---------------- mock mode
// Approvals live in memory so Approve / Reject visibly removes the card until the page reloads.
let mockApprovals: ApprovalRequest[] = structuredClone(approvalsMock) as ApprovalRequest[];
// Rates too, so Confirm visibly flips the status pill.
let mockRates: RateRow[] = [...(structuredClone(ratesMock) as RateRow[]), ...structuredClone(mockUnconfirmedRates)];
const allMockSteps: AgentStep[] = [...(runStepsMock as AgentStep[]), ...mockExtraSteps];

function delay(ms: number) {
  return new Promise((r) => setTimeout(r, ms));
}

async function mockRequest<T>(method: string, path: string, body?: unknown): Promise<T> {
  await delay(150); // feel like a network call so loading states get exercised
  const url = new URL(path, "http://mock");
  const p = url.pathname;
  let m: RegExpMatchArray | null;

  const costing = mockCosting(method, url, body); // Day 3: enquiries, price, settings
  if (costing) {
    if ("error" in costing) throw new ApiError(costing.error.status, costing.error.message);
    return costing.value as T;
  }

  if (method === "GET") {
    if (p === "/health") return { ok: true, time: new Date().toISOString() } as T;
    if (p === "/runs") return mockRuns as T;
    if ((m = p.match(/^\/runs\/([^/]+)\/steps$/))) return allMockSteps.filter((s) => s.run_id === m![1]) as T;
    if (p === "/approvals") {
      const status = url.searchParams.get("status") ?? "pending";
      return mockApprovals.filter((a) => a.status === status) as T;
    }
    if (p === "/owner/outbox") return mockOutbox as T;
    if (p === "/rates") {
      const withUnconfirmed = url.searchParams.get("include_unconfirmed") !== "false";
      return mockRates.filter((r) => withUnconfirmed || r.confirmed_by_owner) as T;
    }
    if (p === "/market") {
      if (process.env.NEXT_PUBLIC_MOCK_MARKET_DOWN === "1") throw new ApiError(503, "market benchmark unavailable");
      return mockMarket as T;
    }
    if (p === "/parties") return mockParties as T;
    if (/^\/enquiries\/[^/]+\/result$/.test(p)) return enquiryResultMock as T;
  }

  if (method === "POST" && (m = p.match(/^\/approvals\/([^/]+)\/decide$/))) {
    const { approved, note } = (body ?? {}) as { approved: boolean; note?: string };
    const a = mockApprovals.find((x) => x.id === m![1]);
    if (!a || a.status !== "pending") throw new ApiError(409, "not pending");
    const status = approved ? "approved" : "rejected";
    mockApprovals = mockApprovals.map((x) =>
      x.id === a.id ? { ...x, status, owner_note: note ?? null, decided_by: "owner_dashboard" } : x
    );
    return { ok: true, status, sent: approved ? { mock: true } : null } satisfies DecideOut as T;
  }

  if (method === "POST" && (m = p.match(/^\/rates\/([^/]+)\/confirm$/))) {
    const r = mockRates.find((x) => x.id === m![1]);
    if (!r) throw new ApiError(404, "Not Found");
    mockRates = mockRates.map((x) => (x.id === r.id ? { ...x, confirmed_by_owner: true } : x));
    return { ok: true } satisfies ConfirmOut as T;
  }

  throw new ApiError(501, `No mock for ${method} ${p}. Turn mocks off (NEXT_PUBLIC_USE_MOCKS=0) to use the API.`);
}
