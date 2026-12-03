"""
Recharge → "Wisewell - User Base Data" sheet sync.

Replaces the Zapier Zaps that wrote the "Recharge - UAE / USA / KSA" tabs
("Recharge - <market>" for new subs, "Recharge Cancellations - <market>"),
which stopped on 2026-12-01 when the Zapier Team plan was cancelled. The
dashboard reads those tabs, so this keeps it fed without touching any
dashboard code.

Each run asks Recharge for every subscription updated in the lookback window
(default 72h) and upserts it into the market's tab by subscription_id:
  - a subscription not yet in the tab is appended as a new row (a sale);
  - an existing row gets its status / cancellation fields refreshed, which
    covers cancellations and reactivations. Price, product and created_at on
    existing rows are left alone, exactly as the Zaps did.
Runs are idempotent, so overlapping windows and re-runs never duplicate rows.

Rows match the Zap rows: dates are dd/mm/yyyy on US Eastern time (what the
Zaps produced, so day boundaries match the history) and are written as real
dates, like the older rows, so the tab's calculated columns (Week Ending, ...)
work on them; status is upper-case and numbers stay numbers. Text is written
with a leading apostrophe so Sheets never reads it as a formula or a date.
Only the raw columns are written; the calculated columns fill themselves.

Not covered: deletions (Recharge's API no longer returns a deleted sub, so it
cannot be seen by polling) and the Shopify tabs.

Markets without an API key in the environment are skipped with a warning.
  RECHARGE_API_KEY      UAE store (the same key the failed-payments job uses)
  RECHARGE_API_KEY_USA  USA store
  RECHARGE_API_KEY_KSA  KSA store
  GOOGLE_TOKEN_JSON     OAuth token with spreadsheets scope

Usage:
  python scripts/recharge_sheet_sync.py                # last 72h, all markets with a key
  python scripts/recharge_sheet_sync.py --since 2026-11-28 --market UAE --dry-run
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

SHEET_ID = "1NjPJKswE2rXFnXsCah5Kv4tiSEi88jlGLnZwfHsp5o4"
MARKETS = {
    "UAE": {"tab": "Recharge - UAE", "key_env": "RECHARGE_API_KEY"},
    "USA": {"tab": "Recharge - USA", "key_env": "RECHARGE_API_KEY_USA"},
    "KSA": {"tab": "Recharge - KSA", "key_env": "RECHARGE_API_KEY_KSA"},
}
# The Zaps formatted every date on US Eastern time; keep it so a sub created at
# 02:00 UTC lands on the same day it always has.
ZAP_TZ = ZoneInfo("America/New_York")

# Raw columns, matched to the tab by header name. Anything else in the tab
# (the calculated block to the right) is never written.
FIELDS = [
    "subscription_id", "customer_id", "customer_email", "status", "product_title",
    "variant_title", "recurring_price", "quantity", "sku", "order_interval_frequency",
    "charge_interval_frequency", "cancelled_at", "cancellation_reason",
    "cancellation_reason_comments", "created_at", "updated_at",
]
# What the cancellation Zaps refreshed on rows that already exist.
UPDATE_FIELDS = ["status", "cancelled_at", "cancellation_reason",
                 "cancellation_reason_comments", "updated_at"]
DATE_FIELDS = {"created_at", "cancelled_at"}
SHEETS_EPOCH = datetime(1899, 12, 30)


# ── Google Sheets ──────────────────────────────────────────────────────────────
def get_sheets_creds():
    td = json.loads(os.environ["GOOGLE_TOKEN_JSON"])
    creds = Credentials(
        token=td.get("token"),
        refresh_token=td["refresh_token"],
        token_uri=td["token_uri"],
        client_id=td["client_id"],
        client_secret=td["client_secret"],
        scopes=td.get("scopes", ["https://www.googleapis.com/auth/spreadsheets"]),
    )
    creds.refresh(Request())
    return creds


def sheets_call(creds, method, path, **kw):
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}{path}"
    # Every write targets fixed cells (values:batchUpdate), so a retry rewrites
    # the same values rather than adding rows.
    for attempt in range(4):
        try:
            r = requests.request(method, url, headers={"Authorization": f"Bearer {creds.token}"},
                                 timeout=60, **kw)
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503) and attempt < 3:
            time.sleep(5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()


def a1(tab, rng):
    return "'" + tab.replace("'", "''") + "'!" + rng


def col_letter(i):
    s = ""
    i += 1
    while i:
        i, rem = divmod(i - 1, 26)
        s = chr(65 + rem) + s
    return s


# ── Recharge ───────────────────────────────────────────────────────────────────
def rc_get(key, path, params=None):
    headers = {"X-Recharge-Access-Token": key, "X-Recharge-Version": "2021-11"}
    for attempt in range(5):
        try:
            r = requests.get(f"https://api.rechargeapps.com{path}", headers=headers,
                             params=params, timeout=60)
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def fetch_updated_subs(key, since_utc):
    """Every subscription (any status) updated at or after since_utc."""
    subs, params = [], {"limit": 250,
                        "updated_at_min": since_utc.strftime("%Y-%m-%dT%H:%M:%S")}
    while True:
        page = rc_get(key, "/subscriptions", params)
        subs.extend(page.get("subscriptions", []))
        cursor = page.get("next_cursor")
        if not cursor:
            return subs
        params = {"limit": 250, "cursor": cursor}  # filters ride inside the cursor


def fetch_emails(key, customer_ids):
    emails, ids = {}, sorted({str(c) for c in customer_ids if c})
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        page = rc_get(key, "/customers", {"ids": ",".join(chunk), "limit": 250})
        for c in page.get("customers", []):
            emails[str(c["id"])] = c.get("email") or ""
    for cid in ids:  # anything the batch call missed
        if cid not in emails:
            c = rc_get(key, f"/customers/{cid}").get("customer", {})
            emails[cid] = c.get("email") or ""
    return emails


# ── Row formatting (Zapier's format) ───────────────────────────────────────────
def _parse_ts(ts):
    if not ts:
        return None
    dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def zap_date(ts):
    dt = _parse_ts(ts)
    return dt.astimezone(ZAP_TZ).strftime("%d/%m/%Y") if dt else ""


def zap_datetime(ts):
    dt = _parse_ts(ts)
    return dt.astimezone(ZAP_TZ).strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _num(x):
    if x in (None, ""):
        return ""
    f = float(x)
    return int(f) if f.is_integer() else f


def to_fields(sub, email):
    return {
        "subscription_id": int(sub["id"]),
        "customer_id": int(sub["customer_id"]) if sub.get("customer_id") else "",
        "customer_email": email,
        "status": str(sub.get("status") or "").upper(),
        "product_title": sub.get("product_title") or "",
        "variant_title": sub.get("variant_title") or "",
        "recurring_price": _num(sub.get("price")),
        "quantity": _num(sub.get("quantity")),
        "sku": sub.get("sku") or "",
        "order_interval_frequency": _num(sub.get("order_interval_frequency")),
        "charge_interval_frequency": _num(sub.get("charge_interval_frequency")),
        "cancelled_at": zap_date(sub.get("cancelled_at")),
        "cancellation_reason": sub.get("cancellation_reason") or "",
        "cancellation_reason_comments": sub.get("cancellation_reason_comments") or "",
        "created_at": zap_date(sub.get("created_at")),
        "updated_at": zap_datetime(sub.get("updated_at")),
    }


def cell(field, v):
    """Value as sent with USER_ENTERED: dates parse as dates (the sheet is
    en_GB, so dd/mm/yyyy), all other text is forced literal with an apostrophe."""
    if isinstance(v, str) and v and field not in DATE_FIELDS:
        return "'" + v
    return v


def _norm(field, v):
    """Comparable form of a sheet / API value, so equal data never rewrites."""
    if field in DATE_FIELDS and isinstance(v, (int, float)) and not isinstance(v, bool):
        return "" if v == 0 else (SHEETS_EPOCH + timedelta(days=float(v))).date().isoformat()
    s = "" if v is None else str(v).strip()
    if field == "status":
        return s.upper()
    if field in DATE_FIELDS:
        if s in ("", "0"):
            return ""
        for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(s, fmt).date().isoformat()
            except ValueError:
                pass
        return s
    return s


# ── Sync one market ────────────────────────────────────────────────────────────
def sync_market(creds, market, key, since_utc, dry_run):
    tab = MARKETS[market]["tab"]
    values = sheets_call(creds, "GET", f"/values/{urllib.parse.quote(a1(tab, 'A1:P'))}",
                         params={"valueRenderOption": "UNFORMATTED_VALUE"}).get("values", [])
    header = [str(h).strip().lower() for h in values[0]]
    cols = {f: header.index(f) for f in FIELDS if f in header}
    for must in ("subscription_id", "status", "created_at"):
        if must not in cols:
            raise RuntimeError(f"{tab}: header '{must}' not found; refusing to write")

    id_col = cols["subscription_id"]
    rows_by_id = {}
    for i, row in enumerate(values[1:], start=2):
        sid = str(row[id_col]).strip() if len(row) > id_col else ""
        if sid:
            rows_by_id.setdefault(sid, []).append((i, row))
    last_row = len(values)

    subs = fetch_updated_subs(key, since_utc)
    new_subs = [s for s in subs if str(s["id"]) not in rows_by_id]
    emails = fetch_emails(key, [s.get("customer_id") for s in new_subs]) if new_subs else {}

    updates, appended, changed = [], [], []
    for s in subs:
        sid = str(s["id"])
        if sid not in rows_by_id:
            continue
        f = to_fields(s, "")
        for rownum, row in rows_by_id[sid]:
            diffs = []
            for field in UPDATE_FIELDS:
                if field not in cols:
                    continue
                cur = row[cols[field]] if len(row) > cols[field] else ""
                if _norm(field, cur) != _norm(field, f[field]):
                    diffs.append(field)
                    updates.append({"range": a1(tab, f"{col_letter(cols[field])}{rownum}"),
                                    "values": [[cell(field, f[field])]]})
            if diffs and any(d != "updated_at" for d in diffs):
                changed.append((sid, row[cols["status"]] if len(row) > cols["status"] else "",
                                f["status"], f["cancelled_at"]))

    width = max(cols.values()) + 1
    for s in sorted(new_subs, key=lambda x: x.get("created_at") or ""):
        f = to_fields(s, emails.get(str(s.get("customer_id")), ""))
        row = [None] * width  # None = leave the cell alone
        for field, ci in cols.items():
            row[ci] = f[field]
        appended.append(row)
    shown = [dict(zip(cols, (r[ci] for ci in cols.values()))) for r in appended]

    print(f"[{market}] {len(subs)} subs updated since {since_utc:%Y-%m-%d %H:%M} UTC → "
          f"{len(appended)} new rows, {len(changed)} status changes "
          f"({len(updates)} cells){' [dry run]' if dry_run else ''}")
    for r in shown:
        print(f"   + {r['created_at']}  {r['status']:9s} {r['product_title']}")
    for sid, old, new, cx in changed:
        print(f"   ~ {sid}: {old or '-'} → {new}  cancelled_at={cx or '-'}")
    if dry_run:
        return len(appended), len(changed)

    if appended:
        meta = sheets_call(creds, "GET", "", params={
            "fields": "sheets.properties(sheetId,title,gridProperties.rowCount)"})
        props = next(s["properties"] for s in meta["sheets"] if s["properties"]["title"] == tab)
        need = last_row + len(appended) - props["gridProperties"]["rowCount"]
        if need > 0:
            sheets_call(creds, "POST", ":batchUpdate", json={"requests": [{"appendDimension": {
                "sheetId": props["sheetId"], "dimension": "ROWS", "length": need + 100}}]})
        start = last_row + 1
        field_at = {ci: field for field, ci in cols.items()}
        out = [[cell(field_at.get(ci), v) if v is not None else None for ci, v in enumerate(r)]
               for r in appended]
        updates.append({"range": a1(tab, f"A{start}:{col_letter(width - 1)}{start + len(appended) - 1}"),
                        "values": out})
    for i in range(0, len(updates), 500):
        sheets_call(creds, "POST", "/values:batchUpdate", json={
            "valueInputOption": "USER_ENTERED", "data": updates[i:i + 500]})
    return len(appended), len(changed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="UTC date/time to sync from (default: now - lookback)")
    ap.add_argument("--hours", type=float, default=float(os.environ.get("SYNC_LOOKBACK_HOURS", 72)))
    ap.add_argument("--market", choices=sorted(MARKETS), action="append")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    since = (datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc) if args.since
             else datetime.now(timezone.utc) - timedelta(hours=args.hours))
    creds = get_sheets_creds()
    ran = 0
    for market in args.market or list(MARKETS):
        key = os.environ.get(MARKETS[market]["key_env"], "").strip()
        if not key:
            print(f"[{market}] skipped: {MARKETS[market]['key_env']} is not set")
            continue
        sync_market(creds, market, key, since, args.dry_run)
        ran += 1
    if not ran:
        sys.exit("No market had an API key; nothing synced.")


if __name__ == "__main__":
    main()
