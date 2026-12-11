export const MAX_RESULT_CHARS = 400_000;

/** JSON-encode a tool result, trimming pathological sizes so the client is not flooded. */
export function toText(result: unknown): string {
  const text = JSON.stringify(result, null, 2);
  if (text.length <= MAX_RESULT_CHARS) return text;
  return (
    text.slice(0, MAX_RESULT_CHARS) +
    `\n\n[TRUNCATED: result was ${text.length.toLocaleString()} characters. ` +
    `Narrow the query (fewer fields, smaller page size, filters) and try again.]`
  );
}

export function ok(result: unknown) {
  return { content: [{ type: "text" as const, text: toText(result) }] };
}

export function fail(message: string) {
  return { content: [{ type: "text" as const, text: JSON.stringify({ error: message }, null, 2) }], isError: true };
}

export function upstreamError(service: string, status: number, body: string): Error {
  return new Error(`${service} API error ${status}: ${body.slice(0, 2000)}`);
}

export function logCall(server: string, tool: string, args: Record<string, unknown>) {
  // Log tool + store only — never query text, params or results (may contain PII).
  console.info(JSON.stringify({ mcp: server, tool, store: args?.store ?? null }));
}
