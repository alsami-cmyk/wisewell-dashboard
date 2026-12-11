// Shopify Admin API client for multiple Wisewell stores, ported from the
// shopify-mcp server.py. Every call names a store key ("usa", "uae", ...).
//
// Credentials per store, first match wins (each name is looked up in Netlify
// env vars, then in the set synced from GitHub secrets):
//   1. SHOPIFY_ACCESS_TOKEN_<STORE>              permanent shpat_ token
//   2. SHOPIFY_CLIENT_ID_<STORE> + _SECRET_<STORE>  that store's Dev Dashboard app
//   3. SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET     shared app on several stores
// (2) and (3) use the client-credentials grant; tokens are cached until expiry.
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

async function credsFor(store: string) {
  const S = store.toUpperCase();
  const token = await secret(`SHOPIFY_ACCESS_TOKEN_${S}`);
  if (token) return { kind: "static token" as const, token };
  const id = await secret(`SHOPIFY_CLIENT_ID_${S}`);
  const sec = await secret(`SHOPIFY_CLIENT_SECRET_${S}`);
  if (id && sec) return { kind: "per-store app" as const, id, secret: sec };
  const sid = await secret("SHOPIFY_CLIENT_ID");
  const ssec = await secret("SHOPIFY_CLIENT_SECRET");
  if (sid && ssec) return { kind: "shared app" as const, id: sid, secret: ssec };
  return null;
}

export async function authSource(store: string): Promise<string> {
  return (await credsFor(store.toLowerCase()))?.kind ?? "none";
}

const tokenCache = new Map<string, { token: string; expiresAt: number }>();

async function tokenFor(store: string): Promise<string> {
  const key = store.toLowerCase();
  const c = await credsFor(key);
  if (!c) {
    throw new Error(
      `No credentials for store '${key}'. Set SHOPIFY_ACCESS_TOKEN_${key.toUpperCase()} ` +
        `(or SHOPIFY_CLIENT_ID_${key.toUpperCase()} + SHOPIFY_CLIENT_SECRET_${key.toUpperCase()}) ` +
        `as a Netlify env var or GitHub secret, then re-run the MCP secrets sync.`,
    );
  }
  if (c.kind === "static token") return c.token;
  const cached = tokenCache.get(key);
  if (cached && cached.expiresAt - 60_000 > Date.now()) return cached.token;
  const domain = await domainFor(key);
  const r = await fetch(`https://${domain}/admin/oauth/access_token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "client_credentials", client_id: c.id, client_secret: c.secret }),
  });
  const text = await r.text();
  if (!r.ok) throw upstreamError("Shopify token exchange", r.status, text);
  const data = JSON.parse(text);
  tokenCache.set(key, { token: data.access_token, expiresAt: Date.now() + (Number(data.expires_in) || 86399) * 1000 });
  return data.access_token;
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
