// Recharge API client for the Wisewell Recharge stores (one API key per store).
// Keys: RECHARGE_API_KEY_<STORE> (e.g. RECHARGE_API_KEY_UAE), looked up in
// Netlify env vars, then in the set synced from GitHub secrets.
import { namesWithPrefix, secret } from "./credentials.ts";
import { upstreamError } from "./util.ts";

export const DEFAULT_VERSION = "2021-11";
const BASE = "https://api.rechargeapps.com";
const KNOWN = ["uae", "usa", "ksa"];

/** Store keys that have an API key configured. */
export async function stores(): Promise<string[]> {
  const keys = new Set<string>();
  for (const name of await namesWithPrefix("RECHARGE_API_KEY_")) {
    const k = name.slice("RECHARGE_API_KEY_".length).toLowerCase();
    if (/^[a-z]{2,5}$/.test(k) && (await secret(name))) keys.add(k);
  }
  const rank = (k: string) => (KNOWN.includes(k) ? KNOWN.indexOf(k) : 99);
  return [...keys].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
}

async function keyFor(store: string): Promise<string> {
  const S = (store ?? "").trim().toUpperCase();
  const key = /^[A-Z]{2,5}$/.test(S) ? await secret(`RECHARGE_API_KEY_${S}`) : "";
  if (!key) {
    const known = await stores();
    throw new Error(`Unknown or unconfigured Recharge store '${store}'. Configured: ${known.join(", ") || "(none)"}`);
  }
  return key;
}

export async function get(store: string, path: string, params?: Record<string, unknown>, version = DEFAULT_VERSION) {
  if (!path || /:\/\/|\.\.|[\s#]/.test(path)) throw new Error("Invalid path. Use a resource path like '/subscriptions'.");
  const p = path.startsWith("/") ? path : `/${path}`;
  const url = new URL(`${BASE}${p}`);
  for (const [k, v] of Object.entries(params ?? {})) {
    if (v === undefined || v === null) continue;
    url.searchParams.set(k, Array.isArray(v) ? v.join(",") : String(v));
  }
  const r = await fetch(url, {
    headers: {
      "X-Recharge-Access-Token": await keyFor(store),
      "X-Recharge-Version": version || DEFAULT_VERSION,
      Accept: "application/json",
    },
  });
  const text = await r.text();
  if (!r.ok) throw upstreamError("Recharge", r.status, text);
  return text ? JSON.parse(text) : {};
}

/**
 * GET with cursor pagination (2021-11 API): follows next_cursor up to maxPages
 * and concatenates the list. With a cursor Recharge accepts only `limit`.
 */
export async function getPaged(
  store: string,
  path: string,
  params: Record<string, unknown> = {},
  maxPages = 1,
  version = DEFAULT_VERSION,
) {
  const first = await get(store, path, params, version);
  const listKey = Object.keys(first).find((k) => Array.isArray(first[k]));
  if (!listKey || maxPages <= 1) return first;
  const items = [...first[listKey]];
  let next = first.next_cursor;
  let pages = 1;
  while (next && pages < maxPages) {
    const page = await get(store, path, { cursor: next, limit: params.limit ?? 250 }, version);
    items.push(...(page[listKey] ?? []));
    next = page.next_cursor;
    pages++;
  }
  return { [listKey]: items, count: items.length, pages_fetched: pages, next_cursor: next ?? null };
}

export async function storeInfo(store: string) {
  return get(store, "/store");
}
