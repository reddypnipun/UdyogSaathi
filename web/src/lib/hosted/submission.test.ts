import { test } from "node:test";
import assert from "node:assert/strict";
import { decideSubmission, isConflictStatus, payloadDigest } from "./submission.ts";

const WS = "wsA";
const digest = (partyId: string, text: string, channel: string) => payloadDigest([WS, partyId, channel, text]);

// Deterministic key generator for tests: records every key minted, so "no duplicate submission" is checkable.
function keyGen() {
  let n = 0;
  const gen = () => `key-${++n}`;
  gen.calls = () => n;
  return gen;
}

test("unchanged retry reuses the same key and mints no new one (duplicate-submission prevention)", () => {
  const gen = keyGen();
  const d = digest("party_1", "Sharma rate 85", "manual_text");
  const first = decideSubmission(null, d, gen);
  assert.deepEqual(first, { action: "fresh", key: "key-1", digest: d });
  const retry = decideSubmission({ key: "key-1", digest: d }, d, gen);
  assert.deepEqual(retry, { action: "reuse", key: "key-1", digest: d });
  assert.equal(gen.calls(), 1);
});

test("edited message with the old key is a conflict, never a resubmission", () => {
  const gen = keyGen();
  const before = digest("party_1", "Sharma rate 85", "manual_text");
  const edited = digest("party_1", "Sharma rate 86", "manual_text");
  assert.equal(decideSubmission({ key: "key-1", digest: before }, edited, gen).action, "conflict");
});

test("changed sender with the old key is a conflict, never a resubmission", () => {
  const gen = keyGen();
  const before = digest("party_1", "same text", "manual_text");
  const otherSender = digest("party_2", "same text", "manual_text");
  assert.equal(decideSubmission({ key: "key-1", digest: before }, otherSender, gen).action, "conflict");
});

test("changed channel (text vs voice transcript) with the old key is a conflict", () => {
  const gen = keyGen();
  const before = digest("party_1", "same words", "manual_text");
  const voice = digest("party_1", "same words", "manual_voice");
  assert.equal(decideSubmission({ key: "key-1", digest: before }, voice, gen).action, "conflict");
});

test("same payload in a different workspace never reuses another workspace's binding", () => {
  const gen = keyGen();
  const otherWs = payloadDigest(["wsB", "party_1", "manual_text", "same text"]);
  const here = digest("party_1", "same text", "manual_text");
  assert.notEqual(otherWs, here);
  assert.equal(decideSubmission({ key: "key-1", digest: otherWs }, here, gen).action, "conflict");
});

test("409 recovery: after a conflict the user starts fresh and gets a new key for the edited payload", () => {
  const gen = keyGen();
  const edited = digest("party_1", "edited text", "manual_text");
  // Explicit "start new import" clears the previous binding, so the next decision is a fresh mint:
  const afterReset = decideSubmission(null, edited, gen);
  assert.deepEqual(afterReset, { action: "fresh", key: "key-1", digest: edited });
  // ...and retrying that edited payload now reuses the NEW key safely.
  const retry = decideSubmission({ key: afterReset.key, digest: afterReset.digest }, edited, gen);
  assert.deepEqual(retry, { action: "reuse", key: "key-1", digest: edited });
  assert.equal(gen.calls(), 1);
});

test("restored submission without a known digest is uncertain, never silently reused", () => {
  const gen = keyGen();
  const d = digest("party_1", "any text", "manual_text");
  assert.deepEqual(decideSubmission({ key: "key-old", digest: null }, d, gen), { action: "uncertain" });
  assert.equal(gen.calls(), 0);
});

test("isConflictStatus recognises only HTTP 409", () => {
  assert.equal(isConflictStatus({ status: 409 }), true);
  assert.equal(isConflictStatus(Object.assign(new Error("x"), { status: 409 })), true);
  assert.equal(isConflictStatus({ status: 422 }), false);
  assert.equal(isConflictStatus(new Error("boom")), false);
  assert.equal(isConflictStatus(null), false);
});
