// Local end-to-end test: drives the real function handlers with MCP JSON-RPC
// requests; Shopify and Recharge are mocked. No network, no real credentials.
import assert from "node:assert/strict";

const TOKEN = "t".repeat(64);
process.env.MCP_ACCESS_TOKEN = TOKEN;
process.env.SHOPIFY_ACCESS_TOKEN_USA = "shpat_test_usa";
process.env.RECHARGE_API_KEY_UAE = "rk_test_uae";
process.env.RECHARGE_API_KEY_KSA = "rk_test_ksa";

const calls: { url: string; headers: Record<string, string>; body?: string }[] = [];
const realFetch = globalThis.fetch;
globalThis.fetch = (async (input: any, init: any = {}) => {
  const url = String(input instanceof URL ? input : input.url ?? input);
  const headers = Object.fromEntries(new Headers(init.headers ?? {}).entries());
  calls.push({ url, headers, body: init.body?.toString() });
  const j = (b: unknown, s = 200, h: Record<string, string> = {}) =>
    new Response(JSON.stringify(b), { status: s, headers: { "content-type": "application/json", ...h } });
  if (url.includes("sebastien-566.myshopify.com/admin/api/") && url.endsWith("graphql.json"))
    return j({ data: { shop: { name: "Wisewell USA", currencyCode: "USD", myshopifyDomain: "sebastien-566.myshopify.com" }, currentAppInstallation: { accessScopes: [{ handle: "read_orders" }] } } });
  if (url.includes("sebastien-566.myshopify.com/admin/api/") && url.includes("/orders.json"))
    return j({ orders: [{ id: 1 }] }, 200, { link: '<https://sebastien-566.myshopify.com/admin/api/2026-07/orders.json?limit=1&page_info=abc123>; rel="next"' });
  if (url === "https://sebastien-566.myshopify.com/admin/oauth/access_token")
    return j({ access_token: "app_token_usa", expires_in: 86399 });
  if (url === "https://wisewell-uae.myshopify.com/admin/oauth/access_token")
    return j({ error: "app_not_installed" }, 400);
  if (url.includes("wisewell-uae.myshopify.com/admin/api/") && url.endsWith("graphql.json"))
    return j({ data: { shop: { name: "Wisewell AE", currencyCode: "AED" }, currentAppInstallation: { accessScopes: [] } } });
  if (url.startsWith("https://api.rechargeapps.com/store")) return j({ store: { name: "Wisewell UAE", currency: "AED" } });
  if (url.startsWith("https://api.rechargeapps.com/subscriptions")) {
    const u = new URL(url);
    if (u.searchParams.get("customer_id")) return j({ subscriptions: [{ id: 900 }] });
    if (u.searchParams.get("cursor") === "c2") return j({ subscriptions: [{ id: 3 }], next_cursor: null });
    return j({ subscriptions: [{ id: 1 }, { id: 2 }], next_cursor: "c2" });
  }
  if (url.startsWith("https://api.rechargeapps.com/customers")) {
    const u = new URL(url);
    return j({ customers: u.searchParams.get("email") === "a@b.com" && headers["x-recharge-access-token"] === "rk_test_uae" ? [{ id: 77, email: "a@b.com" }] : [] });
  }
  if (url.startsWith("https://api.rechargeapps.com/charges")) return j({ charges: [{ id: 5 }] });
  return realFetch(input, init);
}) as typeof fetch;

const shopifyFn = (await import("../netlify/functions/shopify.mts")).default;
const rechargeFn = (await import("../netlify/functions/recharge.mts")).default;
const provisionFn = (await import("../netlify/functions/provision.mts")).default;

let id = 0;
async function rpc(fn: any, path: string, method: string, params: unknown = {}, token: string | null = TOKEN, extraHeaders = {}) {
  const req = new Request(`https://example.test${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream", ...extraHeaders },
    body: JSON.stringify({ jsonrpc: "2.0", id: ++id, method, params }),
  });
  const res: Response = await fn(req, { params: token ? { token } : {} });
  const text = await res.text();
  return { status: res.status, body: text ? (() => { try { return JSON.parse(text); } catch { return text; } })() : null };
}
const init = { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "test", version: "0" } };
const toolText = (r: any) => JSON.parse(r.body.result.content[0].text);

// --- Shopify ---
let r = await rpc(shopifyFn, "/shopify/x", "initialize", init);
assert.equal(r.status, 200, JSON.stringify(r.body));
assert.equal(r.body.result.serverInfo.name, "wisewell-shopify");
assert.match(r.body.result.instructions, /read-only/i);

r = await rpc(shopifyFn, "/shopify/x", "tools/list");
assert.deepEqual(r.body.result.tools.map((t: any) => t.name).sort(), ["shopify_graphql", "shopify_list_stores", "shopify_rest_get", "shopify_shop_info"]);

r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_list_stores", arguments: {} });
const ls = toolText(r);
assert.equal(ls.stores.usa.auth, "static token");
assert.equal(ls.stores.uae.auth, "none");

calls.length = 0;
r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_shop_info", arguments: { store: "usa" } });
assert.equal(toolText(r).data.shop.currencyCode, "USD");
assert.equal(calls[0].headers["x-shopify-access-token"], "shpat_test_usa");
assert.match(calls[0].url, /^https:\/\/sebastien-566\.myshopify\.com\/admin\/api\/2026-07\/graphql\.json$/);

calls.length = 0;
r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_graphql", arguments: { store: "usa", query: "mutation { productDelete(input:{id:\"gid://shopify/Product/1\"}) { deletedProductId } }" } });
assert.equal(r.body.result.isError, true);
assert.match(r.body.result.content[0].text, /read-only/);
assert.equal(calls.length, 0, "mutation must never reach Shopify");

r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_graphql", arguments: { store: "usa", query: "query A { shop { name } } mutation B { x }" } });
assert.equal(r.body.result.isError, true, "mixed documents are blocked too");

r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_graphql", arguments: { store: "uae", query: "{ shop { name } }" } });
assert.equal(r.body.result.isError, true);
assert.match(r.body.result.content[0].text, /No credentials for store 'uae'/);

r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_rest_get", arguments: { store: "usa", path: "/orders.json", params: { limit: 1 } } });
assert.equal(toolText(r)._next_page_info, "abc123");

r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_rest_get", arguments: { store: "usa", path: "https://evil.com/x" } });
assert.equal(r.body.result.isError, true);

// --- Auth ---
r = await rpc(shopifyFn, "/shopify/x", "tools/list", {}, "wrong-token");
assert.equal(r.status, 404);
r = await rpc(shopifyFn, "/shopify", "tools/list", {}, null);
assert.equal(r.status, 401);
r = await rpc(shopifyFn, "/shopify", "tools/list", {}, null, { Authorization: `Bearer ${TOKEN}` });
assert.equal(r.status, 200);
const get = await shopifyFn(new Request("https://example.test/shopify/x", { method: "GET" }), { params: { token: TOKEN } });
assert.equal(get.status, 405);

// --- Recharge ---
r = await rpc(rechargeFn, "/recharge/x", "initialize", init);
assert.equal(r.body.result.serverInfo.name, "wisewell-recharge");
r = await rpc(rechargeFn, "/recharge/x", "tools/list");
assert.deepEqual(r.body.result.tools.map((t: any) => t.name).sort(), ["recharge_customer_lookup", "recharge_get", "recharge_list_stores", "recharge_store_info"]);
r = await rpc(rechargeFn, "/recharge/x", "tools/call", { name: "recharge_list_stores", arguments: {} });
assert.deepEqual(toolText(r).stores, ["uae", "ksa"]);

calls.length = 0;
r = await rpc(rechargeFn, "/recharge/x", "tools/call", { name: "recharge_store_info", arguments: { store: "uae" } });
assert.equal(toolText(r).store.currency, "AED");
assert.equal(calls[0].headers["x-recharge-access-token"], "rk_test_uae");
assert.equal(calls[0].headers["x-recharge-version"], "2021-11");

r = await rpc(rechargeFn, "/recharge/x", "tools/call", { name: "recharge_get", arguments: { store: "uae", path: "/subscriptions", params: { status: "active" }, max_pages: 5 } });
const paged = toolText(r);
assert.deepEqual(paged.subscriptions.map((s: any) => s.id), [1, 2, 3]);
assert.equal(paged.pages_fetched, 2);

r = await rpc(rechargeFn, "/recharge/x", "tools/call", { name: "recharge_get", arguments: { store: "usa", path: "/store" } });
assert.equal(r.body.result.isError, true);
assert.match(r.body.result.content[0].text, /unconfigured Recharge store 'usa'/);

r = await rpc(rechargeFn, "/recharge/x", "tools/call", { name: "recharge_customer_lookup", arguments: { email: "a@b.com" } });
const lk = toolText(r);
assert.equal(lk.results.uae[0].customer.id, 77);
assert.equal(lk.results.uae[0].subscriptions[0].id, 900);
assert.deepEqual(lk.results.ksa, []);

// --- Provision rejects anything that is not a GitHub OIDC token ---
const p1 = await provisionFn(new Request("https://example.test/provision", { method: "POST", body: "{}" }));
assert.equal(p1.status, 401);
const p2 = await provisionFn(new Request("https://example.test/provision", { method: "POST", headers: { Authorization: "Bearer abc.def.ghi" }, body: "{}" }));
assert.equal(p2.status, 401);

// --- Credential order: shared app first, static token as fallback ---
process.env.SHOPIFY_CLIENT_ID = "fkapp_id";
process.env.SHOPIFY_CLIENT_SECRET = "fkapp_secret";
process.env.SHOPIFY_ACCESS_TOKEN_UAE = "shpat_test_uae";
calls.length = 0;
r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_shop_info", arguments: { store: "usa" } });
assert.equal(toolText(r).data.shop.currencyCode, "USD");
assert.match(calls[0].url, /oauth\/access_token$/);
assert.equal(calls[1].headers["x-shopify-access-token"], "app_token_usa", "app credentials beat the static token");
calls.length = 0;
r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_shop_info", arguments: { store: "uae" } });
assert.equal(toolText(r).data.shop.currencyCode, "AED");
assert.equal(calls.at(-1)!.headers["x-shopify-access-token"], "shpat_test_uae", "falls back when the app is not installed");
calls.length = 0;
await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_shop_info", arguments: { store: "uae" } });
assert.equal(calls.length, 1, "a failed exchange is not retried on every call");
r = await rpc(shopifyFn, "/shopify/x", "tools/call", { name: "shopify_list_stores", arguments: {} });
assert.equal(toolText(r).stores.usa.auth, "shared app");
assert.equal(toolText(r).stores.uae.auth, "static token");

console.log("All local tests passed");
