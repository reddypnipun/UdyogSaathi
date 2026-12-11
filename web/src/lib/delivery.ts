// Plain words for an approval's stored delivery record (T3.4, docs/CONTRACTS.md section 4). Display only.
// Never calls a dry run or an "accepted" message "delivered": WhatsApp accepting a message is not proof it arrived.
// Manual mode (Assisted WhatsApp): the app sends nothing; "owner confirmed" is the owner's word, never verified.
// Type-only imports: this file also runs under `node --test` (npm test).
import type { ApprovalRequest, ApprovalStatus, DeliveryStatus } from "./types";

export type Tone = "ok" | "warn" | "bad" | "info";

export const DELIVERY: Record<DeliveryStatus, { label: string; tone: Tone }> = {
  dry_run: { label: "Dry run: simulated, nothing went out on WhatsApp", tone: "info" },
  accepted: { label: "WhatsApp accepted it (delivery not confirmed)", tone: "ok" },
  sending: { label: "Send started, outcome not known: check with the recipient before sending again", tone: "bad" },
  failed: { label: "Not sent: WhatsApp did not accept it. Not resent automatically", tone: "bad" },
  unknown: { label: "Outcome unknown: it may have been delivered. Check before sending again", tone: "bad" },
  not_attempted: { label: "Not sent: no recipient on file", tone: "warn" },
  refused: { label: "Refused by a safety check: nothing was sent", tone: "warn" },
  awaiting_manual_send: {
    label: "Approved — awaiting manual send: the app sent nothing; open WhatsApp and press Send yourself",
    tone: "warn",
  },
  owner_confirmed_sent: { label: "Sent — owner confirmed, not independently verified", tone: "ok" },
};

// An approved message whose WhatsApp link was refused by the link-time safety re-check (manual mode).
export const LINK_BLOCKED =
  "Link blocked by a safety check: no WhatsApp link will be given for it (a link given earlier may already have been used). Draft it again";

// The delivery words for a record, knowing the decision: `refused` after an approval means the link was blocked.
export function deliveryLabel(status: DeliveryStatus | null | undefined, approval: ApprovalStatus | "sent" | string) {
  if (!status) return null;
  if (status === "refused" && (approval === "approved" || approval === "sent")) return { label: LINK_BLOCKED, tone: "bad" as Tone };
  return DELIVERY[status] ?? { label: status, tone: "bad" as Tone };
}

// The stored state of an approval in words: the decision first, then what happened to the message.
export function approvalStateWords(a: ApprovalRequest): string {
  if (a.status === "pending") return "Waiting for your decision";
  if (a.status === "rejected") {
    return a.delivery_status === "refused" ? `Refused: ${a.delivery_error ?? "a safety check stopped it"}` : "Rejected: nothing was sent";
  }
  if (a.status === "approved") {
    if (!a.delivery_status) return "Approved: no send record (outcome not known)";
    const d = deliveryLabel(a.delivery_status, a.status)?.label ?? a.delivery_status;
    if (a.delivery_status === "refused") return `Approved. ${d}${a.delivery_error ? ` (${a.delivery_error})` : ""}`;
    if (a.delivery_status === "awaiting_manual_send" || a.delivery_status === "owner_confirmed_sent") return d;
    return `Approved. ${d}${a.delivery_error ? ` (${a.delivery_error})` : ""}`;
  }
  return a.status;
}
