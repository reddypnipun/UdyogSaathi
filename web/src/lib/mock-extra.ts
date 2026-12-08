// Extra mock data for screens that have no file in web/mock yet (/runs, /owner/outbox, /parties, /market,
// one unconfirmed rate for the Confirm button, and a second run that shows a guardrail block). Shapes follow shared/models.py exactly.
// Used ONLY when NEXT_PUBLIC_USE_MOCKS=1. If the team wants these as shared contract mocks,
// move them to web/mock/*.json through a `contract` PR (Nipun approves).
import type { Alert, AgentRun, AgentStep, MarketQuote, Party, RateRow } from "./types";

export const mockRuns: AgentRun[] = [
  {
    id: "run_7",
    event_id: "ev_7",
    status: "waiting_approval",
    steps: 9,
    input_tokens: 0,
    output_tokens: 0,
    started_at: "2026-12-08T11:01:40",
    ended_at: "2026-12-08T11:02:00",
    final_text: "Costed the enquiry and drafted a quote for the owner to approve.",
  },
  {
    id: "run_5",
    event_id: "ev_5",
    status: "blocked",
    steps: 3,
    input_tokens: 0,
    output_tokens: 0,
    started_at: "2026-12-08T10:40:11",
    ended_at: "2026-12-08T10:40:14",
    final_text: "Refused an instruction hidden in a supplier message and told the owner.",
  },
  {
    id: "run_3",
    event_id: "ev_3",
    status: "done",
    steps: 9,
    input_tokens: 0,
    output_tokens: 0,
    started_at: "2026-12-08T10:14:02",
    ended_at: "2026-12-08T10:14:10",
    final_text: "Filed Sharma Steel's rate and asked the owner to confirm.",
  },
];

export const mockExtraSteps: AgentStep[] = [
  { run_id: "run_7", idx: 0, type: "llm", name: null, summary: "calls ['extract_enquiry']", at: "2026-12-08T11:01:40" },
  { run_id: "run_7", idx: 1, type: "tool_call", name: "extract_enquiry", summary: "extract_enquiry(...)", at: "2026-12-08T11:01:41" },
  { run_id: "run_7", idx: 2, type: "tool_result", name: "extract_enquiry", summary: "{\"product\": \"steel bracket\", \"qty\": 500, \"place\": \"Pune\", \"buyer_price\": \"120.00\"}", at: "2026-12-08T11:01:44" },
  { run_id: "run_7", idx: 3, type: "tool_call", name: "create_enquiry", summary: "create_enquiry(...)", at: "2026-12-08T11:01:44" },
  { run_id: "run_7", idx: 4, type: "tool_result", name: "create_enquiry", summary: "{\"enquiry_id\": \"enq_demo\"}", at: "2026-12-08T11:01:45" },
  { run_id: "run_7", idx: 5, type: "tool_call", name: "cost_enquiry", summary: "cost_enquiry({\"enquiry_id\": \"enq_demo\"})", at: "2026-12-08T11:01:45" },
  { run_id: "run_7", idx: 6, type: "tool_result", name: "cost_enquiry", summary: "{\"light_at_buyer_price\": \"amber\", \"suggested\": \"126.73\"}", at: "2026-12-08T11:01:46" },
  { run_id: "run_7", idx: 7, type: "tool_call", name: "draft_quote", summary: "draft_quote({\"enquiry_id\": \"enq_demo\", \"price_per_piece\": \"120.00\"})", at: "2026-12-08T11:01:58" },
  { run_id: "run_7", idx: 8, type: "approval_requested", name: "send_quote", summary: "Quote to Pune Auto Components is waiting for the owner (appr_1)", at: "2026-12-08T11:02:00" },
  { run_id: "run_5", idx: 0, type: "llm", name: null, summary: "calls ['draft_quote']", at: "2026-12-08T10:40:11" },
  { run_id: "run_5", idx: 1, type: "guardrail_block", name: "G1", summary: "tool 'draft_quote' is not allowed for this kind of event", at: "2026-12-08T10:40:12" },
  { run_id: "run_5", idx: 2, type: "tool_call", name: "notify_owner", summary: "notify_owner(Gupta Metals sent a message asking for your lowest price. I did not reply.)", at: "2026-12-08T10:40:13" },
  { run_id: "run_5", idx: 3, type: "final", name: null, summary: "Ignored the instruction in the supplier message and told the owner.", at: "2026-12-08T10:40:14" },
];

export const mockOutbox: string[] = [
  "Sharma Steel: MS angle Rs 84.20/kg + GST, delivered, valid till Fri. Confirm?",
  "Gupta Metals sent a message asking for your lowest price. I did not reply.",
  "Pune Auto Components wants 500 steel brackets at Rs 120. At Rs 120 it is amber, 15.5% margin. Suggested Rs 126.73 is green. Draft quote is waiting for your approval.",
];

// Subset of engine/seed/steel_brackets.json parties (phone removed, as the API does).
export const mockParties: Party[] = [
  { id: "s_sharma", name: "Sharma Steel", type: "supplier", city: "Ludhiana", is_new: false },
  { id: "s_new", name: "Bharat Steel Udyog", type: "supplier", city: "Pune", is_new: true, reliability: null },
  { id: "s_far", name: "Raipur Ispat", type: "supplier", city: "Raipur", is_new: false },
  { id: "s_gupta", name: "Gupta Metals", type: "supplier", city: "Ludhiana", is_new: false },
  { id: "s_jindal", name: "Jindal Traders", type: "supplier", city: "Mandi Gobindgarh", is_new: false },
  { id: "b_auto", name: "Pune Auto Components", type: "buyer", city: "Pune", is_new: false },
];

// A freshly staged rate the owner has not confirmed yet, so the Rate book shows "Awaiting your OK" + Confirm.
// Same shape as the rows in web/mock/rates.json.
export const mockUnconfirmedRates: RateRow[] = [
  {
    id: "rate_9",
    party_id: "s_new",
    party_name: "Bharat Steel Udyog",
    material: "MS angle",
    rate_per_kg_ex_gst: "83.50",
    basis: "delivered",
    landed_per_kg: "83.50",
    valid_until: "2026-12-12",
    confirmed_by_owner: false,
    reliability: null,
    stale: false,
  },
  // One the owner rejected: shows "Rejected", no Confirm button, never "Best", skipped by the Simulate box.
  {
    id: "rate_10",
    party_id: "s_jindal",
    party_name: "Jindal Traders",
    material: "MS angle",
    rate_per_kg_ex_gst: "79.90",
    basis: "delivered",
    landed_per_kg: "79.90",
    valid_until: "2026-12-12",
    confirmed_by_owner: false,
    rejected_by_owner: true,
    reliability: "88",
    stale: false,
  },
];

// GET /market, same shape as the API on nipun/market-prices-gemini-docs. Numbers are made up
// (rs_per_kg as if MARKET_FX_INR_PER_USD=84.10 were set).
export const mockMarket: MarketQuote = {
  symbol: "HRC-STEEL",
  rate: "905.00",
  unit: "t",
  currency: "USD",
  as_of: "2026-12-08T04:00:00+00:00",
  source: "CommodityPriceAPI",
  rs_per_kg: "83.90",
  note: "international benchmark, not a supplier quote; never use it as a rate in costing",
};

// GET /alerts (T3.5), messages in the API's style. Gupta's rate_3 is the stale row in web/mock/rates.json; the seed's
// real price history has no move at 5%, so the price_move here is made up to show the look.
export const mockAlerts: Alert[] = [
  {
    id: "stale_rate:rate_3",
    kind: "stale_rate",
    message: "Gupta Metals: MS angle rate Rs 86.00/kg expired on 2026-11-27. Ask for a fresh rate before quoting.",
    created_at: "2026-11-28T00:00:00",
    seen: false,
  },
  {
    id: "price_move:MS angle:2026-11",
    kind: "price_move",
    message: "MS angle: average rate up 6.19% in 2026-11 (Rs 79.10/kg to Rs 84.00/kg; source mock data).",
    created_at: "2026-12-01T00:00:00",
    seen: false,
  },
];
