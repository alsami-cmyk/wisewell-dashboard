// Public health page: whether each store's credentials work. Booleans and
// HTTP status codes only; no names, scopes or data.
import type { Config } from "@netlify/functions";
import { selfTest } from "../../lib/selftest.ts";
import { loadSynced } from "../../lib/credentials.ts";

let cached: { at: number; body: unknown } | null = null;

function summarize(group: Record<string, any>) {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(group)) {
    out[k] = v.ok ? "ok" : `error${String(v.error ?? "").match(/error (\d{3})/)?.[1] ? " " + v.error.match(/error (\d{3})/)[1] : ""}`;
  }
  return out;
}

export default async () => {
  if (!cached || Date.now() - cached.at > 5 * 60_000) {
    const t = await selfTest();
    const synced = await loadSynced();
    cached = {
      at: Date.now(),
      body: { checked_at: new Date().toISOString(), synced_at: synced?.synced_at ?? null, shopify: summarize(t.shopify), recharge: summarize(t.recharge) },
    };
  }
  return new Response(JSON.stringify(cached.body, null, 2), { headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });
};

export const config: Config = {
  path: "/health",
  rateLimit: { windowSize: 60, windowLimit: 20, aggregateBy: ["ip", "domain"] },
};
