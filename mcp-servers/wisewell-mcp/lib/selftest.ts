// Live check of every configured store. Used by /provision (so the GitHub
// workflow reports whether the synced keys work) and by the public /health page.
import * as shopify from "./shopify.ts";
import * as recharge from "./recharge.ts";

type Result = { ok: boolean; [k: string]: unknown };

function short(e: unknown): string {
  return String((e as any)?.message ?? e).slice(0, 300);
}

export async function selfTest(): Promise<{ shopify: Record<string, Result>; recharge: Record<string, Result> }> {
  const out = { shopify: {} as Record<string, Result>, recharge: {} as Record<string, Result> };
  const shopStores = await shopify.stores();
  await Promise.all(
    Object.keys(shopStores).map(async (k) => {
      const auth = await shopify.authSource(k);
      if (auth === "none") return void (out.shopify[k] = { ok: false, error: "no credentials" });
      try {
        const info = await shopify.shopInfo(k);
        const shop = info?.data?.shop;
        if (!shop) return void (out.shopify[k] = { ok: false, auth, error: JSON.stringify(info?.errors ?? info).slice(0, 300) });
        out.shopify[k] = {
          ok: true,
          auth: await shopify.authSource(k),
          name: shop.name,
          domain: shop.myshopifyDomain,
          currency: shop.currencyCode,
          scopes: (info?.data?.currentAppInstallation?.accessScopes ?? []).map((s: any) => s.handle),
        };
      } catch (e) {
        out.shopify[k] = { ok: false, auth: await shopify.authSource(k), error: short(e) };
      }
    }),
  );
  await Promise.all(
    (await recharge.stores()).map(async (k) => {
      try {
        const s = (await recharge.storeInfo(k))?.store ?? {};
        out.recharge[k] = { ok: true, name: s.name, domain: s.myshopify_domain ?? s.domain, currency: s.currency };
      } catch (e) {
        out.recharge[k] = { ok: false, error: short(e) };
      }
    }),
  );
  return out;
}
