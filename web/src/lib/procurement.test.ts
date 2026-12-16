import { test } from "node:test";
import assert from "node:assert/strict";
import { basisLabel, bestLandedIds, rateStatus } from "./procurement.ts";
import type { RateRow } from "./types.ts";

function rate(overrides: Partial<RateRow> = {}): RateRow {
  return {
    id: "rate_1",
    party_id: "party_1",
    material: "TMT 12mm",
    rate_per_kg_ex_gst: "58.00",
    basis: "ex_works",
    valid_until: "2026-12-20",
    confirmed_by_owner: false,
    ...overrides,
  };
}

test("rateStatus gives a rejected rate priority over stale and confirmation flags", () => {
  assert.equal(rateStatus(rate({ rejected_by_owner: true, stale: true, confirmed_by_owner: true })), "rejected");
});

test("rateStatus marks stale before confirmed/awaiting", () => {
  assert.equal(rateStatus(rate({ stale: true, confirmed_by_owner: true })), "stale");
  assert.equal(rateStatus(rate({ stale: true, confirmed_by_owner: false })), "stale");
});

test("rateStatus separates confirmed from awaiting owner confirmation", () => {
  assert.equal(rateStatus(rate({ confirmed_by_owner: true })), "confirmed");
  assert.equal(rateStatus(rate()), "awaiting");
});

test("basisLabel uses plain words and preserves unknown contract values", () => {
  assert.equal(basisLabel("delivered"), "Delivered");
  assert.equal(basisLabel("ex_works"), "Ex-works");
  assert.equal(basisLabel("future_basis"), "future_basis");
});

test("best landed is selected separately for each material specification", () => {
  const rows = [
    rate({ id: "a", material: "TMT 12mm", landed_per_kg: "65", confirmed_by_owner: true }),
    rate({ id: "b", material: "TMT 12mm", landed_per_kg: "62", confirmed_by_owner: true }),
    rate({ id: "c", material: "TMT 16mm", landed_per_kg: "70", confirmed_by_owner: true }),
    rate({ id: "d", material: "TMT 16mm", landed_per_kg: "50", confirmed_by_owner: false }),
    rate({ id: "e", material: "TMT 12mm", landed_per_kg: "40", confirmed_by_owner: true, stale: true }),
    rate({ id: "f", material: "TMT 16mm", landed_per_kg: "45", confirmed_by_owner: true, rejected_by_owner: true }),
  ];
  assert.deepEqual([...bestLandedIds(rows, new Set())].sort(), ["b", "c"]);
  assert.deepEqual([...bestLandedIds(rows, new Set(["b"]))].sort(), ["a", "c"]);
});
