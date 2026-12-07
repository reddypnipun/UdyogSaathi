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

// T3.4 delivery record of an approval (docs/CONTRACTS.md section 4). null = no record (pending, an owner rejection,
// or an approval decided before T3.4: never "sent"). accepted = WhatsApp took it (not proof of delivery);
// dry_run = simulated, nothing went out; sending = the one send was claimed and its outcome is not known.
export type DeliveryStatus = "not_attempted" | "sending" | "dry_run" | "accepted" | "failed" | "unknown" | "refused";

// GET /approvals?status=pending|approved|rejected  (oldest first; mock: web/mock/approvals.json)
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
  // Read-only, filled by the API (T3.4). Optional only because web/mock/approvals.json predates them.
  delivery_status?: DeliveryStatus | null;
  delivery_message_id?: string | null;
  delivery_error?: string | null;
  delivery_updated_at?: IsoDateTime | null;
}

// POST /approvals/{id}/decide
export interface DecideIn {
  approved: boolean;
  note?: string | null;
}
// sent: null = nothing sent (rejected, or no recipient on file). {dry_run: true} = WHATSAPP_DRY_RUN=1, nothing
// really went out. {status: "sent", message_id} = WhatsApp accepted it (not proof the buyer got it).
export type SentInfo = { dry_run: true } | { status: "sent"; message_id?: string | null } | null;
export interface DecideOut {
  ok: boolean;
  status: ApprovalStatus;
  sent: SentInfo | { [k: string]: unknown };
}

export const isDryRun = (sent: DecideOut["sent"] | undefined) =>
  sent != null && (sent as { dry_run?: unknown }).dry_run === true;
export const isAccepted = (sent: DecideOut["sent"] | undefined) =>
  sent != null && (sent as { status?: unknown }).status === "sent";

// GET /quotes (T3.4): derived from send_quote approvals and their delivery records, oldest first. id = approval id.
// "sent" ONLY when WhatsApp accepted it; a dry run is "approved" with delivery_status "dry_run".
export type QuoteStatus = "draft" | "pending_approval" | "approved" | "sent" | "rejected" | "expired";
export interface QuoteRow {
  id: string;
  enquiry_id: string;
  buyer_id?: string | null;
  price_per_piece: Money;
  qty: number;
  basis: Basis;
  valid_until: IsoDate;
  status: QuoteStatus;
  approval_id?: string | null;
  delivery_status: DeliveryStatus | null;
  delivery_message_id: string | null;
  delivery_error: string | null;
}

// ---------------- simulation (T4.1). Every /simulate route is 404 unless the API has SIMULATE_ENABLED=1 and dry run.
// GET /simulate/outbox: what the app would have sent on WhatsApp (dry-run sends only, oldest first, at most 200).
// `to` is masked like "******0099". In memory on the API: a restart empties it.
export interface SimOutboxButton {
  id: string; // confirm_rate:<id> | reject_rate:<id> | approve:<id> | reject:<id>
  title: string;
}
export interface SimOutboxMessage {
  seq: number;
  at: IsoDateTime;
  to: string;
  kind: "text" | "buttons";
  body: string;
  buttons: SimOutboxButton[];
}
// POST /simulate/button 200: a rate button -> {ok, button, outcome}; an approval button -> {ok, button, status, sent}.
// Errors: 403 not the owner, 404 unknown rate (or simulation off), 409 conflict / not pending, 422 unsupported or
// refused, 502 approved but not sent (no automatic resend).
export type RateOutcome = "confirmed" | "rejected" | "already_confirmed" | "already_rejected";
export interface SimButtonOut {
  ok: boolean;
  button: string;
  outcome?: RateOutcome;
  status?: ApprovalStatus;
  sent?: DecideOut["sent"];
}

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
  owner_phone: string; // masked by the API (e.g. "******0021"); read-only, never sent back in PUT /settings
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
