# Wisewell MCP (Shopify + Recharge) for Claude

Two read-only **remote** MCP servers, so every Claude surface (claude.ai chat,
Projects, mobile, Claude Desktop, Claude Code, cloud sessions) can query all
Wisewell Shopify stores and Recharge accounts. One connector per service,
with no store switching: every tool takes a `store` argument.

Hosted on Netlify Functions: project **wisewell-mcp** (team alsami-cmyk),
`https://wisewell-mcp.netlify.app`.

| Connector | URL |
|---|---|
| Wisewell Shopify  | `https://wisewell-mcp.netlify.app/shopify/<MCP_ACCESS_TOKEN>` |
| Wisewell Recharge | `https://wisewell-mcp.netlify.app/recharge/<MCP_ACCESS_TOKEN>` |

`MCP_ACCESS_TOKEN` is a secret Netlify env var. It is **not** in this
(public) repo. Anyone holding a full URL can read store data, so treat it
like a password.

## Add to Claude (once)
claude.ai → Settings → Connectors → **Add custom connector** → paste the URL.
Do this for each of the two. On a Team/Enterprise plan an Owner can add them
for the whole org under Admin settings → Connectors. Claude Code picks up
claude.ai connectors automatically. New sessions see them; open ones don't.

Claude Code can also use the bearer form:
`claude mcp add --transport http wisewell-shopify https://wisewell-mcp.netlify.app/shopify --header "Authorization: Bearer <MCP_ACCESS_TOKEN>"`

## Tools
**Shopify** (`store`: `usa` | `uae`)
- `shopify_list_stores`: store keys, domains, which credential each uses
- `shopify_shop_info(store)`: name, currency, timezone, plan, and the token's access scopes
- `shopify_graphql(store, query, variables?)`: Admin GraphQL. Mutations are rejected.
- `shopify_rest_get(store, path, params?)`: REST GET escape hatch, returns `_next_page_info`

**Recharge** (`store`: `uae` | `usa` | `ksa`, whichever have keys)
- `recharge_list_stores`, `recharge_store_info(store)`
- `recharge_get(store, path, params?, max_pages?)`: any GET, follows `next_cursor`
- `recharge_customer_lookup(email, store?)`: customer + subscriptions + recent charges, across stores

## Where the API keys come from
The **MCP secrets sync** workflow (`.github/workflows/mcp-secrets-sync.yml`)
posts this repo's `SHOPIFY_*` / `RECHARGE_*` Actions secrets to
`/provision`. That endpoint only accepts a GitHub OIDC token issued to that
workflow in this repository (pinned by repository id), so no shared secret
exists. Keys are kept in Netlify Blobs and never returned by any endpoint.

| GitHub secret | Used as |
|---|---|
| `SHOPIFY_CLIENT_ID` + `SHOPIFY_CLIENT_SECRET` | shared Dev Dashboard app (FKApp) on every store it is installed on |
| `SHOPIFY_CLIENT_ID_<X>` + `SHOPIFY_CLIENT_SECRET_<X>` | a store's own app (wins over the shared one) |
| `SHOPIFY_TOKEN_USA` / `_UAE` / `_KSA` | fixed Admin token, used when no app works on that store |
| `SHOPIFY_STORE_<X>` | that store's `*.myshopify.com` domain (USA and UAE have defaults) |
| `RECHARGE_API_KEY` | Recharge **UAE** |
| `RECHARGE_API_KEY_USA` / `_KSA` | Recharge USA / KSA |

Shopify tries the store's own app, then the shared app, then the fixed
token, and moves on when an app's token exchange fails (e.g. the app is not
installed on that store). Apps go first because the older fixed tokens
carry fewer scopes. `shopify_list_stores` shows which one each store uses.

A Netlify env var with the same server-side name (`SHOPIFY_ACCESS_TOKEN_USA`,
`RECHARGE_API_KEY_UAE`, …) overrides the synced value.

**Rotated a key?** Re-run the workflow (Actions → MCP secrets sync → re-run).
It runs daily once this file is on `main`.

`https://wisewell-mcp.netlify.app/health` shows per-store ok/error (no data).

## Changing the code
- `npm install && npm test`: local end-to-end test with mocked APIs
- Deploy: ask Claude to deploy this folder to the Netlify project
  `wisewell-mcp` (Netlify connector → deploy-site), or `netlify deploy --prod`.
- Rotate the access token: change `MCP_ACCESS_TOKEN` in Netlify, redeploy,
  and update both connector URLs.

## Limits
- Read-only by design; nothing can be changed in Shopify or Recharge.
- What a store can answer depends on its token's scopes (`shopify_shop_info`
  lists them). Orders older than 60 days need `read_all_orders`.
- One call must finish in 60 s and return under 6 MB (results over 400k
  characters are cut with a note). Page through big pulls.
- Shopify and Recharge API rate limits apply; the server allows 300 calls/min.
- Data passes through Netlify Functions in US East (Ohio).
