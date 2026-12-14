import { proxyHosted } from "@/lib/hosted/proxy";

type Context = { params: Promise<{ path: string[] }> };
async function handle(request: Request, context: Context) {
  if (process.env.NEXT_PUBLIC_HOSTED_MODE !== "1") return Response.json({ detail: "not found" }, { status: 404 });
  const { path } = await context.params;
  return proxyHosted(request, path, process.env.UDYOG_API_INTERNAL_URL, fetch,
    { trustEdgeForwardedFor: process.env.UDYOG_TRUST_EDGE_FORWARDED_FOR === "1" });
}
export { handle as GET, handle as HEAD, handle as POST, handle as PUT, handle as PATCH, handle as DELETE, handle as OPTIONS };
