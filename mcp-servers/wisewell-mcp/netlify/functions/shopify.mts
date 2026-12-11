// Remote MCP server: Wisewell Shopify (multi-store, read-only).
// URL for claude.ai custom connectors: https://<site>/shopify/<MCP_ACCESS_TOKEN>
import type { Config, Context } from "@netlify/functions";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { serveMcp } from "../../lib/mcp.ts";
import * as shopify from "../../lib/shopify.ts";
import { ok, fail, logCall } from "../../lib/util.ts";

const STORE = z.string().describe("Which Wisewell Shopify store: 'usa' or 'uae' (see shopify_list_stores).");

const INSTRUCTIONS = `Read-only access to Wisewell's Shopify stores, several at once with no store switching.
Every tool takes a \`store\` key: 'usa' or 'uae' (shopify_list_stores lists them all).
Stores differ in base currency and timezone: call shopify_shop_info first when currency, dates or scopes matter.
shopify_shop_info also lists the access scopes each store's token has; a query that needs a missing scope comes back with ACCESS_DENIED.
Use shopify_graphql (Admin GraphQL API ${shopify.API_VERSION}) for almost everything: orders, products, customers, inventory, discounts, analytics.
Mutations are blocked. Paginate with first/after cursors and keep pages small (first: 50-100) to avoid huge results.`;

function build() {
  const server = new McpServer({ name: "wisewell-shopify", version: "1.0.0" }, { instructions: INSTRUCTIONS });

  server.registerTool(
    "shopify_list_stores",
    {
      title: "List Shopify stores",
      description: "List the configured Wisewell store keys, their myshopify domains and whether credentials are set. Call this first if unsure which store keys exist.",
      inputSchema: {},
      annotations: { readOnlyHint: true },
    },
    async () => {
      logCall("shopify", "shopify_list_stores", {});
      try {
        const all = await shopify.stores();
        const stores: Record<string, unknown> = {};
        for (const [k, d] of Object.entries(all)) stores[k] = { domain: d, auth: await shopify.authSource(k) };
        return ok({ stores, api_version: shopify.API_VERSION });
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  server.registerTool(
    "shopify_shop_info",
    {
      title: "Shop info",
      description: "Get shop info for one store: name, base currency, country, plan, timezone, domains, enabled presentment currencies, and the API access scopes this connector has on that store. Confirms which store you're hitting and its base currency.",
      inputSchema: { store: STORE },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      logCall("shopify", "shopify_shop_info", args);
      try {
        return ok(await shopify.shopInfo(args.store));
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  server.registerTool(
    "shopify_graphql",
    {
      title: "Shopify Admin GraphQL query",
      description:
        "Run a Shopify Admin GraphQL query against one store. This is the workhorse: orders, products, customers, inventory, subscriptions/selling plans, discounts, fulfillments, shopifyqlQuery analytics, etc. Read-only: mutations are rejected before reaching Shopify. Use cursor pagination (first/after) and request only the fields you need.",
      inputSchema: {
        store: STORE,
        query: z.string().describe("The GraphQL query string (queries only)."),
        variables: z.record(z.string(), z.any()).optional().describe("Optional GraphQL variables."),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      logCall("shopify", "shopify_graphql", args);
      try {
        return ok(await shopify.graphql(args.store, args.query, args.variables));
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  server.registerTool(
    "shopify_rest_get",
    {
      title: "Shopify Admin REST GET",
      description:
        "REST escape hatch: GET any Admin REST endpoint on one store, e.g. path='/orders.json' or '/products/count.json'. The API version is added automatically. When more pages exist the result has _next_page_info; pass it back as params.page_info (with only limit) to get the next page. Prefer shopify_graphql where possible.",
      inputSchema: {
        store: STORE,
        path: z.string().describe("Resource path, e.g. '/orders.json'."),
        params: z.record(z.string(), z.any()).optional().describe("Optional query params, e.g. {status: 'any', limit: 50}."),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      logCall("shopify", "shopify_rest_get", args);
      try {
        return ok(await shopify.restGet(args.store, args.path, args.params));
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  return server;
}

export default async (req: Request, context: Context) => serveMcp(req, context.params?.token, build);

export const config: Config = {
  path: ["/shopify", "/shopify/:token"],
  rateLimit: { windowSize: 60, windowLimit: 300, aggregateBy: ["ip", "domain"] },
};
