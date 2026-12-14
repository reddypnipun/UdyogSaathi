import { test } from "node:test";
import assert from "node:assert/strict";
import { hostedActions } from "./actions.ts";
import type { Audit, Membership, Review } from "./types";

const owner: Membership = { workspace_id: "w1", role: "owner", kind: "business", state: "active", unit_name: "Factory", verification: "pending" };
const pending: Review = { approval_id: "a1", action: "send_message", status: "pending", preview_text: "Exact", workspace_kind: "business", can_approve: true, refusal: null, review_revision: "revision", recipient: null, recipient_permission: true };
const issued: Audit[] = [{ at: "2026-12-14T00:00:00Z", actor: "owner", event: "manual_link_issued", detail: { phone_last4: "5678" } }];

test("owner can manage and decide an exact ready review", () => {
  assert.equal(hostedActions(owner, pending).manageContacts, true);
  assert.equal(hostedActions(owner, pending).approve, true);
  assert.equal(hostedActions(owner, pending).reject, true);
  assert.equal(hostedActions(owner, { ...pending, review_revision: null }).approve, false);
  assert.equal(hostedActions(owner, { ...pending, can_approve: false, refusal: "recipient permission required" }).approve, false);
});
test("members never see owner actions; trials may reject but never authorize outbound", () => {
  const member = { ...owner, role: "member" } as Membership;
  assert.equal(hostedActions(member, pending).manageContacts, false);
  assert.equal(hostedActions(member, pending).approve, false);
  assert.equal(hostedActions(member, pending).reject, false);
  const trial = { ...owner, kind: "trial" } as Membership;
  assert.equal(hostedActions(trial, pending).reject, true);
  assert.equal(hostedActions(trial, pending).approve, false);
  assert.equal(hostedActions(trial, { ...pending, status: "approved" }, issued).reportSent, false);
});
test("manual send report needs an issued link; opening remains a separate action", () => {
  const approved = { ...pending, status: "approved" };
  assert.equal(hostedActions(owner, approved).requestLink, true);
  assert.equal(hostedActions(owner, approved).reportSent, false);
  assert.equal(hostedActions(owner, approved, issued).reportSent, true);
  assert.equal(hostedActions(owner, { ...approved, status: "rejected" }, issued).reportSent, false);
});
