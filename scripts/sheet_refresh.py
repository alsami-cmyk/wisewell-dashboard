"""
Wisewell Failed Payments — Daily Sheet Refresh
Runs on GitHub Actions at 07:00 UAE (03:00 UTC) every day.
Fetches live data from Recharge and rebuilds Machine Debt, Filter Debt, and Dashboard tabs.
Tracks resolved customers daily and logs them to the ✅ Resolved tab.
"""

import json
import os
import re
import time
import requests
import urllib.parse
from collections import defaultdict, Counter
from datetime import date, timedelta
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request


# ── Config ─────────────────────────────────────────────────────────────────────
RC_KEY        = os.environ["RECHARGE_API_KEY"]
SHEET_ID      = "11GM7gxK6FG3gP7cJ7KEEitFnHVe8uxp03HNRgiqRHPc"
MACH_GID      = 1094358245
FILT_GID      = 990903311
DASH_GID      = 1448003323
SUCCESS_CACHE   = "scripts/success_counts.json"
PREV_CUSTOMERS  = "scripts/last_customer_emails.json"

RC_HEADERS = {
    "X-Recharge-Access-Token": RC_KEY,
    "X-Recharge-Version": "2021-11",
}


# ── Google Sheets auth ─────────────────────────────────────────────────────────
def get_sheets_creds():
    token_json = os.environ["GOOGLE_TOKEN_JSON"]
    td = json.loads(token_json)
    creds = Credentials(
        token=td.get("token"),
        refresh_token=td["refresh_token"],
        token_uri=td["token_uri"],
        client_id=td["client_id"],
        client_secret=td["client_secret"],
        scopes=td.get("scopes", ["https://www.googleapis.com/auth/spreadsheets"]),
    )
    # Always force-refresh to guarantee a fresh access token regardless of stored expiry.
    # Without passing `expiry` to the constructor, creds.valid is True even for stale tokens.
    creds.refresh(Request())
    print(f"  [auth] Token refreshed, expires: {creds.expiry}", flush=True)
    return creds


# ── Recharge helpers ───────────────────────────────────────────────────────────
def rc_get(url, retries=3):
    for attempt in range(retries):
        try:
            r = requests.get(url, headers=RC_HEADERS, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception:
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
            else:
                raise


def preflight_recharge():
    """Verify the Recharge credential before doing ~1,000 windowed requests.

    A revoked key otherwise fails every window silently and the run burns
    ~3 hours before overwriting the sheet with nothing.
    """
    r = requests.get("https://api.rechargeapps.com/store", headers=RC_HEADERS, timeout=30)
    if r.status_code in (401, 403):
        raise SystemExit(
            f"FATAL: Recharge rejected the API key (HTTP {r.status_code}).\n"
            "       The key has been revoked or rotated. Nothing was written to the sheet.\n"
            "       Fix: create a new API token in Recharge (Apps > API tokens) with read\n"
            "       access to Customers, Subscriptions, Orders and Charges, then update the\n"
            "       GitHub secret RECHARGE_API_KEY and re-run this workflow."
        )
    r.raise_for_status()
    shop = (r.json().get("store") or {}).get("name", "?")
    print(f"  [preflight] Recharge OK - store: {shop}", flush=True)


def fetch_all_error_charges():
    """Fetch all error-status charges from Recharge via daily-window scan."""
    charges, seen_ids = [], set()
    failed_windows = 0
    start   = date(2024, 4, 1)
    end     = date.today() + timedelta(days=1)
    current = start
    total   = (end - start).days
    done    = 0
    while current < end:
        nxt = current + timedelta(days=1)
        url = (
            f"https://api.rechargeapps.com/charges?status=error"
            f"&created_at_min={current.isoformat()}T00:00:00"
            f"&created_at_max={nxt.isoformat()}T00:00:00&limit=250"
        )
        try:
            for c in rc_get(url).get("charges", []):
                if c["id"] not in seen_ids:
                    seen_ids.add(c["id"])
                    charges.append(c)
        except Exception as e:
            failed_windows += 1
            if failed_windows <= 5:
                print(f"  [warn] window {current.isoformat()} failed: {e}", flush=True)
        current = nxt
        done += 1
        if done % 100 == 0:
            print(f"  {done}/{total} days scanned, {len(charges)} charges", flush=True)

    # A handful of flaky windows is normal; a wholesale failure is not. Refuse to
    # continue rather than rebuild the sheet from a partial or empty fetch.
    if failed_windows > max(5, total // 20):
        raise SystemExit(
            f"FATAL: {failed_windows} of {total} Recharge windows failed. "
            "Aborting before the sheet is overwritten with incomplete data."
        )
    print(f"  {done}/{total} days scanned, {failed_windows} windows failed", flush=True)
    return charges


def fetch_success_counts(charges, cache_path):
    """Return email → success charge count. Only fetches missing emails."""
    # Load cache
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            counts = json.load(f)
    else:
        counts = {}

    # Build email → customer_id
    email_to_cid = {}
    for c in charges:
        email = (c.get("customer") or {}).get("email", "")
        cid   = (c.get("customer") or {}).get("id", "")
        if email and cid and email not in email_to_cid:
            email_to_cid[email] = cid

    # Fetch only missing
    missing = [e for e in email_to_cid if e not in counts]
    print(f"  Fetching success counts for {len(missing)} new customers...", flush=True)
    for i, email in enumerate(missing):
        cid = email_to_cid[email]
        try:
            url  = f"https://api.rechargeapps.com/charges?customer_id={cid}&status=success&limit=250"
            data = rc_get(url)
            counts[email] = len(data.get("charges", []))
        except Exception:
            counts[email] = 0
        if (i + 1) % 20 == 0:
            print(f"    {i+1}/{len(missing)}", flush=True)
        time.sleep(0.05)

    # Save updated cache
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump(counts, f)

    return counts


# ── Analysis ───────────────────────────────────────────────────────────────────
def is_filter_product(title):
    return "filter" in title.lower()


def build_analysis(charges, success_counts):
    today     = date.today()
    today_str = today.isoformat()

    by_email = defaultdict(list)
    for c in charges:
        email = (c.get("customer") or {}).get("email", "")
        if email:
            by_email[email].append(c)

    results = []
    for email, clist in by_email.items():
        earliest  = min(c["created_at"][:10] for c in clist)
        days_since = (today - date.fromisoformat(earliest)).days

        # Per-subscription max price (handles multi-sub customers)
        per_sub_max   = {}
        per_sub_title = {}
        for c in clist:
            aid   = c.get("address_id")
            price = float(c.get("total_price", 0))
            if price > per_sub_max.get(aid, 0):
                per_sub_max[aid]   = price
                items = c.get("line_items", [])
                per_sub_title[aid] = items[0].get("title", "Unknown") if items else "Unknown"

        charge_price = sum(per_sub_max.values())
        main_aid     = max(per_sub_max, key=per_sub_max.get)
        product      = per_sub_title[main_aid]
        is_filt      = is_filter_product(product)

        # Billing frequency: filter = 6-month cycles, machines = monthly
        freq_days      = 180 if is_filt else 30
        billing_cycles = max(1, round(days_since / freq_days))
        est_debt       = charge_price * billing_cycles

        # Customer info
        cust    = (clist[0].get("customer") or {})
        billing = clist[0].get("billing_address") or {}
        fname   = (billing.get("first_name") or cust.get("first_name") or "").strip()
        lname   = (billing.get("last_name")  or cust.get("last_name")  or "").strip()
        name    = (fname + " " + lname).strip() or email.split("@")[0]
        phone   = (billing.get("phone") or cust.get("phone") or "").strip()
        city    = (billing.get("city") or "").strip()

        # Qty
        qty = len(per_sub_max) if len(per_sub_max) > 1 else 1
        if qty == 1:
            for c in clist:
                items = c.get("line_items", [])
                if items:
                    q = int(items[0].get("quantity", 1) or 1)
                    qty = max(qty, q)

        has_future_retry = any(
            c.get("retry_date") and c["retry_date"][:10] > today_str
            for c in clist
        )
        error_types  = list({c.get("error_type", "") for c in clist if c.get("error_type")})
        max_attempts = max((c.get("times_attempted", 0) or 0) for c in clist)
        succ         = success_counts.get(email, 0)
        latest       = max(c["created_at"][:10] for c in clist)

        if has_future_retry:
            stage = "AUTO FLOW"
        else:
            if days_since > 90:
                stage = "ESCALATE"
            elif days_since >= 31 and succ >= 4:
                stage = "INTERNAL — STANDARD"
            elif days_since >= 31:
                stage = "INTERNAL — PRIORITY"
            else:
                stage = "AUTO FLOW"

        results.append({
            "email":          email,
            "full_name":      name,
            "phone":          phone,
            "city":           city,
            "product":        product,
            "qty":            qty,
            "monthly_fee":    charge_price,
            "est_debt":       round(est_debt, 2),
            "billing_cycles": billing_cycles,
            "days_since":     days_since,
            "earliest":       earliest,
            "latest":         latest,
            "succ_cycles":    succ,
            "max_attempts":   max_attempts,
            "error_types":    error_types,
            "stage":          stage,
            "is_filter":      is_filt,
            "cohort":         earliest[:7],
        })

    return results


# ── Sheet helpers ──────────────────────────────────────────────────────────────
def _encode_range(range_name):
    """URL-encode the sheet-name portion of a Sheets range (e.g. '📈 Tab!A:A')."""
    if "!" in range_name:
        sheet_part, cell_part = range_name.split("!", 1)
        return urllib.parse.quote(sheet_part, safe="") + "!" + cell_part
    return urllib.parse.quote(range_name, safe="!:")


def sheets_get(creds, range_name):
    resp = requests.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values/{_encode_range(range_name)}",
        headers={"Authorization": f"Bearer {creds.token}"},
    )
    if not resp.ok:
        print(f"  [sheets_get] ERROR on '{range_name}': {resp.status_code} {resp.text[:300]}", flush=True)
        return []
    return resp.json().get("values", [])


def sheets_clear(creds, range_name):
    resp = requests.post(
        f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values/{_encode_range(range_name)}:clear",
        headers={"Authorization": f"Bearer {creds.token}"},
    )
    if not resp.ok:
        print(f"  [sheets_clear] ERROR on '{range_name}': {resp.status_code} {resp.text[:200]}", flush=True)


def sheets_put(creds, range_name, values):
    resp = requests.put(
        f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values/{_encode_range(range_name)}"
        f"?valueInputOption=USER_ENTERED",
        headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
        json={"values": values},
    )
    if not resp.ok:
        # Raise rather than print: a swallowed write here silently drops data while the
        # job still reports success. Fail the run loudly so the breakage is visible.
        raise RuntimeError(
            f"[sheets_put] write to '{range_name}' failed: {resp.status_code} {resp.text[:300]}"
        )


def sheets_append(creds, range_name, values):
    """Append rows after the last row with data — avoids needing to count existing rows."""
    resp = requests.post(
        f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values/{_encode_range(range_name)}:append"
        f"?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS",
        headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
        json={"values": values},
    )
    if not resp.ok:
        print(f"  [sheets_append] ERROR on '{range_name}': {resp.status_code} {resp.text[:300]}", flush=True)
        return None
    body = resp.json()
    updated = body.get("updates", {}).get("updatedRange", "?")
    print(f"  [sheets_append] OK → {updated}", flush=True)
    return updated


def get_crm_map(creds, tab_name, crm_width):
    """Analyst-maintained columns (O onward) keyed by EMAIL, not row position.

    The daily rebuild re-sorts rows by (stage, debt), so anything pinned to a row
    number drifts onto a different customer overnight. Reading these by email and
    writing them back alongside their own row is what keeps notes attached to the
    right person. Every value is padded to crm_width so short rows can never leave
    a previous occupant's cells in place.
    """
    rows = sheets_get(creds, f"{tab_name}!A2:AM2000")
    crm  = {}
    for row in rows:
        email = row[2].strip().lower() if len(row) > 2 else ""
        if not email:
            continue
        data = [str(v) for v in (row[14:] if len(row) > 14 else [])][:crm_width]
        if any(v.strip() for v in data):
            crm[email] = data + [""] * (crm_width - len(data))
    return crm


# ── Build rows ─────────────────────────────────────────────────────────────────
STAGE_ORDER = {"ESCALATE": 0, "INTERNAL — PRIORITY": 1, "INTERNAL — STANDARD": 2, "AUTO FLOW": 3}

# Columns the refresh itself writes end at N. Everything after that is analyst-owned
# and must be carried across by email, not left sitting at a row number.
MACHINE_CRM_WIDTH = 3   # O Subscription Start, P Mostapha Notes, Q Agent Status
FILTER_CRM_WIDTH  = 1   # O Agent Status
MACHINE_LAST_COL  = "Q"
FILTER_LAST_COL   = "O"


def make_sheet_rows(records, crm_map, crm_width=0):
    rows = []
    for r in sorted(records, key=lambda x: (STAGE_ORDER.get(x["stage"], 4), -x["est_debt"])):
        core = [
            r["stage"],
            r["full_name"],
            r["email"],
            r["phone"],
            r["city"],
            r["product"],
            str(r["qty"]),
            str(int(r["monthly_fee"])),
            str(int(r["est_debt"])),
            str(r["billing_cycles"]),   # J: Billing Cycles Missed
            str(r["days_since"]),       # K: Days Overdue
            str(r["succ_cycles"]),      # L: Successful Billing Cycles
            r["earliest"],              # M: First Failure
            r["latest"],                # N: Last Error
        ]
        # Always emit the full width: a ragged row leaves the old cells untouched,
        # which is exactly how notes end up on the wrong customer.
        crm = crm_map.get(r["email"].strip().lower(), [])
        crm = (crm + [""] * crm_width)[:crm_width]
        rows.append(core + crm)
    return rows


# ── Dashboard rebuild ──────────────────────────────────────────────────────────
def update_dashboard(creds, machine_r, filt_r):
    mach_debt    = sum(r["est_debt"] for r in machine_r)
    filt_debt    = sum(r["est_debt"] for r in filt_r)
    mach_escalate = sum(1 for r in machine_r if r["stage"] == "ESCALATE")
    avg_days     = round(sum(r["days_since"] for r in machine_r) / len(machine_r)) if machine_r else 0

    # KPI row
    sheets_put(creds, "Dashboard!A4:L4", [[
        str(len(machine_r)), "", f"AED {int(mach_debt):,}", "",
        str(len(filt_r)),    "", f"AED {int(filt_debt):,}", "",
        str(mach_escalate),  "", f"{avg_days} days", "",
    ]])

    # Machine stage breakdown
    mstage_count = Counter(r["stage"] for r in machine_r)
    mstage_debt  = {s: sum(r["est_debt"] for r in machine_r if r["stage"] == s) for s in mstage_count}
    stage_rows   = []
    labels = [
        ("AUTO FLOW",            "🔵  AUTO FLOW"),
        ("INTERNAL — STANDARD",  "🟢  INTERNAL — STANDARD"),
        ("INTERNAL — PRIORITY",  "🟠  INTERNAL — PRIORITY"),
        ("ESCALATE",             "🔴  ESCALATE"),
    ]
    for key, label in labels:
        c = mstage_count.get(key, 0)
        d = mstage_debt.get(key, 0)
        pct = f"{d/mach_debt*100:.1f}%" if mach_debt else "0%"
        avg = str(round(d / c)) if c else "0"
        stage_rows.append([label, str(c), f"{int(d):,}", pct, avg])
    stage_rows.append(["TOTAL", str(len(machine_r)), f"{int(mach_debt):,}", "1",
                        str(round(mach_debt / len(machine_r)) if machine_r else 0)])
    sheets_put(creds, "Dashboard!A8:E13", stage_rows)

    # Filter overview
    fstage_count = Counter(r["stage"] for r in filt_r)
    fstage_debt  = {s: sum(r["est_debt"] for r in filt_r if r["stage"] == s) for s in fstage_count}
    filter_rows  = []
    for key, label, note in [
        ("AUTO FLOW", "🔵  AUTO FLOW", "Still being retried by Recharge"),
        ("ESCALATE",  "🔴  ESCALATE",  "No payment = no filter replacement (machine rendered unusable)"),
    ]:
        c = fstage_count.get(key, 0)
        d = fstage_debt.get(key, 0)
        filter_rows.append([label, str(c), f"{int(d):,}", note])
    filter_rows.append(["TOTAL", str(len(filt_r)), f"{int(filt_debt):,}",
                         "Lower urgency — leverage filter dependency"])
    sheets_put(creds, "Dashboard!A15:D18", filter_rows)

    # Cohort analysis
    cohorts = defaultdict(lambda: {"n": 0, "debt": 0, "days": [], "succ": [], "stages": Counter()})
    for r in machine_r:
        c = r["cohort"]
        cohorts[c]["n"]      += 1
        cohorts[c]["debt"]   += r["est_debt"]
        cohorts[c]["days"].append(r["days_since"])
        cohorts[c]["succ"].append(r["succ_cycles"])
        cohorts[c]["stages"][r["stage"]] += 1

    cohort_rows = []
    for coh in sorted(cohorts):
        d = cohorts[coh]
        cohort_rows.append([
            coh,
            str(d["n"]),
            f"{int(d['debt']):,}",
            str(round(sum(d["days"]) / len(d["days"]))) if d["days"] else "0",
            str(round(sum(d["succ"]) / len(d["succ"]), 1)) if d["succ"] else "0",
            str(d["stages"].get("ESCALATE", 0)),
            str(d["stages"].get("INTERNAL — PRIORITY", 0)),
            str(d["stages"].get("INTERNAL — STANDARD", 0)),
            str(d["stages"].get("AUTO FLOW", 0)),
        ])
    cohort_rows.append([
        "TOTAL", str(len(machine_r)), f"{int(mach_debt):,}", "", "",
        str(sum(cohorts[c]["stages"].get("ESCALATE", 0)           for c in cohorts)),
        str(sum(cohorts[c]["stages"].get("INTERNAL — PRIORITY", 0) for c in cohorts)),
        str(sum(cohorts[c]["stages"].get("INTERNAL — STANDARD", 0) for c in cohorts)),
        str(sum(cohorts[c]["stages"].get("AUTO FLOW", 0)           for c in cohorts)),
    ])

    # Clear old cohort rows then write new ones (leave rows 50+ untouched — analyst section)
    sheets_clear(creds, "Dashboard!A22:I49")
    sheets_put(creds, "Dashboard!A22", cohort_rows)
    print(f"  Dashboard: {len(machine_r)} machine, {len(filt_r)} filter, {len(cohort_rows)-1} cohorts")


# ── Resolved customer tracking ─────────────────────────────────────────────────
def load_prev_customers():
    """Load customer map from previous run: email → {name, product, est_debt, days_since, stage, earliest}."""
    if os.path.exists(PREV_CUSTOMERS):
        with open(PREV_CUSTOMERS) as f:
            return json.load(f)
    return {}


def save_current_customers(results):
    """Persist today's customer list for comparison tomorrow."""
    customer_map = {
        r["email"]: {
            "full_name":  r["full_name"],
            "product":    r["product"],
            "est_debt":   r["est_debt"],
            "days_since": r["days_since"],
            "stage":      r["stage"],
            "succ_cycles": r["succ_cycles"],
            "earliest":   r["earliest"],
            "is_filter":  r["is_filter"],
        }
        for r in results
    }
    with open(PREV_CUSTOMERS, "w") as f:
        json.dump(customer_map, f)
    return customer_map


def get_activity_log_emails(creds):
    """Every email an analyst has logged a contact against (col C of BOTH logs).

    Escalation Cases counts too — it is worked by the escalation analysts, so a
    customer they contacted must not be filed as auto-recovery.
    """
    emails = set()
    for tab in ("📞 Activity Log", "🔴 Escalation Cases"):
        rows = sheets_get(creds, f"{tab}!C3:C2000")
        emails |= {row[0].strip().lower() for row in rows if row and row[0].strip()}
    return emails


def get_prior_resolution_counts(creds):
    """email → how many times it has ALREADY been logged as resolved.

    A customer whose card fails every billing cycle auto-recovers and re-enters the
    book each month; without this the tab counts each pass as a fresh recovery and
    credits the full debt again.
    """
    rows = sheets_get(creds, "✅ Resolved!B2:B20000")
    counts = {}
    for row in rows:
        if row and row[0].strip():
            e = row[0].strip().lower()
            counts[e] = counts.get(e, 0) + 1
    return counts


def classify_outcome(email):
    """Did this customer resume paying, or did the subscription get cancelled?

    'Left the book' conflates two opposite outcomes. Ask Recharge which it was.
    Returns one of: Resumed Payment | Cancelled — Churned | Left Book — Unknown
    """
    try:
        cust = rc_get(f"https://api.rechargeapps.com/customers?email={urllib.parse.quote(email)}")
        cs = cust.get("customers", [])
        if not cs:
            return "Left Book — Unknown"
        subs = rc_get(
            f"https://api.rechargeapps.com/subscriptions?customer_id={cs[0]['id']}&limit=100"
        ).get("subscriptions", [])
        if not subs:
            return "Left Book — Unknown"
        active = sum(1 for x in subs if (x.get("status") or "").lower() == "active")
        cancelled = sum(1 for x in subs if (x.get("status") or "").lower() == "cancelled")
        if active:
            return "Resumed Payment"
        if cancelled:
            return "Cancelled — Churned"
        return "Left Book — Unknown"
    except Exception as exc:
        print(f"  [classify_outcome] {email}: {exc}", flush=True)
        return "Left Book — Unknown"


def get_last_activity_date(creds, email):
    """Return the most recent date logged in Activity Log for a given email."""
    rows = sheets_get(creds, "📞 Activity Log!A3:C2000")
    dates = [row[0] for row in rows if len(row) >= 3 and row[2].strip().lower() == email.lower()]
    return max(dates) if dates else ""


def log_resolved_customers(creds, prev_customers, current_emails, activity_emails, today_str):
    """Log customers who left the funnel today, and say honestly what happened.

    Three things this records that the original did not:
      * Resolution Type  — Resumed Payment vs Cancelled — Churned (opposite outcomes)
      * Driver           — Analyst-Driven vs Auto-Recovery (who caused it)
      * Occurrence/Class — first-time vs a repeat of a customer already counted
    """
    resolved = [
        (email, data)
        for email, data in prev_customers.items()
        if email not in current_emails
    ]

    if not resolved:
        print("  No resolved customers today")
        return 0

    print(f"  {len(resolved)} customers resolved — logging...", flush=True)

    prior = get_prior_resolution_counts(creds)

    rows_to_write = []
    summary = {"Resumed Payment": 0, "Cancelled — Churned": 0, "Left Book — Unknown": 0}
    for email, d in resolved:
        e = email.lower()
        driver     = "Analyst-Driven" if e in activity_emails else "Auto-Recovery"
        outcome    = classify_outcome(email)
        summary[outcome] = summary.get(outcome, 0) + 1
        occurrence = prior.get(e, 0) + 1
        prior[e]   = occurrence          # a customer can resolve twice in one run
        if occurrence == 1:
            res_class = "First-time"
        elif occurrence < 3:
            res_class = "Repeat"
        else:
            res_class = "Chronic revolver"
        rows_to_write.append([
            today_str,
            email,
            d.get("full_name", ""),
            d.get("product", ""),
            str(int(d.get("est_debt", 0))),
            str(d.get("days_since", "")),
            str(d.get("succ_cycles", "")),
            d.get("stage", ""),
            outcome,
            d.get("earliest", ""),
            "",              # K — Last Analyst Activity, formula written below
            driver,          # L
            str(occurrence), # M
            res_class,       # N
        ])

    # Append rather than computing the next row and PUTting into it: the tab's grid
    # has a fixed row count, and a PUT past the last row fails. INSERT_ROWS grows
    # the grid instead, so this keeps working once the tab fills up.
    updated = sheets_append(creds, "✅ Resolved!A:N", rows_to_write)
    if not updated:
        raise RuntimeError(
            f"[resolved] failed to append {len(rows_to_write)} resolved customers — "
            "these would be lost, since tomorrow's baseline no longer contains them"
        )

    # Backfill col K in one write, using the rows the append actually landed on.
    m = re.search(r"![A-Z]+(\d+)(?::|$)", updated)
    if m:
        first_row = int(m.group(1))
        formulas = [
            [
                # MAXIFS returns 0 (not an error) when the customer was never logged,
                # which TEXT would render as "1899-12-30" — so blank it explicitly.
                f"=IFERROR(LET(d,MAXIFS('📞 Activity Log'!$A:$A,"
                f"'📞 Activity Log'!$C:$C,B{first_row + i}),"
                f"IF(d=0,\"\",TEXT(d,\"YYYY-MM-DD\"))),\"\")"
            ]
            for i in range(len(rows_to_write))
        ]
        try:
            sheets_put(creds, f"✅ Resolved!K{first_row}", formulas)
        except Exception as exc:
            # Cosmetic column. The rows are already appended; if this raised, main()
            # would skip save_current_customers and tomorrow would re-log the same
            # customers as resolved — the exact double-counting this commit removes.
            print(f"  [resolved] col K formulas skipped: {exc}", flush=True)

    firsts = sum(1 for r in rows_to_write if r[13] == "First-time")
    chronic = sum(1 for r in rows_to_write if r[13] == "Chronic revolver")
    print(
        f"  Logged {len(rows_to_write)}: {firsts} first-time, "
        f"{len(rows_to_write)-firsts} repeat (of which {chronic} chronic)", flush=True
    )
    print(
        f"    outcome — resumed {summary['Resumed Payment']}, "
        f"churned {summary['Cancelled — Churned']}, "
        f"unknown {summary['Left Book — Unknown']}", flush=True
    )
    return len(rows_to_write)


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    print("=== Wisewell Daily Sheet Refresh ===", flush=True)
    today = date.today()

    # 0. Fail fast on a dead credential, before ~1,000 requests and any sheet write
    preflight_recharge()

    # 1. Fetch error charges
    print(f"\n[1/5] Fetching Recharge error charges...", flush=True)
    charges = fetch_all_error_charges()
    if not charges:
        raise SystemExit(
            "FATAL: Recharge returned zero error charges. That has never been true for "
            "this store, so treat it as a fetch failure. Aborting before the sheet is cleared."
        )
    print(f"  {len(charges)} charges across {len({(c.get('customer') or {}).get('email','') for c in charges})} customers")

    # 2. Success counts (cached)
    print("\n[2/5] Loading success counts...", flush=True)
    success_counts = fetch_success_counts(charges, SUCCESS_CACHE)

    # 3. Build analysis
    print("\n[3/5] Building analysis...", flush=True)
    results  = build_analysis(charges, success_counts)
    machine  = [r for r in results if not r["is_filter"]]
    filt     = [r for r in results if r["is_filter"]]
    print(f"  Machine: {len(machine)}, AED {sum(r['est_debt'] for r in machine):,.0f}")
    print(f"  Filter:  {len(filt)}, AED {sum(r['est_debt'] for r in filt):,.0f}")

    # 4. Auth + write sheet data
    print("\n[4/6] Refreshing sheet...", flush=True)
    creds = get_sheets_creds()

    # Write machine tab. Write FIRST, then clear only the tail below what we wrote:
    # clearing before writing leaves the tab empty if the write then fails, and
    # sheets_put now raises, which would strand the team on an empty debt book.
    # Read the analyst columns BEFORE overwriting, so they can be re-attached by
    # email. MACHINE_CRM_WIDTH covers Subscription Start / Mostapha Notes /
    # Agent Status; FILTER_CRM_WIDTH covers Agent Status.
    machine_crm = get_crm_map(creds, "🔧 Machine Debt", MACHINE_CRM_WIDTH)
    filt_crm    = get_crm_map(creds, "🔄 Filter Debt", FILTER_CRM_WIDTH)
    print(f"  CRM preserved: {len(machine_crm)} machine, {len(filt_crm)} filter", flush=True)

    machine_rows = make_sheet_rows(machine, machine_crm, MACHINE_CRM_WIDTH)
    sheets_put(creds, "🔧 Machine Debt!A2", machine_rows)
    time.sleep(0.4)
    sheets_clear(creds, f"🔧 Machine Debt!A{2 + len(machine_rows)}:{MACHINE_LAST_COL}2000")
    time.sleep(0.4)

    # Write filter tab (same order, same reason)
    filt_rows = make_sheet_rows(filt, filt_crm, FILTER_CRM_WIDTH)
    sheets_put(creds, "🔄 Filter Debt!A2", filt_rows)
    time.sleep(0.4)
    sheets_clear(creds, f"🔄 Filter Debt!A{2 + len(filt_rows)}:{FILTER_LAST_COL}2000")
    time.sleep(0.4)

    # Update dashboard
    update_dashboard(creds, machine, filt)

    # 5. Resolved customer tracking
    print("\n[5/6] Checking for resolved customers...", flush=True)
    prev_customers   = load_prev_customers()
    current_emails   = {r["email"] for r in results}
    activity_emails  = get_activity_log_emails(creds)
    n_resolved = log_resolved_customers(
        creds, prev_customers, current_emails, activity_emails, today.isoformat()
    )
    save_current_customers(results)

    # 6. Append row to Recovery Tracker
    print("\n[6/7] Updating Recovery Tracker...", flush=True)
    mach_debt_total = round(sum(r["est_debt"] for r in machine))
    filt_debt_total = round(sum(r["est_debt"] for r in filt))
    total_debt      = mach_debt_total + filt_debt_total
    today_str       = today.isoformat()

    # Re-fresh credentials before Recovery Tracker writes in case token aged during data fetch
    creds.refresh(Request())

    existing_dates  = sheets_get(creds, "📈 Recovery Tracker!A:A")
    print(f"  Recovery Tracker existing rows: {len(existing_dates)}", flush=True)

    already_logged = any(row and row[0] == today_str for row in existing_dates)
    if already_logged:
        print(f"  Row for {today_str} already exists — skipping", flush=True)
    else:
        # Compute next row number for the delta formula (append lands at len+1)
        next_row = len(existing_dates) + 1
        delta_formula = f"=F{next_row}-F{next_row-1}" if next_row > 2 else ""
        row_data = [
            today_str,
            str(len(machine)),
            str(mach_debt_total),
            str(len(filt)),
            str(filt_debt_total),
            str(total_debt),
            delta_formula,
            # Col P is "AED Collected". (It was col L before Phone Number / Product /
            # Qty / Successful Billing Cycles were inserted; L is now a cycle count.)
            f"=SUMIF('📞 Activity Log'!$A:$A,A{next_row},'📞 Activity Log'!$P:$P)",
        ]
        print(f"  Writing Recovery Tracker row {next_row}: {row_data[:6]}", flush=True)
        # Use append API — finds last data row automatically, no row-counting fragility
        ok = sheets_append(creds, "📈 Recovery Tracker!A:H", [row_data])
        if ok:
            print(f"  ✅ Recovery Tracker row appended for {today_str}", flush=True)
        else:
            print(f"  ❌ Recovery Tracker append FAILED for {today_str}", flush=True)
    time.sleep(0.3)

    # 7. Save snapshot metadata
    print("\n[7/7] Saving snapshot...", flush=True)
    snap = {
        "date":             today.isoformat(),
        "machine_customers": len(machine),
        "filter_customers":  len(filt),
        "machine_debt":      round(sum(r["est_debt"] for r in machine)),
        "filter_debt":       round(sum(r["est_debt"] for r in filt)),
        "escalate_machine":  sum(1 for r in machine if r["stage"] == "ESCALATE"),
        "escalate_filter":   sum(1 for r in filt   if r["stage"] == "ESCALATE"),
    }
    with open("scripts/last_snapshot.json", "w") as f:
        json.dump(snap, f, indent=2)

    print(f"\n✅ Refresh complete — {today.isoformat()} | Sheet + Recovery Tracker updated")
    print(f"   {len(results)} total customers | AED {snap['machine_debt'] + snap['filter_debt']:,} total debt")


if __name__ == "__main__":
    main()
