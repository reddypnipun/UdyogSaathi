// Types for the dashboard. They mirror shared/models.py, docs/CONTRACTS.md and web/mock/*.json exactly.
// Money and weights are strings (Decimal serialised as JSON string). Do not invent fields:
// if a screen needs a new one, ask Nipun (contract change).

export type Money = string; // e.g. "84.20"
export type IsoDateTime = string; // e.g. "2026-12-08T10:14:02"
export type IsoDate = string; // e.g. "2026-12-11"

export type Light = "green" | "amber" | "red";
export type PartyType = "supplier" | "transporter" | "buyer" | "owner";
export type Basis = "ex_works" | "delivered";

// GET /parties (phone is excluded by the API)
export interface Party {
  id: string;
  name: string;
  type: PartyType;
  city?: string | null;
  distance_km?: Money | null;
  is_new: boolean;
  reliability?: Money | null; // 0-100, null = "new, no data"
}

// ---------------- agent trace
export type StepType =
  | "llm"
  | "tool_call"
  | "tool_result"
  | "guardrail_block"
  | "approval_requested"
  | "final"
  | "error";

// GET /runs/{id}/steps  (mock: web/mock/run_steps.json)
export interface AgentStep {
  run_id: string;
  idx: number;
  type: StepType;
  name: string | null; // tool name or guardrail id (e.g. "G1")
  summary: string;
  payload?: Record<string, unknown>;
  at: IsoDateTime;
}

export type RunStatus = "running" | "done" | "waiting_approval" | "blocked" | "error" | "budget_exceeded";

// GET /runs (newest first)
export interface AgentRun {
  id: string;
  event_id: string;
  status: RunStatus;
  steps: number;
  input_tokens: number;
  output_tokens: number;
  started_at: IsoDateTime;
  ended_at?: IsoDateTime | null;
  final_text?: string | null;
}

// ---------------- approvals
export type ApprovalAction = "send_quote" | "send_message" | "request_rates" | "award_order";
export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";

// GET /approvals?status=pending  (mock: web/mock/approvals.json)
export interface ApprovalRequest {
  id: string;
  run_id: string;
  action: ApprovalAction;
  args: Record<string, unknown>;
  preview_text: string; // exactly what will be sent
  to_party_id?: string | null;
  status: ApprovalStatus;
  created_at: IsoDateTime;
  decided_at?: IsoDateTime | null;
  decided_by?: string | null;
  owner_note?: string | null;
}

// POST /approvals/{id}/decide
export interface DecideIn {
  approved: boolean;
  note?: string | null;
}
export interface DecideOut {
  ok: boolean;
  status: ApprovalStatus;
  // null = nothing sent (rejected, or no recipient). {dry_run: true} = WHATSAPP_DRY_RUN=1, nothing really went out.
  // Anything else = the WhatsApp API's answer to a real send.
  sent: { dry_run?: boolean; [k: string]: unknown } | null;
}

export const isDryRun = (sent: DecideOut["sent"]) => sent != null && sent.dry_run === true;

// ---------------- rate book  (mock: web/mock/rates.json)
// The mock rows carry party_name, landed_per_kg, reliability and stale. The live GET /rates returns the plain
// shared/models.py Rate, which does not have them yet (asked Tarang), so the screen treats them as optional
// and falls back to GET /parties for the name and reliability. It never computes them in the browser.
export interface RateRow {
  id: string;
  party_id: string;
  party_name?: string;
  material: string;
  rate_per_kg_ex_gst: Money;
  basis: Basis;
  landed_per_kg?: Money | null;
  quoted_on?: IsoDate; // in the live Rate (shared/models.py); not in web/mock/rates.json
  valid_until: IsoDate;
  confirmed_by_owner: boolean;
  rejected_by_owner?: boolean; // Tarang's change (approved by Nipun): a rejected rate can never be confirmed or used
  reliability?: Money | null;
  stale?: boolean;
}

// POST /rates/{id}/confirm
export interface ConfirmOut {
  ok: boolean;
}

// GET /market?symbol=  (docs/CONTRACTS.md on nipun/market-prices-gemini-docs; api/main.py + agent/tools/market_tools.py)
// Owner-only international benchmark from CommodityPriceAPI. 503 (with the reason) when not configured or
// unavailable; the screen then hides the card. No web/mock file exists for it yet; the mock is in mock-extra.ts.
export interface MarketQuote {
  symbol: string; // e.g. "HRC-STEEL"
  rate: Money; // price per `unit` in `currency`
  unit: string; // CommodityPriceAPI unit code: "t" short ton, "T"/"MT" tonne, "kg", "lb"/"Lbs"
  currency: string; // e.g. "USD", "CNY", "INR"
  as_of: IsoDateTime;
  source: string; // "CommodityPriceAPI"
  rs_per_kg: Money | null; // null = not converted (no INR exchange rate configured)
  note: string;
  not_converted?: string; // reason, only when rs_per_kg is null
}

// ---------------- enquiry costing  (mock: web/mock/enquiry_result.json)
export interface CostLine {
  label: string;
  per_piece: Money;
  buffer_pct: Money;
}

export interface PricePoint {
  name: "floor" | "suggested" | "stretch" | "buyer";
  price: Money;
  profit_per_piece: Money;
  margin_pct: Money;
  light: Light;
}

export interface EnquiryResult {
  enquiry_id: string;
  expected_cost: Money;
  worst_cost: Money;
  breakdown: CostLine[];
  best_supplier_id?: string | null;
  best_transporter_id?: string | null;
  price_points: PricePoint[];
  walk_away: Money; // OWNER ONLY. Never on anything that looks like a quote.
  light_at_buyer_price?: Light | null;
  reasons: string[];
  options: string[];
  stale_rate_ids: string[];
  warnings: string[];
}

// POST /enquiries
export interface EnquiryIn {
  buyer_id?: string | null;
  product: string;
  qty: number;
  place: string;
  freight_payer: "seller" | "buyer";
  buyer_price?: Money | null;
}
// GET /enquiries (T3.3): stored enquiries, newest first
export interface Enquiry {
  id: string;
  buyer_id: string | null;
  product: string;
  qty: number;
  spec?: string | null;
  deadline?: IsoDate | null;
  place?: string | null;
  freight_payer: "seller" | "buyer";
  outbound_freight_per_piece?: Money | null;
  buyer_price?: Money | null;
  created_at: IsoDateTime;
}

export interface EnquiryCreated {
  enquiry_id: string;
  run_id: string | null;
}

// GET/PUT /settings
export interface Settings {
  floor_pct: Money;
  cushion_pct: Money;
  target_pct: Money;
  stretch_pct: Money;
  buffer_volatile: Money;
  buffer_verbal_freight: Money;
  draft_wastage: Money;
  cost_of_money: Money;
  price_move_threshold_pct?: Money; // T3.5: a month-on-month average move at or above this is an alert (0.05 = 5%)
  owner_phone: string; // masked by the API (e.g. "91******0021"); read-only, never sent back in PUT /settings
}

// GET /alerts?material= (T3.5): oldest first. stale_rate: a confirmed rate past its validity; price_move: the monthly
// average moved at least price_move_threshold_pct. The message is written by the API; the screen shows it as is.
export type AlertKind = "price_move" | "stale_rate" | "guardrail" | "info";
export interface Alert {
  id: string; // "stale_rate:<rate id>" | "price_move:<material>:<YYYY-MM>"
  kind: AlertKind;
  message: string;
  created_at: IsoDateTime;
  seen: boolean;
}

// GET /owner/outbox -> string[]
export type OwnerOutbox = string[];
