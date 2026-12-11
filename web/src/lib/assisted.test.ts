// npm test (node --test, no extra dependencies). The dashboard's Assisted WhatsApp decisions, without a browser.
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import {
  type LinkWindow,
  MOCK_WHATSAPP_URL,
  type Retryable,
  approveThenLink,
  openFreshLink,
  reopenAllowed,
  classifySubmit,
  isManualMode,
  isManualSent,
  manualActions,
  manualProblem,
  modeView,
  nextSubmission,
  retryableAfter,
  runOutcome,
  safeWhatsAppUrl,
  sendTabTo,
} from "./assisted.ts";
import type { ApprovalRequest, Capabilities, DecideOut, SubmitOut, WhatsAppLinkOut } from "./types.ts";

const caps = (over: Partial<Capabilities>): Capabilities => ({
  outbound_mode: "cloud",
  assisted_import: false,
  owner_instructions: false,
  simulation: false,
  dry_run: true,
  ...over,
});
const URL_OK = "https://wa.me/910000009021?text=Namaste%20ji%0AQuote%3A%20Rs%20126.73%2Fpc%20%26%20GST%20%E2%82%B9";
const approval = (over: Partial<ApprovalRequest>): ApprovalRequest => ({
  id: "appr_1",
  run_id: "run_1",
  action: "send_quote",
  args: {},
  preview_text: "hello",
  to_party_id: "b_auto",
  status: "approved",
  created_at: "2026-12-12T10:00:00",
  delivery_status: "awaiting_manual_send",
  ...over,
});
const LINK: WhatsAppLinkOut = {
  approval_id: "appr_1",
  url: URL_OK,
  recipient: { party_id: "b_auto", name: "Pune Auto", phone_masked: "********9021" },
  delivery_status: "awaiting_manual_send",
};
const MANUAL_OK: DecideOut = { ok: true, status: "approved", sent: { manual: true, delivery_status: "awaiting_manual_send" } };

describe("mode discovery", () => {
  test("labels every mode, and unknown when discovery failed", () => {
    assert.equal(modeView(caps({ outbound_mode: "manual", simulation: false })).label, "Assisted WhatsApp");
    assert.equal(modeView(caps({ outbound_mode: "cloud", dry_run: true, simulation: true })).label, "Simulated WhatsApp");
    assert.equal(modeView(caps({ outbound_mode: "cloud", dry_run: true, simulation: false })).label, "Simulated WhatsApp");
    assert.equal(modeView(caps({ outbound_mode: "cloud", dry_run: false })).label, "Cloud WhatsApp");
    assert.equal(modeView(caps({ outbound_mode: "invalid" })).label, "Configuration error");
    assert.equal(modeView(null).label, "Mode unknown");
  });
  test("manual only when the server says so, never guessed", () => {
    assert.equal(isManualMode(null), false);
    assert.equal(isManualMode(caps({ outbound_mode: "invalid" })), false);
    assert.equal(isManualMode(caps({ outbound_mode: "cloud", simulation: false })), false); // simulation off is not manual
    assert.equal(isManualMode(caps({ outbound_mode: "manual" })), true);
  });
  test("a manual decide answer is recognised exactly", () => {
    assert.equal(isManualSent(MANUAL_OK.sent), true);
    assert.equal(isManualSent({ dry_run: true }), false);
    assert.equal(isManualSent({ manual: true }), false);
    assert.equal(isManualSent(null), false);
  });
});

describe("the WhatsApp link", () => {
  test("accepts exactly the backend's Click-to-Chat URL", () => {
    assert.equal(safeWhatsAppUrl(URL_OK), URL_OK);
  });
  for (const bad of [
    "http://wa.me/910000009021?text=x", // not https
    "https://wa.me.evil.example/910000009021?text=x",
    "https://evil.example/910000009021?text=x",
    "https://user:pw@wa.me/910000009021?text=x", // credentials
    "https://wa.me:444/910000009021?text=x", // a port
    "https://wa.me/910000009021?text=x&next=https://evil.example", // more than the text
    "https://wa.me/910000009021?text=x#frag",
    "https://wa.me/+910000009021?text=x",
    "https://wa.me/send?phone=910000009021&text=x",
    "https://wa.me/910000009021",
    "https://WA.ME/910000009021?text=x", // not canonical: never opened as given
    "javascript:alert(1)",
    "not a url",
    42,
    null,
  ])
    test(`refuses ${String(bad)}`, () => assert.equal(safeWhatsAppUrl(bad), null));

  test("a tab opened at click time is sent to the link", () => {
    const seen: string[] = [];
    const tab: LinkWindow = { location: { replace: (u) => seen.push(u) }, close: () => seen.push("closed") };
    assert.equal(sendTabTo(tab, URL_OK), true);
    assert.deepEqual(seen, [URL_OK]);
  });
  test("a blocked popup (no tab) falls back to the button, an unsafe link closes the tab", () => {
    assert.equal(sendTabTo(null, URL_OK), false);
    const seen: string[] = [];
    const tab: LinkWindow = { location: { replace: (u) => seen.push(u) }, close: () => seen.push("closed") };
    assert.equal(sendTabTo(tab, null), false);
    assert.deepEqual(seen, ["closed"]);
    assert.equal(sendTabTo({ ...tab, closed: true }, URL_OK), false);
  });
});

describe("approve, then the link", () => {
  test("success: decide once, link once, the server's exact URL", async () => {
    let decides = 0;
    let links = 0;
    const r = await approveThenLink({
      decide: async () => (decides++, MANUAL_OK),
      link: async () => (links++, LINK),
    });
    assert.equal(r.kind, "link_ready");
    assert.equal(r.kind === "link_ready" && r.url, URL_OK);
    assert.deepEqual([decides, links], [1, 1]);
  });
  test("a failed approval never asks for a link", async () => {
    let links = 0;
    const r = await approveThenLink({
      decide: async () => {
        throw Object.assign(new Error("No WhatsApp contact is registered for b_auto"), { status: 422 });
      },
      link: async () => (links++, LINK),
    });
    assert.equal(r.kind, "decide_failed");
    assert.equal(links, 0);
  });
  test("approval success then link failure: no second approval", async () => {
    let decides = 0;
    const r = await approveThenLink({
      decide: async () => (decides++, MANUAL_OK),
      link: async () => {
        throw new Error("G5 refused");
      },
    });
    assert.equal(r.kind, "link_failed");
    assert.equal(decides, 1);
  });
  test("not a manual answer: no link is asked for", async () => {
    let links = 0;
    const r = await approveThenLink({
      decide: async () => ({ ok: true, status: "approved", sent: { dry_run: true } }),
      link: async () => (links++, LINK),
    });
    assert.equal(r.kind, "not_manual");
    assert.equal(links, 0);
  });
  test("a link that is not Click-to-Chat is never opened", async () => {
    const r = await approveThenLink({ decide: async () => MANUAL_OK, link: async () => ({ ...LINK, url: "https://evil.example/x?text=y" }) });
    assert.equal(r.kind, "bad_link");
  });
});

describe("R1: every later opening asks for a fresh link (no cached URL)", () => {
  // A fake server: decide and link counts, and a link answer that can turn into a refusal.
  function server() {
    const s = {
      decides: 0,
      links: 0,
      refuseNext: false,
      record: approval({}),
      decide: async () => (s.decides++, MANUAL_OK),
      link: async () => {
        s.links++;
        if (s.refuseNext) {
          s.record = approval({ delivery_status: "refused", delivery_error: "[G5] below the walk-away" });
          throw Object.assign(new Error("[G5] below the walk-away. No WhatsApp link was made."), { status: 422 });
        }
        return LINK;
      },
    };
    return s;
  }
  const tabs = () => {
    const log: string[] = [];
    let opened = 0;
    return {
      log,
      count: () => opened,
      openTab: (): LinkWindow => (opened++, { location: { replace: (u) => log.push(u) }, close: () => log.push("closed") }),
    };
  };
  const errorOf = (e: unknown) => ({ status: (e as { status?: number }).status ?? 0, detail: (e as Error).message });
  const open = (s: ReturnType<typeof server>, t: ReturnType<typeof tabs>, mock = false) =>
    openFreshLink({ mock, openTab: t.openTab, link: s.link, reread: async () => s.record, errorOf });

  test("approval happens once; every later open requests a fresh link", async () => {
    const s = server();
    const t = tabs();
    const first = await approveThenLink({ decide: s.decide, link: s.link });
    assert.equal(first.kind, "link_ready");
    for (let i = 0; i < 3; i++) assert.equal((await open(s, t)).kind, "opened");
    assert.deepEqual([s.decides, s.links], [1, 4]); // 1 decision; 1 + 3 links, one per opening
    assert.deepEqual(t.log, [URL_OK, URL_OK, URL_OK]);
  });

  test("approved earlier, refused on a later link request: nothing is opened, the tab is closed", async () => {
    const s = server();
    const t = tabs();
    await approveThenLink({ decide: s.decide, link: s.link }); // a URL was given once
    s.refuseNext = true;
    const r = await open(s, t);
    assert.equal(r.kind, "problem");
    assert.match(r.kind === "problem" ? r.text : "", /Blocked by a safety check/);
    assert.deepEqual(t.log, ["closed"]); // never navigated to the earlier URL
    assert.equal(s.decides, 1);
  });

  test("openFreshLink takes no URL: an earlier link cannot be passed in", () => {
    assert.equal(openFreshLink.length, 1); // one deps object; none of its fields is a URL
  });

  test("owner-confirmed or refused records cannot reopen; unknown or non-manual mode cannot either", () => {
    const manualCaps = caps({ outbound_mode: "manual" });
    assert.equal(reopenAllowed(manualCaps, approval({})), true);
    assert.equal(reopenAllowed(manualCaps, approval({ delivery_status: "owner_confirmed_sent" })), false);
    assert.equal(reopenAllowed(manualCaps, approval({ delivery_status: "refused" })), false);
    assert.equal(reopenAllowed(manualCaps, undefined), false);
    assert.equal(reopenAllowed(null, approval({})), false);
    assert.equal(reopenAllowed(caps({ outbound_mode: "cloud" }), approval({})), false);
    assert.equal(reopenAllowed(caps({ outbound_mode: "invalid" }), approval({})), false);
  });

  test("popup blocked: the fallback opens again with a fresh link and never repeats approval", async () => {
    const s = server();
    const first = await approveThenLink({ decide: s.decide, link: s.link });
    assert.equal(first.kind === "link_ready" && sendTabTo(null, first.url), false); // the browser blocked the tab
    const t = tabs();
    assert.equal((await open(s, t)).kind, "opened"); // the owner presses Open WhatsApp
    assert.deepEqual([s.decides, s.links, t.count()], [1, 2, 1]);
  });

  test("a non-Click-to-Chat answer closes the tab and opens nothing", async () => {
    const t = tabs();
    const r = await openFreshLink({
      mock: false,
      openTab: t.openTab,
      link: async () => ({ ...LINK, url: "https://evil.example/?text=x" }),
      reread: async () => approval({}),
      errorOf,
    });
    assert.equal(r.kind, "problem");
    assert.deepEqual(t.log, ["closed"]);
  });
});

describe("R2: mock mode never navigates", () => {
  test("the mock link is not a WhatsApp link and is refused", () => {
    assert.equal(MOCK_WHATSAPP_URL.startsWith("https:"), false);
    assert.equal(safeWhatsAppUrl(MOCK_WHATSAPP_URL), null);
  });
  test("mock opening opens no tab and navigates nowhere", async () => {
    let opened = 0;
    const r = await openFreshLink({
      mock: true,
      openTab: () => (opened++, null),
      link: async () => ({ ...LINK, url: MOCK_WHATSAPP_URL, recipient: { ...LINK.recipient, phone_masked: "mock (no number)" } }),
      reread: async () => approval({}),
      errorOf: () => ({ status: 0, detail: "" }),
    });
    assert.deepEqual(r, { kind: "mock", masked: "mock (no number)" });
    assert.equal(opened, 0);
  });
  test("mock approval returns no URL to open, even if the mock link looked real", async () => {
    const r = await approveThenLink({ decide: async () => MANUAL_OK, link: async () => LINK, mock: true });
    assert.equal(r.kind, "mock");
    assert.equal("url" in r, false);
  });
});

describe("manual delivery errors and actions", () => {
  test("actions follow the stored record", () => {
    assert.deepEqual(manualActions(approval({})), { canOpen: true, canConfirm: true });
    assert.deepEqual(manualActions(approval({ delivery_status: "owner_confirmed_sent" })), { canOpen: false, canConfirm: false });
    assert.deepEqual(manualActions(approval({ delivery_status: "refused" })), { canOpen: false, canConfirm: false });
    assert.deepEqual(manualActions(approval({ status: "pending", delivery_status: null })), { canOpen: false, canConfirm: false });
    assert.deepEqual(manualActions(null), { canOpen: false, canConfirm: false });
  });
  test("422: missing contact (still waiting) vs a permanent refusal, told apart by the stored record", () => {
    const missing = manualProblem(422, "No WhatsApp contact is registered for b_auto.", approval({}));
    assert.match(missing, /No WhatsApp link was made/);
    assert.doesNotMatch(missing, /safety check/);
    const refused = manualProblem(422, "[G5] below the walk-away.", approval({ delivery_status: "refused" }));
    assert.match(refused, /Blocked by a safety check/);
    assert.match(refused, /Draft it again/);
  });
  test("409: confirmed, refused or an earlier session, from the record and the detail", () => {
    assert.match(manualProblem(409, "x", approval({ delivery_status: "owner_confirmed_sent" })), /already marked this message as sent/);
    assert.match(manualProblem(409, "approved before a restart", approval({})), /approved before a restart/);
  });
  test("503 is a service or configuration problem, not automatically missing contacts", () => {
    const t = manualProblem(503, "Manual WhatsApp contacts are misconfigured", approval({}));
    assert.match(t, /service or configuration/);
    assert.match(manualProblem(503, "agent unavailable", approval({})), /agent unavailable/);
  });
  test("a network error or timeout never claims nothing changed", () => {
    for (const status of [0, -1]) {
      const unread = manualProblem(status, "Cannot reach the API.", null);
      assert.doesNotMatch(unread, /Nothing was changed/i);
      assert.match(unread, /outcome is unknown/);
      assert.match(unread, /check this approval's state before trying again/);
      const read = manualProblem(status, "No answer in time.", approval({}));
      assert.doesNotMatch(read, /Nothing was changed/i);
      assert.match(read, /outcome of this click is unknown/);
      assert.match(read, /check it before trying again/);
    }
  });
  test("expired quotes read as blocked", () => {
    assert.match(manualProblem(422, "the quote expired on 2026-12-07", approval({ delivery_status: "refused" })), /expired/);
  });
});

describe("imports and instructions", () => {
  const out = (status: SubmitOut["status"], replayed = false): SubmitOut => ({ raw_input_id: "raw_1", run_id: "run_9", status, replayed });

  test("HTTP success is not business success: the run status decides", () => {
    assert.equal(runOutcome("done"), "processed");
    assert.equal(runOutcome("waiting_approval"), "waiting_approval");
    assert.equal(runOutcome("blocked"), "blocked");
    assert.equal(runOutcome("error"), "failed");
    assert.equal(runOutcome("budget_exceeded"), "failed");
    assert.equal(runOutcome("running"), "unknown");
    const r = classifySubmit({ ok: true, out: out("error") });
    assert.equal(r.kind === "done" && r.run, "failed");
  });
  test("errors are classified by code and detail", () => {
    const k = (status: number, detail = "") => classifySubmit({ ok: false, status, detail }).kind;
    assert.equal(k(0), "ambiguous");
    assert.equal(k(-1), "ambiguous"); // the 180 s timeout
    assert.equal(k(503, "agent unavailable"), "not_started");
    assert.equal(k(409, "This import is still being processed."), "in_progress");
    assert.equal(k(409, "This instruction is still being worked on."), "in_progress");
    assert.equal(k(409, "This request_id was already used for a different sender or message."), "id_conflict");
    assert.equal(k(409, "This import was accepted but failed while it was processed."), "processing_failed");
    assert.equal(k(500, "failed"), "processing_failed");
    assert.equal(k(422, "text: must not be empty"), "invalid");
    assert.equal(k(404, "unknown party 'zz': pick the sender"), "invalid");
    assert.equal(k(404, "Not Found"), "off");
  });

  const form = { party_id: "s_sharma", text: "  MS angle 83.50\n" };
  let n = 0;
  const newId = () => `00000000-0000-4000-8000-${String(++n).padStart(12, "0")}`;

  test("a new submission gets a fresh id, exact text and sender", () => {
    const a = nextSubmission(null, form, newId);
    const b = nextSubmission(null, form, newId);
    assert.ok("payload" in a && "payload" in b);
    assert.notEqual(a.payload.request_id, b.payload.request_id);
    assert.deepEqual({ ...a.payload, request_id: "" }, { party_id: "s_sharma", text: "  MS angle 83.50\n", request_id: "" });
    const i = nextSubmission(null, { text: "status?" }, newId);
    assert.ok("payload" in i && !("party_id" in i.payload)); // an instruction never names anyone
  });
  test("an ambiguous failure keeps the exact payload; retry reuses the same id", () => {
    const first = nextSubmission(null, form, newId);
    assert.ok("payload" in first);
    const pending = retryableAfter(classifySubmit({ ok: false, status: -1, detail: "timeout" }), first.payload);
    assert.deepEqual(pending, { payload: first.payload, why: "ambiguous" });
    const again = nextSubmission(pending, form, newId);
    assert.ok("payload" in again && again.reused);
    assert.equal(again.payload, first.payload); // the very same object: same text, sender and id
  });
  test("editing after an ambiguous result asks before sending anything new", () => {
    const first = nextSubmission(null, form, newId);
    assert.ok("payload" in first);
    const pending: Retryable = { payload: first.payload, why: "ambiguous" };
    assert.deepEqual(nextSubmission(pending, { ...form, text: "MS angle 84" }, newId), { needsConfirm: true });
    assert.deepEqual(nextSubmission(pending, { ...form, party_id: "s_far" }, newId), { needsConfirm: true });
    const confirmed = nextSubmission(pending, { ...form, text: "MS angle 84" }, newId, true);
    assert.ok("payload" in confirmed && !confirmed.reused && confirmed.payload.request_id !== first.payload.request_id);
  });
  test("a failed processing is never retried under its id, and a new one needs confirmation", () => {
    const first = nextSubmission(null, form, newId);
    assert.ok("payload" in first);
    const pending = retryableAfter(classifySubmit({ ok: false, status: 500, detail: "failed" }), first.payload);
    assert.equal(pending?.why, "failed");
    assert.deepEqual(nextSubmission(pending, form, newId), { needsConfirm: true });
  });
  test("a not-started request (503) is retried as it was, and an edit may simply go as new", () => {
    const first = nextSubmission(null, form, newId);
    assert.ok("payload" in first);
    const pending = retryableAfter(classifySubmit({ ok: false, status: 503, detail: "agent unavailable" }), first.payload);
    const same = nextSubmission(pending, form, newId);
    assert.ok("payload" in same && same.payload.request_id === first.payload.request_id);
    const edited = nextSubmission(pending, { ...form, text: "other" }, newId);
    assert.ok("payload" in edited && !edited.reused);
  });
  test("a finished or refused submission leaves nothing to retry", () => {
    const p = { text: "x", request_id: "id" };
    assert.equal(retryableAfter(classifySubmit({ ok: true, out: out("done") }), p), null);
    assert.equal(retryableAfter(classifySubmit({ ok: false, status: 422, detail: "bad" }), p), null);
    assert.equal(retryableAfter(classifySubmit({ ok: false, status: 409, detail: "already used for a different" }), p), null);
  });
  for (const status of ["error", "budget_exceeded", "running"] as const)
    test(`a run that ended "${status}" gets retry caution, never a quick fresh id`, () => {
      const first = nextSubmission(null, form, newId);
      assert.ok("payload" in first);
      const pending = retryableAfter(classifySubmit({ ok: true, out: out(status) }), first.payload);
      assert.deepEqual(pending, { payload: first.payload, why: "failed" }); // the original payload and id are kept
      assert.deepEqual(nextSubmission(pending, form, newId), { needsConfirm: true });
      assert.deepEqual(nextSubmission(pending, { ...form, text: "something else" }, newId), { needsConfirm: true });
    });
  for (const status of ["done", "waiting_approval", "blocked"] as const)
    test(`a run that ended "${status}" leaves nothing to retry`, () => {
      assert.equal(retryableAfter(classifySubmit({ ok: true, out: out(status) }), { text: "x", request_id: "id" }), null);
    });
  test("in progress (a long agent run) is retried with the same id later", () => {
    const p = { text: "x", request_id: "id" };
    assert.deepEqual(retryableAfter(classifySubmit({ ok: false, status: 409, detail: "still being processed" }), p), {
      payload: p,
      why: "ambiguous",
    });
  });
});
