// Server-only, fixed-target HTTP proxy. The browser sees /api/* on the dashboard's own origin.
import { isIP } from "node:net";

const FORWARD = ["accept", "content-type", "cookie", "origin", "x-csrf-token", "x-udyog-workspace"];
const RETURN = ["content-type", "set-cookie", "cache-control", "retry-after", "x-content-type-options"];
const BODY_LIMIT = 16 * 1024;

// The client address the API's login/registration throttle buckets by. The browser's own X-Forwarded-For is never
// relayed (uvicorn trusting "*" takes the LEFTMOST entry, which the client writes). Only when the operator has
// verified that the edge in front of this server APPENDS the connecting address (UDYOG_TRUST_EDGE_FORWARDED_FOR=1)
// is the rightmost entry taken, and then only if it is a plain IP literal. Otherwise nothing is sent and the API
// sees this server's address: one shared bucket, which throttles more, never less.
export function trustedClientAddress(headers: Headers, trustEdge: boolean): string | null {
  if (!trustEdge) return null;
  const chain = headers.get("x-forwarded-for");
  if (!chain) return null;
  const last = chain.split(",").pop()?.trim() ?? "";
  return last.length <= 45 && isIP(last) !== 0 ? last : null;
}

export async function proxyHosted(request: Request, segments: string[], internal: string | undefined,
  fetcher: typeof fetch = fetch, options: { trustEdgeForwardedFor?: boolean } = {}): Promise<Response> {
  if (!internal) return Response.json({ detail: "hosted API proxy is not configured" }, { status: 503 });
  let base: URL;
  try { base = new URL(internal); } catch { return Response.json({ detail: "hosted API proxy is not configured" }, { status: 503 }); }
  if (!(["http:", "https:"].includes(base.protocol)) || base.username || base.password || base.search || base.hash || base.pathname !== "/")
    return Response.json({ detail: "hosted API proxy is not configured" }, { status: 503 });
  if (segments.length === 0 || segments.some(segment => !segment || segment === "." || segment === ".."))
    return Response.json({ detail: "invalid API path" }, { status: 404 });
  const path = segments.map(encodeURIComponent).join("/");
  const url = new URL(`/${path}${new URL(request.url).search}`, base);
  const headers = new Headers();
  for (const name of FORWARD) { const value = request.headers.get(name); if (value !== null) headers.set(name, value); }
  const client = trustedClientAddress(request.headers, options.trustEdgeForwardedFor === true);
  if (client !== null) headers.set("x-forwarded-for", client); // exactly one validated value, never the browser's list
  const bodyLimit = request.method === "POST" && segments.join("/") === "hosted/voice/transcribe"
    ? 16 * 1024 * 1024 : BODY_LIMIT;
  let body: ArrayBuffer | undefined;
  if (!["GET", "HEAD"].includes(request.method)) {
    if (Number(request.headers.get("content-length") ?? 0) > bodyLimit)
      return Response.json({ detail: "request too large" }, { status: 413 });
    body = await request.arrayBuffer();
    if (body.byteLength > bodyLimit) return Response.json({ detail: "request too large" }, { status: 413 });
  }
  try {
    const upstream = await fetcher(url, { method: request.method, headers, body, cache: "no-store", redirect: "manual",
      signal: AbortSignal.timeout(bodyLimit > BODY_LIMIT ? 75_000 : 30_000) });
    const responseHeaders = new Headers();
    for (const name of RETURN) { const value = upstream.headers.get(name); if (value !== null) responseHeaders.set(name, value); }
    responseHeaders.set("Cache-Control", "no-store");
    return new Response(request.method === "HEAD" ? null : await upstream.arrayBuffer(), { status: upstream.status, headers: responseHeaders });
  } catch { return Response.json({ detail: "hosted API temporarily unavailable" }, { status: 503, headers: { "Cache-Control": "no-store" } }); }
}
