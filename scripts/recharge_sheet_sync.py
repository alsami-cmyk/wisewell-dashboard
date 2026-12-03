"""
Recharge (+ interim Shopify USA) → "Wisewell - User Base Data" sheet sync.

Replaces the Zapier Zaps that wrote the "Recharge - UAE / USA / KSA" tabs
("Recharge - <market>" for new subs, "Recharge Cancellations - <market>"),
which stopped on 2026-12-01 when the Zapier Team plan was cancelled. The
dashboard reads those tabs.

Recharge mode (a market whose Recharge key is set). Each run asks Recharge for
every subscription updated in the lookback window (default 72h) and upserts it
by subscription_id:
  - a subscription not yet in the tab is appended as a new row (a sale);
  - an existing row gets its status / cancellation fields refreshed, which
    covers cancellations and reactivations. Price, product and created_at on
    existing rows are left alone, exactly as the Zaps did.
Runs are idempotent, so overlapping windows and re-runs never duplicate rows.

Shopify mode (USA only, while RECHARGE_API_KEY_USA is missing). New USA
subscription sales are read from Shopify checkout orders (lines on a selling
plan, excluding "Subscription Recurring Order" renewals and test orders) and
appended as interim rows whose subscription_id is
"shopify_<order id>_<line id>". Price and billing interval come from the
selling-plan name ("$899/yr subscription"). Shopify cannot see cancellations,
so USA churn stays blind in this mode; an order cancelled in Shopify turns its
interim row DELETED (no sale). Checked 20 Nov - 1 Dec 2026: every Shopify line
matched a Recharge row on email + SKU (51/51).
Once the Recharge USA key exists, Recharge mode replaces each interim row in
place with the real Recharge row, matched through Recharge's checkout order
id (falling back to email + SKU + day), so nothing is counted twice.

Row format matches the Zap rows: dates are dd/mm/yyyy on US Eastern time (what
the Zaps produced) and are written as real dates; status is upper-case; numbers
stay numbers; text gets a leading apostrophe so Sheets never reads it as a
formula or a date. Two extra columns, created_at_utc and cancelled_at_utc
(ISO UTC text), carry the exact time so the dashboard can count days on Dubai
time for UAE and US Eastern for USA; they are added to the tab if missing and
backfilled with --backfill-timestamps. Only raw columns are written; the
calculated block in the middle of the tab is never touched.

Not covered: deletions (Recharge's API does not return deleted subs) and the
Shopify ownership tabs.

Environment:
  RECHARGE_API_KEY      UAE store (the same key the failed-payments job uses)
  RECHARGE_API_KEY_USA  USA store      RECHARGE_API_KEY_KSA  KSA store
  SHOPIFY_TOKEN_USA     USA Shopify Admin token (interim USA sales)
  GOOGLE_TOKEN_JSON     OAuth token with spreadsheets scope

Usage:
  python scripts/recharge_sheet_sync.py                  # last 72h, every market it can reach
  python scripts/recharge_sheet_sync.py --since 2026-11-28 --market USA --dry-run
  python scripts/recharge_sheet_sync.py --backfill-timestamps --market UAE
"""

import argparse
import json
import os
import re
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
SHOPIFY_USA_STORE = os.environ.get("SHOPIFY_STORE_USA", "sebastien-566.myshopify.com")
# The Zaps formatted every date on US Eastern time; keep it so the date column
# means the same thing for every row. Exact times live in the *_utc columns.
ZAP_TZ = ZoneInfo("America/New_York")
PLACEHOLDER = "shopify_"

# Raw columns, matched to the tab by header name. Anything else in the tab
# (the calculated block) is never written.
FIELDS = [
    "subscription_id", "customer_id", "customer_email", "status", "product_title",
    "variant_title", "recurring_price", "quantity", "sku", "order_interval_frequency",
    "charge_interval_frequency", "cancelled_at", "cancellation_reason",
    "cancellation_reason_comments", "created_at", "updated_at",
    "created_at_utc", "cancelled_at_utc",
]
TS_FIELDS = ["created_at_utc", "cancelled_at_utc"]  # appended to the header if missing
# What gets refreshed on rows that already exist.
UPDATE_FIELDS = ["status", "cancelled_at", "cancellation_reason",
                 "cancellation_reason_comments", "updated_at",
                 "created_at_utc", "cancelled_at_utc"]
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
                                 timeout=120, **kw)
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


def tab_props(creds, tab):
    meta = sheets_call(creds, "GET", "", params={
        "fields": "sheets.properties(sheetId,title,gridProperties(rowCount,columnCount))"})
    return next(s["properties"] for s in meta["sheets"] if s["properties"]["title"] == tab)


def load_tab(creds, tab, dry_run):
    """Tab values (unformatted) plus {field: column index}. Adds the *_utc
    header cells after the last used header column if they are missing."""
    values = sheets_call(creds, "GET", f"/values/{urllib.parse.quote(a1(tab, 'A1:AH'))}",
                         params={"valueRenderOption": "UNFORMATTED_VALUE"}).get("values", [])
    header = [str(h).strip().lower() for h in values[0]]
    missing = [f for f in TS_FIELDS if f not in header]
    if missing:
        start = max(i for i, h in enumerate(header) if h) + 1
        print(f"[{tab}] adding header column(s) {missing} at {col_letter(start)}"
              f"{' [dry run]' if dry_run else ''}")
        if not dry_run:
            props = tab_props(creds, tab)
            need = start + len(missing) - props["gridProperties"]["columnCount"]
            if need > 0:
                sheets_call(creds, "POST", ":batchUpdate", json={"requests": [{"appendDimension": {
                    "sheetId": props["sheetId"], "dimension": "COLUMNS", "length": need}}]})
            sheets_call(creds, "PUT",
                        f"/values/{urllib.parse.quote(a1(tab, f'{col_letter(start)}1'))}",
                        params={"valueInputOption": "RAW"}, json={"values": [missing]})
        header = header + [""] * (start - len(header)) + missing
        values[0] = header
    cols = {f: header.index(f) for f in FIELDS if f in header}
    for must in ("subscription_id", "status", "created_at"):
        if must not in cols:
            raise RuntimeError(f"{tab}: header '{must}' not found; refusing to write")
    return values, cols


def get(row, cols, field):
    i = cols.get(field)
    return row[i] if i is not None and len(row) > i else ""


def last_data_row(values, cols):
    """Sheet row number of the last row with any raw field filled. The tab's
    calculated columns are array formulas that also fill blank rows, so the
    length of the values grid is NOT the end of the data."""
    raw = list(cols.values())
    for i in range(len(values) - 1, 0, -1):
        row = values[i]
        if any(c < len(row) and str(row[c]).strip() != "" for c in raw):
            return i + 1
    return 1


def index_rows(values, cols):
    rows_by_id = {}
    for rownum, row in enumerate(values[1:], start=2):
        sid = str(get(row, cols, "subscription_id")).strip()
        if sid:
            rows_by_id.setdefault(sid, []).append((rownum, row))
    return rows_by_id


def write(creds, tab, values, cols, updates, appended, width):
    """Apply cell updates and append rows below the last data row."""
    if appended:
        props = tab_props(creds, tab)
        last_row = last_data_row(values, cols)
        need = last_row + len(appended) - props["gridProperties"]["rowCount"]
        if need > 0:
            sheets_call(creds, "POST", ":batchUpdate", json={"requests": [{"appendDimension": {
                "sheetId": props["sheetId"], "dimension": "ROWS", "length": need + 100}}]})
        start = last_row + 1
        updates = updates + [{
            "range": a1(tab, f"A{start}:{col_letter(width - 1)}{start + len(appended) - 1}"),
            "values": appended}]
    for i in range(0, len(updates), 500):
        sheets_call(creds, "POST", "/values:batchUpdate", json={
            "valueInputOption": "USER_ENTERED", "data": updates[i:i + 500]})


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
        page = rc_get(key, "/customers", {"ids": ",".join(ids[i:i + 200]), "limit": 250})
        for c in page.get("customers", []):
            emails[str(c["id"])] = c.get("email") or ""
    for cid in ids:  # anything the batch call missed
        if cid not in emails:
            emails[cid] = (rc_get(key, f"/customers/{cid}").get("customer", {}).get("email") or "")
    return emails


def checkout_order_ids(key, sub):
    """Shopify order id(s) of the checkout that created this subscription."""
    page = rc_get(key, "/orders", {"customer_id": sub["customer_id"], "limit": 250})
    out = set()
    for o in page.get("orders", []):
        if str(o.get("type", "")).lower() != "checkout":
            continue
        if any(str(li.get("purchase_item_id")) == str(sub["id"]) for li in o.get("line_items", [])):
            ext = (o.get("external_order_id") or {}).get("ecommerce")
            if ext:
                out.add(str(ext))
    return out


# ── Shopify (interim USA sales) ────────────────────────────────────────────────
SHOP_Q = """query($q:String!,$a:String){orders(first:100,query:$q,after:$a,sortKey:UPDATED_AT){
 pageInfo{hasNextPage endCursor}
 nodes{legacyResourceId createdAt email tags cancelledAt test
  lineItems(first:50){nodes{id sku title variantTitle quantity sellingPlan{name}
   originalUnitPriceSet{shopMoney{amount}}}}}}}"""


def fetch_shopify_orders(token, since_utc):
    """Orders created or changed since since_utc (so later cancellations show)."""
    out, after = [], None
    q = f"updated_at:>={since_utc:%Y-%m-%dT%H:%M:%SZ}"
    while True:
        for attempt in range(5):
            try:
                r = requests.post(f"https://{SHOPIFY_USA_STORE}/admin/api/2024-10/graphql.json",
                                  headers={"X-Shopify-Access-Token": token},
                                  json={"query": SHOP_Q, "variables": {"q": q, "a": after}},
                                  timeout=60)
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.RequestException(r.status_code)
                body = r.json()
                break
            except (requests.RequestException, ValueError):
                if attempt == 4:
                    raise
                time.sleep(2 ** attempt)
        if body.get("errors"):
            raise RuntimeError(f"Shopify USA: {str(body['errors'])[:300]}")
        page = body["data"]["orders"]
        out.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return out
        after = page["pageInfo"]["endCursor"]


def shopify_sub_lines(order):
    """Machine subscription lines of a checkout (non-renewal, non-test) order."""
    if order.get("test") or "Subscription Recurring Order" in (order.get("tags") or []):
        return []
    return [li for li in order["lineItems"]["nodes"]
            if li.get("sellingPlan") and "filter" not in (li.get("title") or "").lower()]


def shopify_fields(order, li):
    plan = li["sellingPlan"]["name"] or ""
    m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)\s*/\s*(mo|month|yr|year)", plan, re.I)
    if m:
        price = float(m.group(1).replace(",", ""))
        freq = 12 if m.group(2).lower() in ("yr", "year") else 1
    else:
        price, freq = float(li["originalUnitPriceSet"]["shopMoney"]["amount"]), 1
    line_id = str(li["id"]).rsplit("/", 1)[-1]
    return {
        "subscription_id": f"{PLACEHOLDER}{order['legacyResourceId']}_{line_id}",
        "customer_id": "",
        "customer_email": order.get("email") or "",
        "status": "ACTIVE",
        "product_title": li.get("title") or "",
        "variant_title": li.get("variantTitle") or "",
        "recurring_price": _num(price),
        "quantity": _num(li.get("quantity") or 1),
        "sku": li.get("sku") or "",
        "order_interval_frequency": 1,
        "charge_interval_frequency": freq,
        "cancelled_at": "",
        "cancellation_reason": "",
        "cancellation_reason_comments": "",
        "created_at": zap_date(order["createdAt"]),
        "updated_at": zap_datetime(order["createdAt"]),
        "created_at_utc": utc_iso(order["createdAt"]),
        "cancelled_at_utc": "",
    }


# ── Row formatting ─────────────────────────────────────────────────────────────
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


def utc_iso(ts):
    dt = _parse_ts(ts)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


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
        "created_at_utc": utc_iso(sub.get("created_at")),
        "cancelled_at_utc": utc_iso(sub.get("cancelled_at")),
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


def row_for(fields, cols, width):
    row = [None] * width  # None = leave the cell alone
    for field, ci in cols.items():
        row[ci] = cell(field, fields[field])
    return row


# ── Recharge mode ──────────────────────────────────────────────────────────────
def _placeholders(values, cols):
    out = []
    for rownum, row in enumerate(values[1:], start=2):
        sid = str(get(row, cols, "subscription_id")).strip()
        if not sid.startswith(PLACEHOLDER) or _norm("status", get(row, cols, "status")) == "DELETED":
            continue
        out.append({"rownum": rownum, "order": sid[len(PLACEHOLDER):].split("_")[0],
                    "sku": str(get(row, cols, "sku")).strip(),
                    "email": str(get(row, cols, "customer_email")).strip().lower(),
                    "day": _norm("created_at", get(row, cols, "created_at")),
                    "utc": _parse_ts(get(row, cols, "created_at_utc") or None)})
    return out


def _match_placeholder(key, sub, f, placeholders, used):
    free = [p for p in placeholders if p["rownum"] not in used]
    if not free:
        return None
    orders = checkout_order_ids(key, sub)
    for want_sku in (True, False):
        for p in free:
            if p["order"] in orders and (not want_sku or p["sku"] == f["sku"]):
                return p
    day = _norm("created_at", f["created_at"])
    for p in free:  # fallback: same customer, SKU and day (±1)
        if (p["email"] and p["email"] == str(f["customer_email"]).lower() and p["sku"] == f["sku"]
                and day and p["day"] and abs((datetime.fromisoformat(day)
                                               - datetime.fromisoformat(p["day"])).days) <= 1):
            return p
    return None


def sync_recharge_market(creds, market, key, since_utc, dry_run):
    tab = MARKETS[market]["tab"]
    values, cols = load_tab(creds, tab, dry_run)
    rows_by_id = index_rows(values, cols)
    placeholders = _placeholders(values, cols)
    if placeholders:  # reach back far enough to replace every interim row
        oldest = min((p["utc"] for p in placeholders if p["utc"]), default=since_utc)
        since_utc = min(since_utc, oldest - timedelta(days=1))

    subs = fetch_updated_subs(key, since_utc)
    new_subs = [s for s in subs if str(s["id"]) not in rows_by_id]
    emails = fetch_emails(key, [s.get("customer_id") for s in new_subs]) if new_subs else {}

    updates, changed = [], []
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
                # Only stamp an exact creation time where the row's date agrees.
                if field == "created_at_utc" and (_norm("created_at", get(row, cols, "created_at"))
                                                   != _norm("created_at", f["created_at"])):
                    continue
                if _norm(field, get(row, cols, field)) != _norm(field, f[field]):
                    diffs.append(field)
                    updates.append({"range": a1(tab, f"{col_letter(cols[field])}{rownum}"),
                                    "values": [[cell(field, f[field])]]})
            if any(d in ("status", "cancelled_at", "cancellation_reason") for d in diffs):
                changed.append((sid, get(row, cols, "status"), f["status"], f["cancelled_at"]))

    width = max(cols.values()) + 1
    appended, replaced, used = [], [], set()
    for s in sorted(new_subs, key=lambda x: x.get("created_at") or ""):
        f = to_fields(s, emails.get(str(s.get("customer_id")), ""))
        p = _match_placeholder(key, s, f, placeholders, used) if placeholders else None
        if p:
            used.add(p["rownum"])
            replaced.append((p["rownum"], f))
            updates.append({"range": a1(tab, f"A{p['rownum']}:{col_letter(width - 1)}{p['rownum']}"),
                            "values": [row_for(f, cols, width)]})
        else:
            appended.append((f, row_for(f, cols, width)))

    left = [p for p in placeholders if p["rownum"] not in used]
    print(f"[{market}] {len(subs)} subs updated since {since_utc:%Y-%m-%d %H:%M} UTC → "
          f"{len(appended)} new rows, {len(replaced)} interim Shopify rows replaced, "
          f"{len(changed)} status changes ({len(updates)} writes)"
          f"{f', {len(left)} interim rows still unmatched' if left else ''}"
          f"{' [dry run]' if dry_run else ''}")
    for f, _ in appended:
        print(f"   + {f['created_at']}  {f['status']:9s} {f['product_title']}")
    for rownum, f in replaced:
        print(f"   = row {rownum} ← {f['subscription_id']} {f['product_title']}")
    for sid, old, new, cx in changed:
        print(f"   ~ {sid}: {old or '-'} → {new}  cancelled_at={cx or '-'}")
    if not dry_run:
        write(creds, tab, values, cols, updates, [r for _, r in appended], width)


# ── Shopify mode (USA interim) ─────────────────────────────────────────────────
def sync_shopify_usa(creds, token, since_utc, dry_run):
    tab = MARKETS["USA"]["tab"]
    values, cols = load_tab(creds, tab, dry_run)
    rows_by_id = index_rows(values, cols)
    # Real Recharge rows already in the tab (e.g. written by Zapier), keyed by
    # customer + SKU + day, so an order the tab already has is never re-added.
    have = {}
    for rownum, row in enumerate(values[1:], start=2):
        sid = str(get(row, cols, "subscription_id")).strip()
        if sid and not sid.startswith(PLACEHOLDER):
            k = (str(get(row, cols, "customer_email")).strip().lower(),
                 str(get(row, cols, "sku")).strip())
            have.setdefault(k, []).append(_norm("created_at", get(row, cols, "created_at")))

    width = max(cols.values()) + 1
    appended, updates, dropped, already = [], [], [], 0
    for o in sorted(fetch_shopify_orders(token, since_utc), key=lambda x: x["createdAt"]):
        for li in shopify_sub_lines(o):
            f = shopify_fields(o, li)
            sid = f["subscription_id"]
            if o.get("cancelledAt"):
                for rownum, row in rows_by_id.get(sid, []):
                    if _norm("status", get(row, cols, "status")) != "DELETED":
                        dropped.append(sid)
                        updates.append({"range": a1(tab, f"{col_letter(cols['status'])}{rownum}"),
                                        "values": [["'DELETED"]]})
                continue
            if sid in rows_by_id:
                continue
            days = have.get((f["customer_email"].strip().lower(), f["sku"]), [])
            day = _norm("created_at", f["created_at"])
            hit = next((d for d in days if d and abs((datetime.fromisoformat(d)
                                                      - datetime.fromisoformat(day)).days) <= 1), None)
            if hit:
                days.remove(hit)
                already += 1
                continue
            appended.append((f, row_for(f, cols, width)))

    print(f"[USA/Shopify] since {since_utc:%Y-%m-%d %H:%M} UTC → {len(appended)} new interim rows, "
          f"{len(dropped)} dropped (order cancelled), {already} already in the tab via Recharge"
          f"{' [dry run]' if dry_run else ''}")
    for f, _ in appended:
        print(f"   + {f['created_at']}  {f['product_title']}  {f['recurring_price']}"
              f"/{'yr' if f['charge_interval_frequency'] == 12 else 'mo'}")
    if not dry_run:
        write(creds, tab, values, cols, updates, [r for _, r in appended], width)


# ── Timestamp backfill ─────────────────────────────────────────────────────────
def backfill_timestamps(creds, market, key, dry_run):
    """Fill created_at_utc / cancelled_at_utc on existing rows from Recharge,
    only where the row's own date agrees with Recharge (so this re-times the
    same events and never changes which events exist)."""
    tab = MARKETS[market]["tab"]
    values, cols = load_tab(creds, tab, dry_run)
    api = {str(s["id"]): s for s in fetch_updated_subs(key, datetime(2015, 1, 1, tzinfo=timezone.utc))}
    n = last_data_row(values, cols) - 1
    out = {f: [None] * n for f in TS_FIELDS}
    stats = {f: 0 for f in TS_FIELDS}
    for i, row in enumerate(values[1:n + 1]):
        s = api.get(str(get(row, cols, "subscription_id")).strip())
        if not s:
            continue
        f = to_fields(s, "")
        if (f["created_at_utc"] and not get(row, cols, "created_at_utc")
                and _norm("created_at", get(row, cols, "created_at")) == _norm("created_at", f["created_at"])):
            out["created_at_utc"][i] = cell("created_at_utc", f["created_at_utc"])
            stats["created_at_utc"] += 1
        sheet_cx = _norm("cancelled_at", get(row, cols, "cancelled_at"))
        if (f["cancelled_at_utc"] and sheet_cx and not get(row, cols, "cancelled_at_utc")
                and sheet_cx == _norm("cancelled_at", f["cancelled_at"])):
            out["cancelled_at_utc"][i] = cell("cancelled_at_utc", f["cancelled_at_utc"])
            stats["cancelled_at_utc"] += 1
    print(f"[{market}] backfill: {n} rows, {len(api)} subs in Recharge → "
          f"created_at_utc {stats['created_at_utc']}, cancelled_at_utc {stats['cancelled_at_utc']}"
          f"{' [dry run]' if dry_run else ''}")
    if not dry_run:
        updates = [{"range": a1(tab, f"{col_letter(cols[fld])}2:{col_letter(cols[fld])}{n + 1}"),
                    "values": [[v] for v in out[fld]]} for fld in TS_FIELDS]
        write(creds, tab, values, cols, updates, [], 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="UTC date/time to sync from (default: now - lookback)")
    ap.add_argument("--hours", type=float, default=float(os.environ.get("SYNC_LOOKBACK_HOURS", 72)))
    ap.add_argument("--market", choices=sorted(MARKETS), action="append")
    ap.add_argument("--backfill-timestamps", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    since = (datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc) if args.since
             else datetime.now(timezone.utc) - timedelta(hours=args.hours))
    creds = get_sheets_creds()
    ran = 0
    for market in args.market or list(MARKETS):
        key = os.environ.get(MARKETS[market]["key_env"], "").strip()
        shop_token = os.environ.get("SHOPIFY_TOKEN_USA", "").strip() if market == "USA" else ""
        if args.backfill_timestamps:
            if key:
                backfill_timestamps(creds, market, key, args.dry_run)
                ran += 1
            else:
                print(f"[{market}] backfill skipped: {MARKETS[market]['key_env']} is not set")
            continue
        if key:
            sync_recharge_market(creds, market, key, since, args.dry_run)
        elif shop_token:
            sync_shopify_usa(creds, shop_token, since, args.dry_run)
        else:
            print(f"[{market}] skipped: {MARKETS[market]['key_env']} is not set")
            continue
        ran += 1
    if not ran:
        sys.exit("No market had credentials; nothing synced.")


if __name__ == "__main__":
    main()
