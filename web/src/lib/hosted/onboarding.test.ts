import { test } from "node:test";
import assert from "node:assert/strict";
import {
  PASSWORD_MAX, PASSWORD_MIN, loginPasswordProblem, normalizeUsername, passwordHint, passwordProblem, registrationKind,
  retryMessage, searchForTab, tabFromSearch, tabsFor, usernameProblem,
} from "./onboarding.ts";

test("the password minimum is eight code points everywhere, with a maximum that is refused not truncated", () => {
  assert.equal(PASSWORD_MIN, 8);
  assert.equal(PASSWORD_MAX, 128);
  assert.equal(passwordProblem(""), "Enter a password.");
  assert.equal(passwordProblem("", { required: false }), null);
  assert.equal(passwordProblem("1234567"), "Use at least 8 characters.");
  assert.equal(passwordProblem("12345678"), null);
  assert.equal(passwordProblem("🔥".repeat(8)), null); // emoji count as one code point each
  assert.equal(passwordProblem("x".repeat(128)), null);
  assert.equal(passwordProblem("x".repeat(129)), "Use at most 128 characters.");
  assert.match(passwordHint(), /At least 8 characters/);
});

test("signing in requires a password but never applies the new-password minimum", () => {
  assert.equal(loginPasswordProblem(""), "Enter a password.");
  assert.equal(loginPasswordProblem("old-pw"), null); // a legacy password shorter than 8 still signs in
  assert.equal(loginPasswordProblem("12345678"), null);
});

test("usernames match the API rule after the same lowercasing", () => {
  assert.equal(normalizeUsername("  Asha.Fab_1 "), "asha.fab_1");
  assert.equal(usernameProblem("Asha.Fab_1"), null);
  for (const bad of ["", "ab", "a".repeat(33), "as ha", "asha@x", "आशा"]) {
    assert.notEqual(usernameProblem(bad), null, bad);
  }
});

test("only the sections a role may open are reachable through the URL", () => {
  assert.deepEqual(tabsFor("owner"), ["activity", "rates", "enquiries", "contacts", "approvals", "settings"]);
  assert.deepEqual(tabsFor("member"), ["activity", "rates", "enquiries"]);
  assert.equal(tabFromSearch("", "owner"), "activity");
  assert.equal(tabFromSearch("?tab=contacts", "owner"), "contacts");
  assert.equal(tabFromSearch("?tab=approvals", "owner"), "approvals");
  assert.equal(tabFromSearch("?tab=approvals", "member"), "activity"); // unauthorized deep link is clamped
  assert.equal(tabFromSearch("?tab=rates", "member"), "rates");
  assert.equal(tabFromSearch("?tab=enquiries", "owner"), "enquiries");
  assert.equal(tabFromSearch("?tab=contacts", "member"), "activity");
  assert.equal(tabFromSearch("?tab=unknown", "owner"), "activity");
  assert.equal(tabFromSearch("?tab=", "owner"), "activity");
});

test("tab URLs are bookmarkable and preserve unrelated parameters", () => {
  assert.equal(searchForTab("activity", "?tab=contacts"), "");
  assert.equal(searchForTab("activity", "?run=r1&tab=contacts"), "?run=r1");
  assert.equal(searchForTab("contacts", ""), "?tab=contacts");
  assert.equal(searchForTab("approvals", "?run=r1"), "?run=r1&tab=approvals");
  assert.equal(searchForTab("rates", ""), "?tab=rates");
  assert.equal(searchForTab("enquiries", "?tab=rates"), "?tab=enquiries");
  assert.equal(tabFromSearch(searchForTab("contacts", "?run=r1"), "owner"), "contacts");
});

test("a trial form is offered exactly when the operator enabled it, and never for a business-only build", () => {
  assert.equal(registrationKind(["business", "trial"], true), "trial");
  assert.equal(registrationKind(["business", "trial"], false), "business");
  assert.equal(registrationKind(["trial"], false), "trial");
  assert.equal(registrationKind(["business"], true), "business");
  assert.equal(registrationKind([], true), null);
});

test("rate-limit replies turn into a waiting time a person can act on", () => {
  assert.equal(retryMessage(null), null);
  assert.equal(retryMessage(0), null);
  assert.equal(retryMessage(1), "Try again in 1 second.");
  assert.equal(retryMessage(45), "Try again in 45 seconds.");
  assert.equal(retryMessage(60), "Try again in about 1 minute.");
  assert.equal(retryMessage(601), "Try again in about 11 minutes.");
  assert.equal(retryMessage(7200), "Try again in about 2 hours.");
});
