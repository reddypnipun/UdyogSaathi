import { test } from "node:test";
import assert from "node:assert/strict";
import { proxyHosted, trustedClientAddress } from "./proxy.ts";

test("same-origin proxy strips /api and forwards only auth, CSRF and workspace context", async () => {
  let upstreamUrl = ""; let forwarded!: RequestInit;
  const fetcher = async (url: URL | RequestInfo, init?: RequestInit) => { upstreamUrl = String(url); forwarded = init!;
    return new Response(JSON.stringify({ ok: true }), { headers: { "Set-Cookie": "__Host-udyog_session=opaque; Path=/; Secure; HttpOnly; SameSite=Lax", "Content-Type": "application/json", "Cache-Control": "no-store" } }); };
  const request = new Request("https://app.example.test/api/auth/workspace?x=1", { method: "POST", headers: { "Origin": "https://app.example.test", "Cookie": "__Host-udyog_session=opaque", "X-CSRF-Token": "csrf", "X-Udyog-Workspace": "wsp_123", "Authorization": "never-forward", "Content-Type": "application/json" }, body: '{"workspace_id":"wsp_123"}' });
  const result = await proxyHosted(request, ["auth", "workspace"], "http://api.internal:8000", fetcher as typeof fetch);
  assert.equal(upstreamUrl, "http://api.internal:8000/auth/workspace?x=1");
  const headers = forwarded.headers as Headers;
  assert.equal(headers.get("origin"), "https://app.example.test");
  assert.equal(headers.get("cookie"), "__Host-udyog_session=opaque");
  assert.equal(headers.get("x-csrf-token"), "csrf");
  assert.equal(headers.get("x-udyog-workspace"), "wsp_123");
  assert.equal(headers.get("authorization"), null);
  assert.match(result.headers.get("set-cookie") ?? "", /Secure; HttpOnly/);
});
test("client address for throttling: never the browser's list; one validated edge value only when trusted", async () => {
  const seen: (string | null)[] = [];
  const fetcher = (async (_url: URL | RequestInfo, init?: RequestInit) => { seen.push((init!.headers as Headers).get("x-forwarded-for")); return new Response("{}"); }) as typeof fetch;
  const req = (xff?: string) => new Request("https://app.test/api/auth/login", { headers: xff ? { "X-Forwarded-For": xff } : {} });
  await proxyHosted(req("6.6.6.6"), ["health"], "http://api.internal:8000", fetcher); // default: edge not trusted
  await proxyHosted(req("6.6.6.6, 203.0.113.9"), ["health"], "http://api.internal:8000", fetcher, { trustEdgeForwardedFor: true });
  await proxyHosted(req("6.6.6.6, 2001:db8::7"), ["health"], "http://api.internal:8000", fetcher, { trustEdgeForwardedFor: true });
  await proxyHosted(req("203.0.113.9, not-an-ip"), ["health"], "http://api.internal:8000", fetcher, { trustEdgeForwardedFor: true });
  await proxyHosted(req(), ["health"], "http://api.internal:8000", fetcher, { trustEdgeForwardedFor: true });
  assert.deepEqual(seen, [null, "203.0.113.9", "2001:db8::7", null, null]);
  assert.equal(trustedClientAddress(new Headers({ "X-Forwarded-For": "1.1.1.1,  198.51.100.4 " }), true), "198.51.100.4");
  assert.equal(trustedClientAddress(new Headers({ "X-Forwarded-For": "198.51.100.4" }), false), null);
});
test("a 429 Retry-After reaches the browser through the proxy", async () => {
  const fetcher = (async () => new Response(JSON.stringify({ detail: "slow down" }),
    { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "120" } })) as typeof fetch;
  const result = await proxyHosted(new Request("https://app.test/api/auth/login", { method: "POST" }),
    ["auth", "login"], "http://api.internal:8000", fetcher);
  assert.equal(result.status, 429);
  assert.equal(result.headers.get("retry-after"), "120");
  assert.equal(result.headers.get("cache-control"), "no-store");
});

test("proxy rejects missing target, traversal and oversized request without upstream access", async () => {
  const forbidden = (() => { throw new Error("upstream called"); }) as typeof fetch;
  assert.equal((await proxyHosted(new Request("https://app.test/api/x"), ["x"], undefined, forbidden)).status, 503);
  assert.equal((await proxyHosted(new Request("https://app.test/api/x"), [".."], "http://api.internal:8000", forbidden)).status, 404);
  assert.equal((await proxyHosted(new Request("https://app.test/api/x", { method: "POST", body: "x".repeat(16385) }), ["x"], "http://api.internal:8000", forbidden)).status, 413);
});

test("voice upload has a narrow 2 MiB exception and keeps authorization headers", async () => {
  let seen: RequestInit | undefined;
  const fetcher = (async (_url: URL | RequestInfo, init?: RequestInit) => { seen = init; return new Response("{}"); }) as typeof fetch;
  const headers = { "Content-Type": "audio/ogg", "Cookie": "session=opaque", "X-Udyog-Workspace": "wsp_123", "X-CSRF-Token": "csrf" };
  const path = ["hosted", "voice", "transcribe"];
  const allowed = new Request("https://app.test/api/hosted/voice/transcribe", { method: "POST", headers, body: "x".repeat(16385) });
  assert.equal((await proxyHosted(allowed, path, "http://api.internal:8000", fetcher)).status, 200);
  assert.equal((seen!.headers as Headers).get("x-csrf-token"), "csrf");
  assert.equal((seen!.headers as Headers).get("x-udyog-workspace"), "wsp_123");
  const tooLarge = new Request("https://app.test/api/hosted/voice/transcribe", { method: "POST", headers, body: "x".repeat(2 * 1024 * 1024 + 1) });
  assert.equal((await proxyHosted(tooLarge, path, "http://api.internal:8000", fetcher)).status, 413);
});
