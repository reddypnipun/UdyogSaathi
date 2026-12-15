import { test } from "node:test";
import assert from "node:assert/strict";
import { clearRecovery, clearUserRecovery, readRecovery, saveRecovery } from "./recovery.ts";

function memory() {
  const values = new Map<string, string>();
  return { values, storage: {
    get length() { return values.size; }, key: (index: number) => [...values.keys()][index] ?? null,
    getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => { values.set(key, value); }, removeItem: (key: string) => { values.delete(key); },
  } as Storage };
}
test("job recovery persists only opaque identifiers per account and workspace", () => {
  const { values, storage } = memory();
  saveRecovery(storage, "user-a", "business", { key: "stablekey123", jobId: null });
  assert.deepEqual(readRecovery(storage, "user-a", "business"), { key: "stablekey123", jobId: null });
  assert.equal(readRecovery(storage, "user-b", "business"), null);
  assert.equal(readRecovery(storage, "user-a", "trial"), null);
  assert.equal([...values.values()][0].includes("text"), false);
  saveRecovery(storage, "user-a", "business", { key: "stablekey123", jobId: "job_abcdef0123" });
  assert.equal(readRecovery(storage, "user-a", "business")?.jobId, "job_abcdef0123");
  clearRecovery(storage, "user-a", "business"); assert.equal(values.size, 0);
});
test("logout or expiry clears only that user's recovery slots", () => {
  const { storage } = memory();
  saveRecovery(storage, "user-a", "w1", { key: "stablekey123", jobId: null });
  saveRecovery(storage, "user-a", "w2", { key: "stablekey123", jobId: "job_1" });
  saveRecovery(storage, "user-b", "w1", { key: "stablekey123", jobId: null });
  clearUserRecovery(storage, "user-a");
  assert.equal(readRecovery(storage, "user-a", "w1"), null);
  assert.equal(readRecovery(storage, "user-a", "w2"), null);
  assert.ok(readRecovery(storage, "user-b", "w1"));
});
test("malformed recovery data is never trusted", () => {
  const { storage } = memory();
  assert.throws(() => saveRecovery(storage, "u", "w", { key: "bad", jobId: null }));
  storage.setItem("udyog:hosted-job:v1:u:w", JSON.stringify({ key: "stablekey123", jobId: "../../other" }));
  assert.equal(readRecovery(storage, "u", "w"), null);
});

test("recovery round-trips an optional payload digest and ignores malformed ones", () => {
  const { storage } = memory();
  saveRecovery(storage, "user-a", "business", { key: "stablekey123", jobId: null, digest: "0123456789abcdef" });
  assert.equal(readRecovery(storage, "user-a", "business")?.digest, "0123456789abcdef");
  assert.throws(() => saveRecovery(storage, "user-a", "business", { key: "stablekey123", jobId: null, digest: "not-a-digest" }));
  // Legacy slot without a digest still reads (callers treat it as outcome-uncertain).
  storage.setItem("udyog:hosted-job:v1:user-a:business", JSON.stringify({ key: "stablekey123", jobId: null }));
  assert.deepEqual(readRecovery(storage, "user-a", "business"), { key: "stablekey123", jobId: null });
});
