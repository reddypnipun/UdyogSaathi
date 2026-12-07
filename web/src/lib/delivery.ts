// Plain words for an approval's stored delivery record (T3.4, docs/CONTRACTS.md section 4). Display only.
// Never calls a dry run or an "accepted" message "delivered": WhatsApp accepting a message is not proof it arrived.
import type { ApprovalRequest, DeliveryStatus } from "./types";

export const DELIVERY: Record<DeliveryStatus, { label: string; tone: "ok" | "warn" | "bad" | "info" }> = {
  dry_run: { label: "Dry run: simulated, nothing went out on WhatsApp", tone: "info" },
  accepted: { label: "WhatsApp accepted it (delivery not confirmed)", tone: "ok" },
  sending: { label: "Send started, outcome not known: check with the recipient before sending again", tone: "bad" },
  failed: { label: "Not sent: WhatsApp did not accept it. Not resent automatically", tone: "bad" },
  unknown: { label: "Outcome unknown: it may have been delivered. Check before sending again", tone: "bad" },
  not_attempted: { label: "Not sent: no recipient on file", tone: "warn" },
  refused: { label: "Refused by a safety check: nothing was sent", tone: "warn" },
};

// The stored state of an approval in words: the decision first, then what happened to the message.
export function approvalStateWords(a: ApprovalRequest): string {
  if (a.status === "pending") return "Waiting for your decision";
  if (a.status === "rejected") {
    return a.delivery_status === "refused" ? `Refused: ${a.delivery_error ?? "a safety check stopped it"}` : "Rejected: nothing was sent";
  }
  if (a.status === "approved") {
    if (!a.delivery_status) return "Approved: no send record (outcome not known)";
    const d = DELIVERY[a.delivery_status]?.label ?? a.delivery_status;
    return `Approved. ${d}${a.delivery_error && a.delivery_status !== "refused" ? ` (${a.delivery_error})` : ""}`;
  }
  return a.status;
}
