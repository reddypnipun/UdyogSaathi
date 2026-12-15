// npm test: sign-in helpers. Plain words for Supabase errors, and no redirect to another site after login.
import assert from "node:assert/strict";
import { test } from "node:test";
import { authErrorWords, safeNext } from "./auth-words.ts";

test("safeNext keeps paths inside the app", () => {
  assert.equal(safeNext("/approvals"), "/approvals");
  assert.equal(safeNext("/enquiries/enq_1?x=1"), "/enquiries/enq_1?x=1");
});

test("safeNext refuses other sites and empty values", () => {
  for (const bad of [null, "", "//evil.example", "/\\evil.example", "https://evil.example", "javascript:alert(1)"])
    assert.equal(safeNext(bad), "/", String(bad));
});

test("authErrorWords turns Supabase errors into plain words", () => {
  assert.match(authErrorWords(new Error("Invalid login credentials")), /Email or password is wrong/);
  assert.match(authErrorWords(new Error("Email not confirmed")), /confirm your email/);
  assert.match(authErrorWords(new Error("User already registered")), /already has an account/);
  assert.match(authErrorWords(new Error("Anonymous sign-ins are disabled")), /demo account is switched off/);
  assert.match(authErrorWords(new Error("Password should be at least 6 characters")), /at least 8/);
  assert.match(authErrorWords(new Error("Failed to fetch")), /Cannot reach the sign-in service/);
});

test("authErrorWords passes unknown errors through unchanged", () => {
  assert.equal(authErrorWords(new Error("Something new")), "Something new");
  assert.equal(authErrorWords("plain text"), "plain text");
});
