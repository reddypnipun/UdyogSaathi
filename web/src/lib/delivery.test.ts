// npm test: delivery words stay honest for every mode.
import assert from "node:assert/strict";
import { test } from "node:test";
import { DELIVERY, LINK_BLOCKED, approvalStateWords, deliveryLabel } from "./delivery.ts";
import type { ApprovalRequest, DeliveryStatus } from "./types.ts";

const a = (status: ApprovalRequest["status"], delivery_status: DeliveryStatus | null, delivery_error: string | null = null): ApprovalRequest => ({
  id: "appr_1",
  run_id: "run_1",
  action: "send_quote",
  args: {},
  preview_text: "x",
  status,
  created_at: "2026-12-12T10:00:00",
  delivery_status,
  delivery_error,
});

test("manual states have their own honest words", () => {
  assert.match(DELIVERY.awaiting_manual_send.label, /^Approved — awaiting manual send/);
  assert.equal(DELIVERY.owner_confirmed_sent.label, "Sent — owner confirmed, not independently verified");
  assert.match(approvalStateWords(a("approved", "awaiting_manual_send")), /the app sent nothing/);
  assert.match(approvalStateWords(a("approved", "owner_confirmed_sent")), /not independently verified/);
});

test("no manual state is ever called delivered or accepted by WhatsApp", () => {
  for (const s of ["awaiting_manual_send", "owner_confirmed_sent"] as const) {
    assert.doesNotMatch(DELIVERY[s].label, /delivered|accepted/i);
  }
});

test("refused after approval means the link was blocked; refused at approval stays as before", () => {
  assert.equal(deliveryLabel("refused", "approved")?.label, LINK_BLOCKED);
  assert.match(approvalStateWords(a("approved", "refused", "[G5] below the walk-away")), /Link blocked by a safety check.*\[G5\]/);
  assert.equal(deliveryLabel("refused", "rejected")?.label, DELIVERY.refused.label);
  assert.equal(approvalStateWords(a("rejected", "refused", "[G8] stale")), "Refused: [G8] stale");
});

test("existing cloud and dry-run words are unchanged", () => {
  assert.equal(approvalStateWords(a("approved", "dry_run")), "Approved. Dry run: simulated, nothing went out on WhatsApp");
  assert.equal(approvalStateWords(a("approved", "accepted")), "Approved. WhatsApp accepted it (delivery not confirmed)");
  assert.match(approvalStateWords(a("approved", "failed", "HTTP 400")), /^Approved\. Not sent: .*\(HTTP 400\)$/);
  assert.match(approvalStateWords(a("approved", "unknown")), /Outcome unknown/);
  assert.equal(approvalStateWords(a("approved", null)), "Approved: no send record (outcome not known)");
  assert.equal(approvalStateWords(a("rejected", null)), "Rejected: nothing was sent");
  assert.equal(deliveryLabel(null, "approved"), null);
});
