import { test } from "node:test";
import assert from "node:assert/strict";
import {
  CONTACT_TYPE_OPTIONS,
  contactFormProblem,
  contactTypeLabel,
  filterContacts,
  phoneRegionProblem,
} from "./contacts.ts";
import type { Contact } from "./types.ts";

function contact(overrides: Partial<Contact> = {}): Contact {
  return {
    id: "party_1",
    name: "Sharma Steel",
    type: "supplier",
    phone: "919812345678",
    city: "Ludhiana",
    fictional_trial: false,
    identity_verified: false,
    consent_recorded: false,
    revision: "a".repeat(64),
    ...overrides,
  };
}

const items: Contact[] = [
  contact(),
  contact({ id: "party_2", name: "Pune Auto", type: "buyer", phone: null, city: "Pune" }),
  contact({ id: "party_3", name: "FastLane Roadlines", type: "transporter", phone: "919900011223", city: "Delhi" }),
];

test("filterContacts keeps buyer, supplier and transporter categories distinct", () => {
  assert.deepEqual(filterContacts(items, "", "buyer").map((c) => c.id), ["party_2"]);
  assert.deepEqual(filterContacts(items, "", "supplier").map((c) => c.id), ["party_1"]);
  assert.deepEqual(filterContacts(items, "", "transporter").map((c) => c.id), ["party_3"]);
  assert.equal(filterContacts(items, "", "all").length, 3);
});

test("filterContacts searches loaded names, cities, phones and type labels without changing records", () => {
  assert.deepEqual(filterContacts(items, "ludhiana").map((c) => c.id), ["party_1"]);
  assert.deepEqual(filterContacts(items, "98123").map((c) => c.id), ["party_1"]);
  assert.deepEqual(filterContacts(items, "transporter").map((c) => c.id), ["party_3"]);
  assert.deepEqual(filterContacts(items, "pune", "supplier"), []);
});

test("contact type labels cover the three hosted contact categories", () => {
  assert.deepEqual(CONTACT_TYPE_OPTIONS.map((o) => o.value), ["buyer", "supplier", "transporter"]);
  assert.equal(contactTypeLabel("buyer"), "Buyer");
  assert.equal(contactTypeLabel("future"), "future");
});

test("contactFormProblem validates only clear local problems and leaves phone syntax to the API", () => {
  assert.equal(contactFormProblem({ name: "", phone: "", region: "", city: "" }), "Enter a contact name.");
  assert.match(contactFormProblem({ name: "x".repeat(121), phone: "", region: "", city: "" }) ?? "", /120/);
  assert.match(contactFormProblem({ name: "A", phone: "", region: "", city: "x".repeat(121) }) ?? "", /120/);
  assert.match(phoneRegionProblem("", "IN") ?? "", /phone number/);
  assert.match(phoneRegionProblem("9812345678", "IND") ?? "", /two-letter/);
  assert.equal(contactFormProblem({ name: "Sharma Steel", phone: "not-a-number", region: "", city: "" }), null);
  assert.equal(contactFormProblem({ name: "Sharma Steel", phone: "9812345678", region: "IN", city: "Ludhiana" }), null);
});
