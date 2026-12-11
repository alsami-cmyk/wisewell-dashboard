// Credential lookup. Two sources, in this order:
//   1. Netlify environment variables (set by hand in the Netlify UI) — always win.
//   2. The set synced from this repo's GitHub Actions secrets by the
//      "MCP secrets sync" workflow, kept in Netlify Blobs.
// Values never leave the server: tools and logs only ever report key *names*.
import { getStore } from "@netlify/blobs";
import { env } from "./env.ts";

const BLOB_STORE = "wisewell-mcp";
const BLOB_KEY = "credentials";
const CACHE_MS = 60_000;

export type SyncedCredentials = {
  values: Record<string, string>;
  synced_at: string;
  source?: Record<string, string>;
};

let cache: { at: number; data: SyncedCredentials | null } | null = null;

function store() {
  return getStore({ name: BLOB_STORE, consistency: "strong" });
}

export async function loadSynced(force = false): Promise<SyncedCredentials | null> {
  if (!force && cache && Date.now() - cache.at < CACHE_MS) return cache.data;
  let data: SyncedCredentials | null = null;
  try {
    data = (await store().get(BLOB_KEY, { type: "json" })) as SyncedCredentials | null;
  } catch (e) {
    // No Blobs context (local tests) — behave as "nothing synced".
    data = null;
  }
  cache = { at: Date.now(), data };
  return data;
}

export async function saveSynced(data: SyncedCredentials): Promise<void> {
  await store().setJSON(BLOB_KEY, data);
  cache = { at: Date.now(), data };
}

/** Resolve a credential by name: Netlify env var first, then the synced set. */
export async function secret(name: string): Promise<string> {
  const fromEnv = env(name);
  if (fromEnv) return fromEnv;
  const synced = await loadSynced();
  return (synced?.values?.[name] ?? "").trim();
}

/** All credential names visible from either source matching a prefix. */
export async function namesWithPrefix(prefix: string): Promise<string[]> {
  const synced = await loadSynced();
  const names = new Set<string>(Object.keys(synced?.values ?? {}).filter((k) => k.startsWith(prefix)));
  for (const k of Object.keys(process.env)) if (k.startsWith(prefix)) names.add(k);
  return [...names];
}
