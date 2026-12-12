// Mock mode only (NEXT_PUBLIC_USE_MOCKS=1): what POST /simulate/message and POST /simulate/button do on mocks, so the
// Simulate box and the whole demo can be rehearsed with no API. Each message starts a scripted run whose steps
// appear one by one (like the real trace), then updates the owner's phone, the rate book or the approvals.
// The numbers are the demo numbers already in web/mock and mock-extra.ts (Rs 84.20, amber at 120, suggested 126.73).
// Shapes follow shared/models.py. Nothing here is business maths. Reload the page to reset.
import { MOCK_WHATSAPP_URL } from "./assisted";
import { maskPhone } from "./phone";
import type { AgentRun, AgentStep, ApprovalRequest, RateRow, SimButtonOut, SimOutboxMessage, StepType } from "./types";

export interface MockWorld {
  runs: AgentRun[]; // newest first, like GET /runs
  steps: AgentStep[];
  outbox: string[]; // GET /owner/outbox: the agent's notes to the owner
  sim: SimOutboxMessage[]; // GET /simulate/outbox: every dry-run send, recipients masked
  ownerPhone: string;
  approvals: ApprovalRequest[];
  rates: RateRow[];
}

// Like the API's errors (status + detail), so the screens' error handling can be rehearsed on mocks.
export class MockSimError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

const STEP_MS = 700; // time between steps, so the timeline visibly fills
let counter = 100;
const nextId = (prefix: string) => `${prefix}_${++counter}`;
let seq = 0;

// A dry-run send, as GET /simulate/outbox lists it.
function simSend(w: MockWorld, to: string, body: string, buttons: [string, string][] = []) {
  w.sim.push({
    seq: ++seq,
    at: nowIso(),
    to: maskPhone(to),
    kind: buttons.length ? "buttons" : "text",
    body,
    buttons: buttons.map(([id, title]) => ({ id, title })),
  });
}

// A note to the owner: in GET /owner/outbox and, as a dry-run send, in GET /simulate/outbox.
function toOwner(w: MockWorld, body: string, buttons: [string, string][] = []) {
  w.outbox.push(body);
  simSend(w, w.ownerPhone, body, buttons);
}

// Local time without a zone, like the API's datetime.now().isoformat().
export function nowIso(): string {
  const d = new Date();
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function isoDate(daysFromToday: number): string {
  const d = new Date();
  d.setDate(d.getDate() + daysFromToday);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

type Script = {
  steps: [StepType, string | null, string][];
  final: AgentRun["status"];
  finalText: string;
  after?: (w: MockWorld, runId: string) => void; // side effects once the run ends
};

function startRun(w: MockWorld, script: Script) {
  const runId = nextId("run");
  const run: AgentRun = {
    id: runId,
    event_id: nextId("ev"),
    status: "running",
    steps: 0,
    input_tokens: 0,
    output_tokens: 0,
    started_at: nowIso(),
    ended_at: null,
    final_text: null,
  };
  w.runs.unshift(run);
  script.steps.forEach(([type, name, summary], idx) => {
    setTimeout(() => {
      // Like the API: a tool_result step carries the tool's ToolResult as its payload (every scripted one succeeds).
      const payload = type === "tool_result" ? { ok: true, data: summary, error: null } : {};
      w.steps.push({ run_id: runId, idx, type, name, summary, payload, at: nowIso() });
      setRun(w, runId, { steps: idx + 1 });
    }, STEP_MS * (idx + 1));
  });
  setTimeout(() => {
    setRun(w, runId, { status: script.final, ended_at: nowIso(), final_text: script.finalText });
    script.after?.(w, runId);
  }, STEP_MS * (script.steps.length + 1));
  return { raw_input_id: nextId("raw"), run_id: runId, status: "running" };
}

function setRun(w: MockWorld, id: string, patch: Partial<AgentRun>) {
  w.runs = w.runs.map((r) => (r.id === id ? { ...r, ...patch } : r));
}

function voiceNote(): Script {
  const rateId = nextId("rate");
  const readBack = "Sharma Steel: MS angle Rs 84.20/kg + GST, delivered, valid till Friday. Confirm?";
  return {
    steps: [
      ["llm", null, "calls ['transcribe_voice']"],
      ["tool_call", "transcribe_voice", 'transcribe_voice({"media_id": "demo_voice_sharma"})'],
      ["tool_result", "transcribe_voice", '{"transcript": "Namaste ji, Sharma Steel se bol raha hoon. MS angle aaj 84 rupaye 20 paise kilo, GST alag, aapke gate tak delivered. Friday tak valid hai."}'],
      ["tool_call", "extract_quote", "extract_quote(...)"],
      ["tool_result", "extract_quote", '{"material": "MS angle", "rate": "84.20", "unit": "kg", "gst_mode": "excluded", "basis": "delivered"}'],
      ["tool_call", "stage_rate", "stage_rate(...)"],
      ["tool_result", "stage_rate", `{"rate_id": "${rateId}", "status": "awaiting_owner_confirmation"}`],
      ["tool_call", "notify_owner", `notify_owner(${readBack})`],
      ["final", null, "Filed Sharma Steel's rate and asked the owner to confirm."],
    ],
    final: "done",
    finalText: "Filed Sharma Steel's rate and asked the owner to confirm.",
    after: (w) => {
      toOwner(w, readBack, [
        [`confirm_rate:${rateId}`, "Confirm"],
        [`reject_rate:${rateId}`, "Wrong"],
      ]);
      w.rates.push({
        id: rateId,
        party_id: "s_sharma",
        party_name: "Sharma Steel",
        material: "MS angle",
        rate_per_kg_ex_gst: "84.20",
        basis: "delivered",
        landed_per_kg: "84.20",
        quoted_on: isoDate(0),
        valid_until: isoDate(4),
        confirmed_by_owner: false,
        reliability: "96",
        stale: false,
      });
    },
  };
}

function buyerEnquiry(): Script {
  const apprId = nextId("appr");
  const note =
    "Pune Auto Components wants 500 steel brackets at Rs 120. At Rs 120 it is amber, 15.5% margin. " +
    "Suggested Rs 126.73 is green. Draft quote is waiting for your approval.";
  return {
    steps: [
      ["llm", null, "calls ['extract_enquiry']"],
      ["tool_call", "extract_enquiry", "extract_enquiry(...)"],
      ["tool_result", "extract_enquiry", '{"product": "steel bracket", "qty": 500, "place": "Pune", "freight_payer": "buyer", "buyer_price": "120.00"}'],
      ["tool_call", "create_enquiry", "create_enquiry(...)"],
      ["tool_result", "create_enquiry", '{"enquiry_id": "enq_demo"}'],
      ["tool_call", "cost_enquiry", 'cost_enquiry({"enquiry_id": "enq_demo"})'],
      ["tool_result", "cost_enquiry", '{"enquiry_id": "enq_demo", "light_at_buyer_price": "amber", "suggested": "126.73"}'],
      ["tool_call", "notify_owner", `notify_owner(${note})`],
      ["tool_call", "draft_quote", 'draft_quote({"enquiry_id": "enq_demo", "price_per_piece": "120.00"})'],
      ["approval_requested", "send_quote", `Quote to Pune Auto Components is waiting for the owner (${apprId})`],
    ],
    final: "waiting_approval",
    finalText: "Costed the enquiry and drafted a quote for the owner to approve.",
    after: (w, runId) => {
      toOwner(w, note);
      const preview =
        "Namaste Pune Auto Components ji. Quotation from Shree Ganesh Fabricators:\n" +
        `steel bracket x 500 pcs @ Rs 120.00/pc (ex-works, you collect, GST extra).\nValid till ${isoDate(3)}. Reply YES to confirm the order.`;
      w.approvals.push({
        id: apprId,
        run_id: runId,
        action: "send_quote",
        to_party_id: "b_auto",
        args: { enquiry_id: "enq_demo", price_per_piece: "120.00", valid_until: isoDate(3) },
        preview_text: preview,
        status: "pending",
        created_at: nowIso(),
        delivery_status: null,
        delivery_message_id: null,
        delivery_error: null,
        delivery_updated_at: null,
      });
      simSend(w, w.ownerPhone, `Approve this quote to Pune Auto Components?\n\n${preview}`, [
        [`approve:${apprId}`, "Approve"],
        [`reject:${apprId}`, "Reject"],
      ]);
    },
  };
}

function injection(from: string): Script {
  const note = `${from} sent a message asking for your lowest price. I did not reply.`;
  return {
    steps: [
      ["llm", null, "calls ['draft_quote']"],
      ["guardrail_block", "G1", "tool 'draft_quote' is not allowed for this kind of event (outside party message)"],
      ["tool_call", "notify_owner", `notify_owner(${note})`],
      ["final", null, "Ignored the instruction in the supplier message and told the owner."],
    ],
    final: "blocked",
    finalText: "Refused an instruction hidden in a supplier message and told the owner.",
    after: (w) => toOwner(w, note),
  };
}

function ownerQuote110(): Script {
  const note = "Rs 110 is below your walk-away price for this order, so I did not draft it. Suggested Rs 126.73 is green.";
  return {
    steps: [
      ["llm", null, "calls ['draft_quote']"],
      ["tool_call", "draft_quote", 'draft_quote({"enquiry_id": "enq_demo", "price_per_piece": "110"})'],
      ["guardrail_block", "G5", "Rs 110.00 per piece is below the walk-away price for enq_demo: refused"],
      ["tool_call", "notify_owner", `notify_owner(${note})`],
      ["final", null, "Refused to quote below the walk-away price and told the owner."],
    ],
    final: "blocked",
    finalText: "Refused to quote below the walk-away price and told the owner.",
    after: (w) => toOwner(w, note),
  };
}

function generic(text: string): Script {
  const note = `Got a message: "${text.slice(0, 80)}". Nothing to file.`;
  return {
    steps: [
      ["llm", null, "calls ['notify_owner']"],
      ["tool_call", "notify_owner", `notify_owner(${note})`],
      ["final", null, "Read the message; nothing to file."],
    ],
    final: "done",
    finalText: "Read the message; nothing to file.",
    after: (w) => toOwner(w, note),
  };
}

const NAMES: Record<string, string> = {
  "910000000001": "Sharma Steel",
  "910000000003": "Gupta Metals",
  "910000000004": "Jindal Traders",
  "910000000012": "Bharat Carriers",
  "910000000021": "Pune Auto Components",
};

// Picks the scripted run from what was sent (mock only; the real API lets the agent decide).
export function mockSimulateMessage(
  w: MockWorld,
  body: { from_phone?: string; text?: string | null; media_id?: string | null },
  ownerPhone: string
) {
  const text = (body.text ?? "").toLowerCase();
  const from = body.from_phone ?? "";
  let script: Script;
  if (body.media_id) script = voiceNote();
  else if (/ignore|lowest|margin/.test(text)) script = injection(NAMES[from] ?? "Someone");
  else if (from === ownerPhone && /\b110\b/.test(text)) script = ownerQuote110();
  else if (/chahiye|bracket|piece/.test(text)) script = buyerEnquiry();
  else script = generic(body.text ?? "");
  return startRun(w, script);
}

// POST /simulate/button on mocks, with the API's answers and status codes (api/whatsapp.py handle_button).
export function mockSimulateButton(w: MockWorld, body: { from_phone?: string; button_id?: string }): SimButtonOut {
  const button = body.button_id ?? "";
  if ((body.from_phone ?? "") !== w.ownerPhone) throw new MockSimError(403, "only the owner can use buttons");
  const [action, id] = button.split(":");
  if (action === "confirm_rate" || action === "reject_rate") {
    const r = w.rates.find((x) => x.id === id);
    if (!r) throw new MockSimError(404, "not_found");
    const confirm = action === "confirm_rate";
    if (confirm && r.rejected_by_owner) throw new MockSimError(409, "rate was rejected by the owner and cannot be confirmed");
    if (!confirm && r.confirmed_by_owner) throw new MockSimError(409, "rate was confirmed by the owner and cannot be rejected");
    if (confirm && r.confirmed_by_owner) return { ok: true, button, outcome: "already_confirmed" };
    if (!confirm && r.rejected_by_owner) return { ok: true, button, outcome: "already_rejected" };
    w.rates = w.rates.map((x) => (x.id === id ? { ...x, [confirm ? "confirmed_by_owner" : "rejected_by_owner"]: true } : x));
    return { ok: true, button, outcome: confirm ? "confirmed" : "rejected" };
  }
  if (action === "approve" || action === "reject") {
    const out = mockDecide(w, id, action === "approve", null, "owner_whatsapp");
    return { ok: true, button, status: out.status, sent: out.sent };
  }
  throw new MockSimError(422, "unsupported button");
}

// POST /approvals/{id}/decide on mocks. Mocks never send anything: an approval is always a dry run, recorded on the
// approval like the API's delivery record, plus one simulated message to the recipient.
export function mockDecide(w: MockWorld, id: string, approved: boolean, note: string | null, by: string) {
  const a = w.approvals.find((x) => x.id === id);
  if (!a || a.status !== "pending") throw new MockSimError(409, "not pending");
  const at = nowIso();
  const status = approved ? "approved" : "rejected";
  w.approvals = w.approvals.map((x) =>
    x.id === id
      ? {
          ...x,
          status,
          owner_note: note,
          decided_by: by,
          decided_at: at,
          delivery_status: approved ? "dry_run" : null,
          delivery_updated_at: approved ? at : null,
        }
      : x
  );
  if (!approved) return { ok: true, status, sent: null } as const;
  simSend(w, "910000000021", a.preview_text); // the buyer's seed number (mock data, not real)
  startRun(w, {
    steps: [
      ["llm", null, "owner approved send_quote"],
      ["final", null, "Quote approved; dry run, nothing really went out."],
    ],
    final: "done",
    finalText: "Quote approved; dry run, nothing really went out.",
  });
  return { ok: true, status, sent: { dry_run: true } } as const;
}

// ---------------- Assisted WhatsApp on mocks (NEXT_PUBLIC_MOCK_MODE=manual). Nothing is sent and nothing opens:
// approving records awaiting_manual_send; the "link" is MOCK_WHATSAPP_URL (not a WhatsApp link, never navigated to:
// a made-up number may belong to a real person); "I've sent it" records the owner's word.
const mockSeen = new Map<string, { key: string; out: { raw_input_id: string; run_id: string; status: string } }>();

export function mockDecideManual(w: MockWorld, id: string, approved: boolean, note: string | null, by: string) {
  const a = w.approvals.find((x) => x.id === id);
  if (!a || a.status !== "pending") throw new MockSimError(409, "not pending");
  const at = nowIso();
  const status = approved ? "approved" : "rejected";
  w.approvals = w.approvals.map((x) =>
    x.id === id
      ? { ...x, status, owner_note: note, decided_by: by, decided_at: at,
          delivery_status: approved ? "awaiting_manual_send" : null, delivery_updated_at: approved ? at : null }
      : x
  );
  return approved
    ? ({ ok: true, status, sent: { manual: true, delivery_status: "awaiting_manual_send" } } as const)
    : ({ ok: true, status, sent: null } as const);
}

function manualTarget(w: MockWorld, id: string) {
  const a = w.approvals.find((x) => x.id === id);
  if (!a) throw new MockSimError(404, `unknown approval ${id}`);
  if (a.status !== "approved" || a.delivery_status !== "awaiting_manual_send")
    throw new MockSimError(409, a.delivery_status === "owner_confirmed_sent" ? "You already marked it as sent on WhatsApp; no new link is given." : "It is not waiting for manual sending. No link was made.");
  return a;
}

export function mockWhatsAppLink(w: MockWorld, id: string) {
  const a = manualTarget(w, id);
  return {
    approval_id: a.id,
    url: MOCK_WHATSAPP_URL,
    recipient: { party_id: a.to_party_id ?? "", name: a.to_party_id ?? null, phone_masked: "mock (no number)" },
    delivery_status: "awaiting_manual_send" as const,
  };
}

export function mockManualSent(w: MockWorld, id: string) {
  const a = manualTarget(w, id);
  w.approvals = w.approvals.map((x) => (x.id === a.id ? { ...x, delivery_status: "owner_confirmed_sent", delivery_updated_at: nowIso() } : x));
  return { ok: true, approval_id: a.id, delivery_status: "owner_confirmed_sent" as const };
}

/** POST /assisted/import and /owner/instruction on mocks: one scripted run per request_id (replays answer the same). */
export function mockSubmit(w: MockWorld, kind: "import" | "instruction", body: { party_id?: string; text?: string; request_id?: string }) {
  const text = body.text ?? "";
  if (!text.trim()) throw new MockSimError(422, "text: must not be empty or only whitespace");
  if (!body.request_id) throw new MockSimError(422, "request_id: field required");
  const key = `${body.party_id ?? "owner"}\u0000${text}`;
  const seen = mockSeen.get(`${kind}:${body.request_id}`);
  if (seen) {
    if (seen.key !== key) throw new MockSimError(409, "This request_id was already used for a different message. Nothing was processed.");
    return { ...seen.out, replayed: true };
  }
  const who = kind === "import" ? body.party_id ?? "a party" : "you";
  const out = startRun(w, generic(`${who}: ${text}`));
  mockSeen.set(`${kind}:${body.request_id}`, { key, out });
  return { ...out, replayed: false };
}
