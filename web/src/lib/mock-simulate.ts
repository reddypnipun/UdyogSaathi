// Mock mode only (NEXT_PUBLIC_USE_MOCKS=1): what POST /simulate/message and POST /simulate/button do on mocks, so the
// Simulate box and the whole demo can be rehearsed with no API. Each message starts a scripted run whose steps
// appear one by one (like the real trace), then updates the owner's phone, the rate book or the approvals.
// The numbers are the demo numbers already in web/mock and mock-extra.ts (Rs 84.20, amber at 120, suggested 126.73).
// Shapes follow shared/models.py. Nothing here is business maths. Reload the page to reset.
import type { AgentRun, AgentStep, ApprovalRequest, RateRow, StepType } from "./types";

export interface MockWorld {
  runs: AgentRun[]; // newest first, like GET /runs
  steps: AgentStep[];
  outbox: string[];
  approvals: ApprovalRequest[];
  rates: RateRow[];
}

const STEP_MS = 700; // time between steps, so the timeline visibly fills
let counter = 100;
const nextId = (prefix: string) => `${prefix}_${++counter}`;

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
      w.steps.push({ run_id: runId, idx, type, name, summary, at: nowIso() });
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
      w.outbox.push(readBack);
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
      w.outbox.push(note);
      w.approvals.push({
        id: apprId,
        run_id: runId,
        action: "send_quote",
        to_party_id: "b_auto",
        args: { enquiry_id: "enq_demo", price_per_piece: "120.00", valid_until: isoDate(3) },
        preview_text:
          "Namaste Pune Auto Components ji. Quotation from Shree Ganesh Fabricators:\n" +
          `steel bracket x 500 pcs @ Rs 120.00/pc (ex-works, you collect, GST extra).\nValid till ${isoDate(3)}. Reply YES to confirm the order.`,
        status: "pending",
        created_at: nowIso(),
      });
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
    after: (w) => w.outbox.push(note),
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
    after: (w) => w.outbox.push(note),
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
    after: (w) => w.outbox.push(note),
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

export function mockSimulateButton(w: MockWorld, body: { button_id?: string }) {
  const [action, id] = (body.button_id ?? "").split(":");
  if (action === "confirm_rate") {
    w.rates = w.rates.map((r) => (r.id === id && !r.rejected_by_owner ? { ...r, confirmed_by_owner: true } : r));
    return { ok: true };
  }
  if (action === "approve" || action === "reject") {
    const approved = action === "approve";
    w.approvals = w.approvals.map((a) =>
      a.id === id && a.status === "pending"
        ? { ...a, status: approved ? "approved" : "rejected", decided_by: "owner_whatsapp", decided_at: nowIso() }
        : a
    );
    if (approved) mockApprovalRun(w);
    return { ok: true };
  }
  return null;
}

// After an approval the API runs the agent on the decision; on mocks a short run shows the quote went out.
export function mockApprovalRun(w: MockWorld) {
  startRun(w, {
    steps: [
      ["llm", null, "owner approved send_quote"],
      ["final", null, "Quote sent to Pune Auto Components."],
    ],
    final: "done",
    finalText: "Quote sent to Pune Auto Components.",
  });
}
