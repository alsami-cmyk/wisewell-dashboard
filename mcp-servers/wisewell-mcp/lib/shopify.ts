// Shopify Admin API client for multiple Wisewell stores, ported from the
// shopify-mcp server.py. Every call names a store key ("usa", "uae", ...).
//
// Credentials per store, tried in this order (each name is looked up in Netlify
// env vars, then in the set synced from GitHub secrets):
//   1. SHOPIFY_CLIENT_ID_<STORE> + _SECRET_<STORE>  that store's Dev Dashboard app
//   2. SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET     shared app (e.g. FKApp) on several stores
//   3. SHOPIFY_ACCESS_TOKEN_<STORE>                  permanent shpat_ token
// Apps come first because they carry the deliberately chosen read scopes; the
// older per-store tokens are narrower. If an app's token exchange fails (e.g.
// the app is not installed on that store) the next option is used. (1) and (2)
// use the client-credentials grant; tokens are cached until expiry.
import { parse, Kind } from "graphql";
import { env } from "./env.ts";
import { secret, namesWithPrefix } from "./credentials.ts";
import { upstreamError } from "./util.ts";

export const API_VERSION = env("SHOPIFY_API_VERSION") || "2026-07";

const DEFAULT_STORES: Record<string, string> = {
  usa: "sebastien-566.myshopify.com",
  uae: "wisewell-uae.myshopify.com",
};

const DOMAIN_RE = /^[a-z0-9][a-z0-9-]*\.myshopify\.com$/;

function parseStoresEnv(raw: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const part of raw.split(",")) {
    const [k, d] = part.split(":").map((s) => (s ?? "").trim());
    if (k && d) out[k.toLowerCase()] = d.toLowerCase();
  }
  return out;
}

/** store key -> myshopify domain. Defaults, then SHOPIFY_STORE_<X>, then SHOPIFY_STORES. */
export async function stores(): Promise<Record<string, string>> {
  const out: Record<string, string> = { ...DEFAULT_STORES };
  for (const name of await namesWithPrefix("SHOPIFY_STORE_")) {
    const key = name.slice("SHOPIFY_STORE_".length).toLowerCase();
    const domain = (await secret(name)).toLowerCase().replace(/^https?:\/\//, "").replace(/\/.*$/, "");
    if (key && DOMAIN_RE.test(domain)) out[key] = domain;
  }
  Object.assign(out, parseStoresEnv(env("SHOPIFY_STORES")));
  for (const [k, d] of Object.entries(out)) if (!DOMAIN_RE.test(d)) delete out[k];
  return out;
}

export async function domainFor(store: string): Promise<string> {
  const key = (store ?? "").trim().toLowerCase();
  const all = await stores();
  if (!all[key]) throw new Error(`Unknown store '${store}'. Configured: ${Object.keys(all).join(", ")}`);
  return all[key];
}

type Cred =
  | { kind: "per-store app" | "shared app"; id: string; secret: string }
  | { kind: "static token"; token: string };

async function candidates(store: string): Promise<Cred[]> {
  const S = store.toUpperCase();
  const out: Cred[] = [];
  const id = await secret(`SHOPIFY_CLIENT_ID_${S}`);
  const sec = await secret(`SHOPIFY_CLIENT_SECRET_${S}`);
  if (id && sec) out.push({ kind: "per-store app", id, secret: sec });
  const sid = await secret("SHOPIFY_CLIENT_ID");
  const ssec = await secret("SHOPIFY_CLIENT_SECRET");
  if (sid && ssec) out.push({ kind: "shared app", id: sid, secret: ssec });
  const token = await secret(`SHOPIFY_ACCESS_TOKEN_${S}`);
  if (token) out.push({ kind: "static token", token });
  return out;
}

const tokenCache = new Map<string, { token: string; expiresAt: number }>();
const failedExchange = new Map<string, number>(); // "<store>:<client id>" -> retry-after epoch ms
const lastUsed = new Map<string, string>();

/** Which credential a store uses (or will try first). */
export async function authSource(store: string): Promise<string> {
  const key = store.toLowerCase();
  const list = await candidates(key);
  if (!list.length) return "none";
  return lastUsed.get(key) ?? list.map((c) => c.kind).join(" -> ");
}

async function exchange(store: string, c: { id: string; secret: string }): Promise<string> {
  const cacheKey = `${store}:${c.id}`;
  const cached = tokenCache.get(cacheKey);
  if (cached && cached.expiresAt - 60_000 > Date.now()) return cached.token;
  if ((failedExchange.get(cacheKey) ?? 0) > Date.now()) throw new Error("token exchange failed recently");
  const domain = await domainFor(store);
  const r = await fetch(`https://${domain}/admin/oauth/access_token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "client_credentials", client_id: c.id, client_secret: c.secret }),
  });
  const text = await r.text();
  if (!r.ok) {
    failedExchange.set(cacheKey, Date.now() + 10 * 60_000);
    throw upstreamError("Shopify token exchange", r.status, text);
  }
  const data = JSON.parse(text);
  tokenCache.set(cacheKey, { token: data.access_token, expiresAt: Date.now() + (Number(data.expires_in) || 86399) * 1000 });
  return data.access_token;
}

async function tokenFor(store: string): Promise<string> {
  const key = store.toLowerCase();
  const list = await candidates(key);
  if (!list.length) {
    throw new Error(
      `No credentials for store '${key}'. Add SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET (app installed on the store) ` +
        `or SHOPIFY_TOKEN_${key.toUpperCase()} as GitHub secrets and re-run the MCP secrets sync workflow.`,
    );
  }
  const errors: string[] = [];
  for (const c of list) {
    try {
      const token = c.kind === "static token" ? c.token : await exchange(key, c);
      lastUsed.set(key, c.kind);
      return token;
    } catch (e: any) {
      errors.push(`${c.kind}: ${e?.message ?? e}`);
    }
  }
  throw new Error(`No working credentials for store '${key}'. ${errors.join(" | ")}`);
}

/** Throws unless every operation in the document is a query (no mutations/subscriptions). */
export function assertReadOnly(query: string): void {
  let doc;
  try {
    doc = parse(query);
  } catch (e: any) {
    throw new Error(`GraphQL syntax error: ${e?.message ?? e}`);
  }
  for (const def of doc.definitions) {
    if (def.kind === Kind.OPERATION_DEFINITION && def.operation !== "query") {
      throw new Error(
        `This connector is read-only: '${def.operation}' operations are blocked. Only queries are allowed.`,
      );
    }
  }
}

export async function graphql(store: string, query: string, variables?: Record<string, unknown>) {
  assertReadOnly(query);
  const domain = await domainFor(store);
  const token = await tokenFor(store);
  const r = await fetch(`https://${domain}/admin/api/${API_VERSION}/graphql.json`, {
    method: "POST",
    headers: { "X-Shopify-Access-Token": token, "Content-Type": "application/json" },
    body: JSON.stringify({ query, variables: variables ?? {} }),
  });
  const text = await r.text();
  if (!r.ok) throw upstreamError("Shopify", r.status, text);
  return JSON.parse(text);
}

export async function restGet(store: string, path: string, params?: Record<string, unknown>) {
  if (!path || /:\/\/|\.\.|[\s#]/.test(path)) throw new Error("Invalid path. Use a resource path like '/orders.json'.");
  let p = path.startsWith("/") ? path : `/${path}`;
  if (!p.startsWith("/admin")) p = `/admin/api/${API_VERSION}${p}`;
  const domain = await domainFor(store);
  const url = new URL(`https://${domain}${p}`);
  for (const [k, v] of Object.entries(params ?? {})) if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
  const token = await tokenFor(store);
  const r = await fetch(url, { headers: { "X-Shopify-Access-Token": token } });
  const text = await r.text();
  if (!r.ok) throw upstreamError("Shopify", r.status, text);
  const body = JSON.parse(text);
  // Surface REST cursor pagination so the caller can fetch the next page.
  const link = r.headers.get("link");
  if (link) {
    const next = link.match(/<[^>]*[?&]page_info=([^&>]+)[^>]*>;\s*rel="next"/);
    if (next) body._next_page_info = decodeURIComponent(next[1]);
  }
  return body;
}

export const SHOP_INFO_QUERY = `{
  shop {
    name
    myshopifyDomain
    primaryDomain { url }
    currencyCode
    billingAddress { country }
    plan { displayName }
    enabledPresentmentCurrencies
    ianaTimezone
  }
  currentAppInstallation { accessScopes { handle } }
}`;

export async function shopInfo(store: string) {
  return graphql(store, SHOP_INFO_QUERY);
}
