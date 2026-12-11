// Stateless MCP-over-HTTP plumbing shared by the Shopify and Recharge functions.
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { checkAccess } from "./auth.ts";

export async function serveMcp(req: Request, pathToken: string | undefined, build: () => McpServer): Promise<Response> {
  const denied = checkAccess(req, pathToken);
  if (denied) return denied;
  // Stateless JSON server: POST only. A GET would ask for a long-lived SSE stream,
  // which a serverless function cannot hold open; 405 is the spec's answer.
  if (req.method !== "POST") {
    return new Response(
      JSON.stringify({ jsonrpc: "2.0", error: { code: -32000, message: "Method not allowed." }, id: null }),
      { status: 405, headers: { Allow: "POST", "Content-Type": "application/json" } },
    );
  }
  const server = build();
  const transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: undefined,
    enableJsonResponse: true,
  });
  await server.connect(transport);
  return transport.handleRequest(req);
}
