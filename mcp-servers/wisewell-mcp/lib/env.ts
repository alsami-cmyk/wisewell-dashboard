// Runtime env access that works inside Netlify Functions (Netlify.env) and in
// local tests (process.env).
export function env(name: string): string {
  const n = (globalThis as any).Netlify;
  const v = n?.env?.get ? n.env.get(name) : process.env[name];
  return (v ?? "").toString().trim();
}
