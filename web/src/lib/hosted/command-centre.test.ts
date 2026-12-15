import { test } from "node:test";
import assert from "node:assert/strict";
import { EXAMPLE_PROMPTS, JOB_STATE_VIEW, isTerminalJob } from "./command-centre.ts";
import type { JobState } from "./types.ts";

const states: JobState[] = ["queued", "running", "succeeded", "failed", "cancelled", "interrupted"];

test("every hosted job state has distinct plain-language copy", () => {
  const labels = states.map((state) => JOB_STATE_VIEW[state].label);
  assert.deepEqual(labels, ["Queued", "Running", "Completed", "Failed", "Cancelled", "Interrupted"]);
  for (const state of states) {
    assert.ok(JOB_STATE_VIEW[state].detail.length > 20);
  }
});

test("only finished job states are terminal", () => {
  assert.equal(isTerminalJob("queued"), false);
  assert.equal(isTerminalJob("running"), false);
  for (const state of ["succeeded", "failed", "cancelled", "interrupted"] as const) {
    assert.equal(isTerminalJob(state), true);
  }
});

test("example prompts map to supported hosted workflows and never offer unavailable voice or market lookup", () => {
  assert.ok(EXAMPLE_PROMPTS.length >= 4);
  assert.deepEqual(
    EXAMPLE_PROMPTS.map((p) => p.id),
    ["rate-book", "supplier-rate", "buyer-enquiry", "quote-draft", "rate-request", "party-note"]
  );
  for (const item of EXAMPLE_PROMPTS) {
    assert.ok(item.workflow && item.title && item.description && item.prompt.length > 20);
    assert.doesNotMatch(`${item.workflow} ${item.title} ${item.description} ${item.prompt}`, /\bvoice\b|market[- ]price|live market/i);
  }
  const combined = EXAMPLE_PROMPTS.map((p) => p.prompt).join("\n");
  assert.match(combined, /rate book/i);
  assert.match(combined, /stage it for my confirmation/i);
  assert.match(combined, /cost it/i);
  assert.match(combined, /draft a quote/i);
  assert.match(combined, /rate requests/i);
});
