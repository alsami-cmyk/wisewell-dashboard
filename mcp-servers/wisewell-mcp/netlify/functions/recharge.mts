// Remote MCP server: Wisewell Recharge (multi-store, read-only).
// URL for claude.ai custom connectors: https://<site>/recharge/<MCP_ACCESS_TOKEN>
import type { Config, Context } from "@netlify/functions";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { serveMcp } from "../../lib/mcp.ts";
import * as recharge from "../../lib/recharge.ts";
import { ok, fail, logCall } from "../../lib/util.ts";

const STORE = z.string().describe("Which Wisewell Recharge store: 'uae', 'usa' or 'ksa' (see recharge_list_stores for the ones configured).");

const INSTRUCTIONS = `Read-only access to Wisewell's Recharge subscription accounts, several stores at once.
Every tool takes a \`store\` key (recharge_list_stores lists the configured ones: uae, usa, ksa).
recharge_get calls any Recharge API GET endpoint (default API version 2021-11). Common paths:
/subscriptions, /customers, /charges, /orders, /addresses, /products, /plans, /discounts, /store.
Filters go in params, e.g. {status: "active", limit: 250}, {customer_id: 123}, {status: "error"} on /charges,
{updated_at_min: "2026-12-01T00:00:00"}. Lists return at most 250 per page; set max_pages to follow next_cursor.
For a single customer by email, use recharge_customer_lookup (searches every store when store is omitted).
Nothing can be changed through this connector.`;

function build() {
  const server = new McpServer({ name: "wisewell-recharge", version: "1.0.0" }, { instructions: INSTRUCTIONS });

  server.registerTool(
    "recharge_list_stores",
    {
      title: "List Recharge stores",
      description: "List the Recharge store keys that have an API key configured.",
      inputSchema: {},
      annotations: { readOnlyHint: true },
    },
    async () => {
      logCall("recharge", "recharge_list_stores", {});
      try {
        return ok({ stores: await recharge.stores(), default_api_version: recharge.DEFAULT_VERSION });
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  server.registerTool(
    "recharge_store_info",
    {
      title: "Recharge store info",
      description: "Get the Recharge store record for one store (name, currency, timezone, linked Shopify domain). Confirms which store you're hitting.",
      inputSchema: { store: STORE },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      logCall("recharge", "recharge_store_info", args);
      try {
        return ok(await recharge.storeInfo(args.store));
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  server.registerTool(
    "recharge_get",
    {
      title: "Recharge API GET",
      description:
        "GET any Recharge API endpoint on one store, e.g. path='/subscriptions' with params {status:'active', limit:250}, path='/charges' with {status:'error'}, path='/customers/123'. Read-only. Set max_pages (up to 40) to follow cursor pagination and concatenate list results; the response then includes count and next_cursor.",
      inputSchema: {
        store: STORE,
        path: z.string().describe("Resource path, e.g. '/subscriptions' or '/charges/123'."),
        params: z.record(z.string(), z.any()).optional().describe("Optional query params (filters, limit, sort_by, cursor)."),
        max_pages: z.number().int().min(1).max(40).optional().describe("Pages to fetch for list endpoints (default 1)."),
        api_version: z.string().optional().describe("X-Recharge-Version header; default 2021-11."),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      logCall("recharge", "recharge_get", args);
      try {
        return ok(
          await recharge.getPaged(args.store, args.path, args.params ?? {}, args.max_pages ?? 1, args.api_version || recharge.DEFAULT_VERSION),
        );
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  server.registerTool(
    "recharge_customer_lookup",
    {
      title: "Find a customer by email",
      description:
        "Find a Recharge customer by email and return their customer record(s), subscriptions and most recent charges. Searches every configured store unless store is given.",
      inputSchema: {
        email: z.string().describe("Customer email address."),
        store: STORE.optional(),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      logCall("recharge", "recharge_customer_lookup", args);
      try {
        const targets = args.store ? [args.store.toLowerCase()] : await recharge.stores();
        const results: Record<string, unknown> = {};
        await Promise.all(
          targets.map(async (s) => {
            try {
              const customers = (await recharge.get(s, "/customers", { email: args.email.trim() }))?.customers ?? [];
              results[s] = await Promise.all(
                customers.map(async (c: any) => {
                  const subs = await recharge.get(s, "/subscriptions", { customer_id: c.id, limit: 250 });
                  let charges: unknown;
                  try {
                    charges = (await recharge.get(s, "/charges", { customer_id: c.id, limit: 20, sort_by: "scheduled_at-desc" }))?.charges;
                  } catch (e: any) {
                    charges = { error: e.message };
                  }
                  return { customer: c, subscriptions: subs?.subscriptions ?? [], recent_charges: charges };
                }),
              );
            } catch (e: any) {
              results[s] = { error: e.message };
            }
          }),
        );
        return ok({ email: args.email, results });
      } catch (e: any) {
        return fail(e.message);
      }
    },
  );

  return server;
}

export default async (req: Request, context: Context) => serveMcp(req, context.params?.token, build);

export const config: Config = {
  path: ["/recharge", "/recharge/:token"],
  rateLimit: { windowSize: 60, windowLimit: 300, aggregateBy: ["ip", "domain"] },
};
