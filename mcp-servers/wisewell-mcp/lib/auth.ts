// Access control for the MCP endpoints.
// claude.ai custom connectors cannot send custom headers, so the access token
// rides in the URL path (/shopify/<token>). Claude Code and other clients may
// instead send "Authorization: Bearer <token>" to /shopify.
import { createHash, timingSafeEqual } from "node:crypto";
import { env } from "./env.ts";

function same(a: string, b: string): boolean {
  // Hash both sides so the comparison is constant-time and length-independent.
  const ha = createHash("sha256").update(a).digest();
  const hb = createHash("sha256").update(b).digest();
  return timingSafeEqual(ha, hb);
}

export function accessToken(): string {
  return env("MCP_ACCESS_TOKEN");
}

/** Returns null when allowed, or the Response to send when not. */
export function checkAccess(req: Request, pathToken?: string): Response | null {
  const expected = accessToken();
  if (!expected || expected.length < 32) {
    return new Response("Server not configured", { status: 503 });
  }
  if (pathToken) {
    return same(pathToken, expected) ? null : new Response("Not found", { status: 404 });
  }
  const m = req.headers.get("authorization")?.match(/^Bearer\s+(.+)$/i);
  if (m && same(m[1].trim(), expected)) return null;
  return new Response("Unauthorized", { status: 401 });
}
