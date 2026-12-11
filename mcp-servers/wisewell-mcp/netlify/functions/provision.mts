// Receives the Shopify/Recharge keys from this repo's GitHub Actions secrets.
//
// Only the "MCP secrets sync" workflow of alsami-cmyk/wisewell-dashboard can
// call it: the request must carry a GitHub Actions OIDC token, verified
// against GitHub's signing keys, for that repository (pinned by id) and that
// workflow file. No shared secret exists anywhere, so nothing sensitive sits
// in the (public) repo. Keys go straight into Netlify Blobs; the response and
// logs only ever contain key names and per-store health.
import type { Config } from "@netlify/functions";
import { createRemoteJWKSet, jwtVerify } from "jose";
import { saveSynced, loadSynced } from "../../lib/credentials.ts";
import { selfTest } from "../../lib/selftest.ts";
import { env } from "../../lib/env.ts";

const ISSUER = "https://token.actions.githubusercontent.com";
const AUDIENCE = "wisewell-mcp-provision";
const JWKS = createRemoteJWKSet(new URL(`${ISSUER}/.well-known/jwks`));

const REPO = env("PROVISION_GITHUB_REPO") || "alsami-cmyk/wisewell-dashboard";
const REPO_ID = env("PROVISION_GITHUB_REPO_ID") || "1203143471";
const WORKFLOW = ".github/workflows/mcp-secrets-sync.yml";
const EVENTS = new Set(["push", "workflow_dispatch", "schedule"]);

/** Map GitHub secret names onto the names the MCP servers read. */
function normalize(name: string): string | null {
  const n = name.toUpperCase();
  if (n === "RECHARGE_API_KEY") return "RECHARGE_API_KEY_UAE"; // repo convention: the bare key is UAE
  if (/^RECHARGE_API_KEY_[A-Z]{2,5}$/.test(n)) return n;
  const tok = n.match(/^SHOPIFY_(?:ACCESS_)?TOKEN_([A-Z]{2,5})$/);
  if (tok) return `SHOPIFY_ACCESS_TOKEN_${tok[1]}`;
  if (/^SHOPIFY_CLIENT_(ID|SECRET)(_[A-Z]{2,5})?$/.test(n)) return n;
  if (/^SHOPIFY_STORE_[A-Z]{2,5}$/.test(n)) return n;
  return null;
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body, null, 2), { status, headers: { "Content-Type": "application/json" } });
}

export default async (req: Request) => {
  if (req.method !== "POST") return json({ error: "POST only" }, 405);

  const jwt = req.headers.get("authorization")?.match(/^Bearer\s+(.+)$/i)?.[1];
  if (!jwt) return json({ error: "missing OIDC token" }, 401);
  let claims: Record<string, any>;
  try {
    ({ payload: claims } = await jwtVerify(jwt, JWKS, { issuer: ISSUER, audience: AUDIENCE }));
  } catch (e: any) {
    return json({ error: `invalid OIDC token: ${e?.code ?? e?.message}` }, 401);
  }
  if (
    claims.repository !== REPO ||
    String(claims.repository_id) !== REPO_ID ||
    !String(claims.workflow_ref ?? "").startsWith(`${REPO}/${WORKFLOW}@`) ||
    !EVENTS.has(claims.event_name)
  ) {
    console.warn(JSON.stringify({ provision: "rejected", repository: claims.repository, workflow_ref: claims.workflow_ref, event: claims.event_name }));
    return json({ error: "token not from the MCP secrets sync workflow" }, 403);
  }

  let body: any;
  try {
    body = await req.json();
  } catch {
    return json({ error: "body must be JSON" }, 400);
  }
  const incoming = body?.secrets;
  if (!incoming || typeof incoming !== "object") return json({ error: "expected {secrets: {...}}" }, 400);

  const values: Record<string, string> = {};
  const ignored: string[] = [];
  for (const [name, raw] of Object.entries(incoming)) {
    const target = normalize(name);
    const value = typeof raw === "string" ? raw.trim() : "";
    if (!target || !value || value.length > 4096) {
      ignored.push(name);
      continue;
    }
    // An explicit store-suffixed secret beats a mapped bare one (e.g. RECHARGE_API_KEY_UAE over RECHARGE_API_KEY).
    if (values[target] && name.toUpperCase() !== target) continue;
    values[target] = value;
  }
  if (Object.keys(values).length === 0) {
    return json({ error: "no usable SHOPIFY_/RECHARGE_ keys in payload; nothing changed", ignored }, 422);
  }

  const previous = await loadSynced(true);
  const synced_at = new Date().toISOString();
  await saveSynced({
    values,
    synced_at,
    source: { repository: claims.repository, workflow_ref: claims.workflow_ref, run_id: String(claims.run_id), sha: claims.sha },
  });
  console.info(JSON.stringify({ provision: "stored", keys: Object.keys(values).sort(), run_id: claims.run_id }));

  const removed = Object.keys(previous?.values ?? {}).filter((k) => !(k in values));
  return json({ stored: Object.keys(values).sort(), removed, ignored, synced_at, selftest: await selfTest() });
};

export const config: Config = {
  path: "/provision",
  rateLimit: { windowSize: 60, windowLimit: 10, aggregateBy: ["ip", "domain"] },
};
