import { test } from "node:test";
import assert from "node:assert/strict";
import { HostedClient } from "./runtime.ts";
import type { Session } from "./types";

const a: Session = { user: { user_id: "u1", username: "owner" }, memberships: [
  { workspace_id: "w1", role: "owner", kind: "business", state: "active", unit_name: "Factory", verification: "pending" },
  { workspace_id: "w2", role: "member", kind: "trial", state: "active", unit_name: "Sample", verification: "not_applicable" },
], selected_workspace_id: "w1", csrf_token: "memory-csrf" };
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

test("default browser fetch keeps its required global receiver", async () => {
  const original = globalThis.fetch;
  globalThis.fetch = function (this: unknown) { assert.equal(this, globalThis); return Promise.resolve(json(a)); } as typeof fetch;
  try { assert.equal((await new HostedClient().restore())?.user.user_id, "u1"); }
  finally { globalThis.fetch = original; }
});

test("session restoration, cookie and workspace headers, CSRF kept in memory", async () => {
  const calls: { path: string; init: RequestInit }[] = [];
  const fetcher = async (path: string | URL | Request, init?: RequestInit) => { calls.push({ path: String(path), init: init! }); return json(a); };
  const client = new HostedClient("", fetcher as typeof fetch);
  assert.equal((await client.restore())?.selected_workspace_id, "w1");
  await client.request("POST", "/hosted/agent/jobs", { text: "Hello", idempotency_key: "abcdefgh" }, { workspace: true });
  assert.equal(calls[1].init.credentials, "include");
  assert.equal((calls[1].init.headers as Record<string, string>)["X-Udyog-Workspace"], "w1");
  assert.equal((calls[1].init.headers as Record<string, string>)["X-CSRF-Token"], "memory-csrf");
  assert.equal((calls[1].init.headers as Record<string, string>)["Cookie"], undefined);
});

test("voice upload forwards raw audio with workspace and CSRF headers", async () => {
  const calls: { path: string; init: RequestInit }[] = [];
  const fetcher = async (path: string | URL | Request, init?: RequestInit) => {
    calls.push({ path: String(path), init: init! });
    return String(path) === "/auth/session" ? json(a) : json({ transcript: "Buy steel", language: "en" });
  };
  const client = new HostedClient("", fetcher as typeof fetch);
  await client.restore();
  const audio = new Blob(["voice"], { type: "audio/ogg" });
  const result = await client.request<{ transcript: string }>("POST", "/hosted/voice/transcribe", audio, { workspace: true });
  assert.equal(result.transcript, "Buy steel");
  assert.equal(calls[1].init.body, audio);
  assert.equal(calls[1].init.credentials, "include");
  assert.equal((calls[1].init.headers as Record<string, string>)["Content-Type"], "audio/ogg");
  assert.equal((calls[1].init.headers as Record<string, string>)["X-Udyog-Workspace"], "w1");
  assert.equal((calls[1].init.headers as Record<string, string>)["X-CSRF-Token"], "memory-csrf");
});

test("login, workspace switch and logout invalidate old responses", async () => {
  let release!: (value: Response) => void;
  const calls: string[] = [];
  const fetcher = (path: string | URL | Request) => { const p = String(path); calls.push(p);
    if (p === "/auth/login") return Promise.resolve(json(a));
    if (p === "/auth/workspace") return Promise.resolve(json({ ...a, selected_workspace_id: "w2" }));
    if (p === "/auth/logout") return Promise.resolve(json({ ok: true }));
    return new Promise<Response>(resolve => { release = resolve; }); };
  const client = new HostedClient("", fetcher as typeof fetch);
  await client.login("owner", "password1234");
  const pending = client.request("GET", "/contacts", undefined, { workspace: true });
  await client.select("w2");
  release(json([{ id: "old" }]));
  await assert.rejects(pending);
  assert.equal(client.session?.selected_workspace_id, "w2");
  assert.equal(client.session?.memberships.find(m => m.workspace_id === "w2")?.role, "member");
  await client.logout(); assert.equal(client.session, null);
  assert.deepEqual(calls.slice(0, 2), ["/auth/login", "/contacts"]);
});

test("a temporary 429 keeps its Retry-After for the screen to explain", async () => {
  const fetcher = async (path: string | URL | Request) => String(path) === "/auth/login"
    ? new Response(JSON.stringify({ detail: "Too many sign-in attempts. Try again later." }),
      { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "90" } })
    : json(a);
  const client = new HostedClient("", fetcher as typeof fetch);
  await assert.rejects(client.login("owner", "password1234"), (error: unknown & { status: number; retryAfter: number }) =>
    error.status === 429 && error.retryAfter === 90);
  const bare = new HostedClient("", (async () => new Response(JSON.stringify({ detail: "busy" }),
    { status: 503, headers: { "Content-Type": "application/json" } })) as unknown as typeof fetch);
  await assert.rejects(bare.request("GET", "/auth/session"), (error: unknown & { retryAfter: unknown }) => error.retryAfter === null);
});

test("expired session clears account, while network loss preserves it", async () => {
  let status = 200;
  const fetcher = async (path: string | URL | Request) => { if (String(path) === "/auth/login") return json(a); if (status === 0) throw new Error("offline"); return json({ detail: "expired" }, status); };
  const client = new HostedClient("", fetcher as typeof fetch); await client.login("owner", "password1234");
  status = 0; await assert.rejects(client.request("GET", "/contacts", undefined, { workspace: true })); assert.ok(client.session);
  status = 401; await assert.rejects(client.request("GET", "/contacts", undefined, { workspace: true })); assert.equal(client.session, null);
});

test("contact revision conflict does not switch workspace; selection conflict refreshes it", async () => {
  let restores = 0;
  let detail = "contact changed; reload before updating";
  const fetcher = async (path: string | URL | Request) => { if (String(path) === "/auth/login") return json(a); if (String(path) === "/auth/session") { restores++; return json({ ...a, selected_workspace_id: "w2" }); } return json({ detail }, 409); };
  const client = new HostedClient("", fetcher as typeof fetch); await client.login("owner", "password1234");
  await assert.rejects(client.request("PATCH", "/contacts/c1", { expected_revision: "old" }, { workspace: true }));
  assert.equal(restores, 0); assert.equal(client.session?.selected_workspace_id, "w1");
  detail = "The selected workspace has changed. Reload and choose a workspace.";
  await assert.rejects(client.request("GET", "/contacts", undefined, { workspace: true }));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(restores, 1); assert.equal(client.session?.selected_workspace_id, "w2");
});

test("public business and trial registration send no workspace claim or CSRF", async () => {
  const seen: { path: string; init: RequestInit }[] = [];
  const fetcher = async (path: string | URL | Request, init?: RequestInit) => { seen.push({ path: String(path), init: init! }); return json({ next: "login", verification_is_mock: true }, 201); };
  const client = new HostedClient("", fetcher as typeof fetch);
  await client.request("POST", "/auth/register", { kind: "business", username: "owner", password: "longpassword", business: { unit_name: "Factory" } });
  await client.request("POST", "/auth/register", { kind: "trial", username: "trial", password: "longpassword" });
  assert.equal(seen.length, 2);
  assert.equal((seen[0].init.headers as Record<string, string>)["X-Udyog-Workspace"], undefined);
  assert.equal((seen[0].init.headers as Record<string, string>)["X-CSRF-Token"], undefined);
  assert.equal(JSON.parse(seen[1].init.body as string).business, undefined);
});

test("job retry and status read preserve key; approval uses reviewed revision and no link is prefetched", async () => {
  const calls: { path: string; init: RequestInit }[] = [];
  const fetcher = async (path: string | URL | Request, init?: RequestInit) => { const p = String(path); calls.push({ path: p, init: init! });
    if (p === "/auth/login") return json(a);
    if (p === "/hosted/agent/jobs") return json({ job_id: "job1", state: "queued", created: calls.filter(c => c.path === p).length === 1 }, 201);
    if (p.endsWith("/review")) return json({ review_revision: "r1", preview_text: "Exact message", recipient: { phone: "919999999999" } });
    return json({ ok: true, status: "approved", sent_verified: false }); };
  const client = new HostedClient("", fetcher as typeof fetch); await client.login("owner", "longpassword");
  const payload = { text: "Cost this enquiry", idempotency_key: "stablekey123" };
  await client.request("POST", "/hosted/agent/jobs", payload, { workspace: true });
  await client.request("POST", "/hosted/agent/jobs", payload, { workspace: true });
  await client.request("GET", "/hosted/agent/jobs/job1", undefined, { workspace: true });
  const review = await client.request<{ review_revision: string }>("GET", "/hosted/approvals/a1/review", undefined, { workspace: true });
  await client.request("POST", "/hosted/approvals/a1/decide", { approved: true, expected_review: review.review_revision, note: null }, { workspace: true });
  assert.equal(JSON.parse(calls[1].init.body as string).idempotency_key, JSON.parse(calls[2].init.body as string).idempotency_key);
  assert.equal(JSON.parse(calls[5].init.body as string).expected_review, "r1");
  assert.equal(calls.some(c => c.path.includes("whatsapp-link")), false);
});

test("late session restore cannot sign back in after logout", async () => {
  let finish!: (response: Response) => void;
  const fetcher = (path: string | URL | Request) => String(path) === "/auth/session" ? new Promise<Response>(resolve => { finish = resolve; }) : Promise.resolve(json(String(path) === "/auth/login" ? a : { ok: true }));
  const client = new HostedClient("", fetcher as typeof fetch); await client.login("owner", "longpassword");
  const restoring = client.restore(); await client.logout(); finish(json(a)); await restoring;
  assert.equal(client.session, null);
});
test("late 401 from an old request cannot erase a newer login", async () => {
  let finish!: (response: Response) => void; let logins = 0;
  const fetcher = (path: string | URL | Request) => { const p = String(path); if (p === "/auth/login") return Promise.resolve(json({ ...a, user: { user_id: `u${++logins}`, username: "owner" } }));
    if (p === "/contacts") return new Promise<Response>(resolve => { finish = resolve; }); return Promise.resolve(json({ ok: true })); };
  const client = new HostedClient("", fetcher as typeof fetch); await client.login("owner", "longpassword");
  const old = client.request("GET", "/contacts", undefined, { workspace: true });
  await client.login("owner", "longpassword"); finish(json({ detail: "expired" }, 401)); await assert.rejects(old);
  assert.equal(client.session?.user.user_id, "u2");
});
test("late workspace selection cannot restore state after logout", async () => {
  let finish!: (response: Response) => void;
  const fetcher = (path: string | URL | Request) => { const p = String(path); if (p === "/auth/workspace") return new Promise<Response>(resolve => { finish = resolve; }); return Promise.resolve(json(p === "/auth/login" ? a : { ok: true })); };
  const client = new HostedClient("", fetcher as typeof fetch); await client.login("owner", "longpassword");
  const selecting = client.select("w2"); await client.logout(); finish(json({ ...a, selected_workspace_id: "w2" })); await assert.rejects(selecting);
  assert.equal(client.session, null);
});
