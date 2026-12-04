"""
Daily finance sync: SimpleFIN Bridge -> Supabase (read-only bank/credit card data).

First run: put a SimpleFIN *setup token* in the SIMPLEFIN_SETUP_TOKEN secret. The script
claims it once, stores the resulting access URL in public.finance_config, and reuses it
after that (setup tokens are single-use). You can delete the secret afterwards.

Every run writes a finance_sync_runs row, then exits non-zero if SimpleFIN reported errors
(e.g. "Auth required") or a bank looks stuck: none of its accounts has a new transaction or a
balance change in the last STALE_DAYS days.

Reconnects: SimpleFIN issues new account ids when a bank is reconnected. Incoming accounts are
matched to existing finance_accounts rows by (org_name, name) and keep the existing id, and
incoming transactions that duplicate an existing row (same account, posted_date, amount,
similar description) under a different id are skipped.

Env vars (GitHub secrets):
  SUPABASE_URL, SUPABASE_SERVICE_KEY   required (same as the health sync)
  SIMPLEFIN_SETUP_TOKEN                needed only for the first run
  SIMPLEFIN_ACCESS_URL                 optional override instead of the stored one
  FINANCE_SYNC_DAYS                    default 14 (use up to 90 for a backfill)
  TZ_NAME                              default America/Denver
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo(os.getenv("TZ_NAME", "America/Denver"))
SYNC_DAYS = int(os.getenv("FINANCE_SYNC_DAYS") or "14")
CHUNK_DAYS = 45  # SimpleFIN recommends <=45 days per request
STALE_DAYS = 7
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
HDRS = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}


# ---------------------------------------------------------------- supabase

def sb_get(path: str, params: dict) -> list:
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{path}", headers=HDRS, params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def sb_upsert(table: str, rows: list[dict], on_conflict: str) -> int:
    if not rows:
        return 0
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/{table}",
        headers={**HDRS, "Prefer": "resolution=merge-duplicates,return=minimal"},
        params={"on_conflict": on_conflict},
        data=json.dumps(rows),
        timeout=60,
    )
    if r.status_code >= 300:
        raise RuntimeError(f"upsert {table} failed: {r.status_code} {r.text[:300]}")
    return len(rows)


def sb_insert(table: str, row: dict) -> None:
    requests.post(f"{SUPABASE_URL}/rest/v1/{table}", headers={**HDRS, "Prefer": "return=minimal"},
                  data=json.dumps(row), timeout=30).raise_for_status()


def sb_delete(table: str, params: dict) -> None:
    requests.delete(f"{SUPABASE_URL}/rest/v1/{table}", headers=HDRS, params=params, timeout=30).raise_for_status()


# ---------------------------------------------------------------- simplefin

class SimpleFINError(Exception):
    pass


def access_url() -> str | None:
    if os.getenv("SIMPLEFIN_ACCESS_URL"):
        return os.environ["SIMPLEFIN_ACCESS_URL"].strip()
    stored = sb_get("finance_config", {"key": "eq.simplefin_access_url", "select": "value"})
    if stored:
        return stored[0]["value"]
    token = os.getenv("SIMPLEFIN_SETUP_TOKEN", "").strip()
    if not token:
        print("Waiting for setup: add a SIMPLEFIN_SETUP_TOKEN secret, then re-run this workflow.")
        return None
    # Make sure we can write before spending the single-use token
    try:
        sb_upsert("finance_config", [{"key": "write_check", "value": "ok",
                                      "updated_at": datetime.now(timezone.utc).isoformat()}], "key")
    except RuntimeError as e:
        sys.exit("Can't write to Supabase, so the setup token was NOT used. SUPABASE_SERVICE_KEY must be "
                 f"the service_role key (not anon/publishable). Details: {e}")
    claim_url = base64.b64decode(token + "=" * (-len(token) % 4)).decode().strip()
    r = requests.post(claim_url, headers={"Content-Length": "0"}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Claiming the setup token failed ({r.status_code}). Tokens are single-use; make a new one.")
    url = r.text.strip()
    sb_upsert("finance_config", [{"key": "simplefin_access_url", "value": url,
                                  "updated_at": datetime.now(timezone.utc).isoformat()}], "key")
    print("Claimed SimpleFIN setup token and stored the access URL.")
    return url



def fetch_accounts(url: str, start: datetime, end: datetime) -> dict:
    parts = urlsplit(url)
    auth = (parts.username or "", parts.password or "")
    netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
    base = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    r = requests.get(f"{base}/accounts", auth=auth, timeout=90, params={
        "start-date": int(start.timestamp()), "end-date": int(end.timestamp()), "pending": 1})
    if r.status_code == 403:
        raise SimpleFINError("SimpleFIN rejected the access URL (403). Re-run with a new SIMPLEFIN_SETUP_TOKEN "
                             "after deleting the simplefin_access_url row in finance_config.")
    if r.status_code >= 300:
        raise SimpleFINError(f"SimpleFIN /accounts failed: {r.status_code} {r.text[:300]}")
    return r.json()


def simplefin_errors(data: dict) -> list[str]:
    out = [str(e) for e in data.get("errors") or []]
    for e in data.get("errlist") or []:  # protocol v2 structured errors
        out.append((e.get("msg") or e.get("code") or str(e)) if isinstance(e, dict) else str(e))
    return out


def money(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def ts(epoch):
    return datetime.fromtimestamp(int(epoch), timezone.utc) if epoch else None


def norm_desc(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def similar_desc(a: str | None, b: str | None) -> bool:
    a, b = norm_desc(a), norm_desc(b)
    if not a or not b:
        return a == b
    return a in b or b in a or SequenceMatcher(None, a, b).ratio() >= 0.8


# ---------------------------------------------------------------- reconnects

def map_reconnected(accounts: dict[str, dict]) -> dict[str, str]:
    """Incoming SimpleFIN id -> id to store under (the existing id when (org_name, name) matches)."""
    existing = sb_get("finance_accounts", {"select": "id,org_name,name,updated_at", "order": "updated_at.desc"})
    by_key: dict[tuple, str] = {}
    for row in existing:  # newest first, so the most recently updated row wins
        by_key.setdefault((row["org_name"], row["name"]), row["id"])
    existing_ids = {row["id"] for row in existing}
    mapping = {}
    for inc_id, a in accounts.items():
        key = ((a.get("org") or {}).get("name"), a.get("name") or inc_id)
        target = by_key.get(key)
        # Only remap a brand-new id, and never onto an id SimpleFIN is still sending itself
        if inc_id not in existing_ids and target and target != inc_id and target not in accounts:
            print(f"Reconnect: {key[0]} / {key[1]}: storing {inc_id} as {target}")
            mapping[inc_id] = target
        else:
            mapping[inc_id] = inc_id
    return mapping


def drop_duplicate_txns(txn_rows: list[dict], since: str) -> list[dict]:
    """Skip incoming rows that duplicate an existing posted row on the same account under another id."""
    acct_ids = sorted({r["account_id"] for r in txn_rows})
    if not acct_ids:
        return txn_rows
    existing = sb_get("finance_transactions", {
        "select": "account_id,id,posted_date,amount,description",
        "account_id": f"in.({','.join(acct_ids)})", "pending": "eq.false", "posted_date": f"gte.{since}",
        "limit": 10000})
    incoming_ids = {(r["account_id"], r["id"]) for r in txn_rows}
    pool: dict[tuple, list[dict]] = {}
    for e in existing:
        if (e["account_id"], e["id"]) in incoming_ids:
            continue  # same id: a normal upsert, not a duplicate
        pool.setdefault((e["account_id"], e["posted_date"], round(float(e["amount"]), 2)), []).append(e)
    kept, skipped = [], 0
    for r in txn_rows:
        candidates = pool.get((r["account_id"], r["posted_date"], r["amount"]), [])
        match = next((e for e in candidates if similar_desc(e["description"], r["description"])), None)
        if match and not r["pending"]:
            candidates.remove(match)  # one existing row absorbs at most one incoming row
            skipped += 1
        else:
            kept.append(r)
    if skipped:
        print(f"Skipped {skipped} duplicate transactions (same account, date, amount, similar description).")
    return kept


# ---------------------------------------------------------------- health checks

def stale_banks(acct_ids: list[str], today: date) -> list[str]:
    """Banks (org_name) where no account has a transaction posted in the last STALE_DAYS days or a
    balance change over that span. Judged per bank so a quiet card at an active bank isn't flagged."""
    if not acct_ids:
        return []
    cutoff = (today - timedelta(days=STALE_DAYS)).isoformat()
    ids = f"in.({','.join(acct_ids)})"
    accts = sb_get("finance_accounts", {"select": "id,org_name,name,balance,hidden", "id": ids})
    recent = {r["account_id"] for r in sb_get("finance_transactions", {
        "select": "account_id", "account_id": ids, "posted_date": f"gt.{cutoff}", "limit": 10000})}
    old_bal: dict[str, str | None] = {}
    for h in sb_get("finance_balance_history", {
            "select": "account_id,as_of_date,balance", "account_id": ids,
            "as_of_date": f"lte.{cutoff}", "order": "as_of_date.desc", "limit": 10000}):
        old_bal.setdefault(h["account_id"], h["balance"])  # latest balance at least STALE_DAYS old
    active: set[str] = set()   # banks with at least one account showing activity
    judged: set[str] = set()   # banks with at least one account old enough to judge
    for a in accts:
        if a["hidden"]:
            continue
        bank = a["org_name"]
        prev = old_bal.get(a["id"])
        if a["id"] in recent:
            active.add(bank)
        elif prev is not None and a["balance"] is not None:
            judged.add(bank)
            if float(prev) != float(a["balance"]):
                active.add(bank)
    return [f"{bank}: no account has new transactions or a balance change in {STALE_DAYS}+ days"
            for bank in sorted(judged - active, key=str)]


# ---------------------------------------------------------------- main

def main() -> int:
    url = access_url()
    if not url:
        return 0
    now = datetime.now(timezone.utc)
    today = now.astimezone(TZ).date()
    start_all = now - timedelta(days=SYNC_DAYS)

    accounts: dict[str, dict] = {}
    txns: dict[tuple, dict] = {}
    errors: list[str] = []

    try:
        chunk_start = start_all
        while chunk_start < now:
            chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS), now)
            data = fetch_accounts(url, chunk_start, chunk_end)
            errors += [e for e in simplefin_errors(data) if e not in errors]
            for a in data.get("accounts", []):
                accounts[a["id"]] = a  # last chunk = freshest balance
                for t in a.get("transactions", []):
                    txns[(a["id"], t["id"])] = t
            chunk_start = chunk_end
    except (SimpleFINError, requests.RequestException) as e:
        errors.append(str(e))
        sb_insert("finance_sync_runs", {"accounts": 0, "transactions": 0, "errors": errors})
        print("SimpleFIN:", e)
        return 1

    id_map = map_reconnected(accounts)

    stamp = now.isoformat()
    acct_rows, hist_rows = [], []
    for inc_id, a in accounts.items():
        acct_id = id_map[inc_id]
        org = a.get("org") or {}
        bdate = ts(a.get("balance-date"))
        acct_rows.append({
            "id": acct_id, "org_name": org.get("name"), "org_domain": org.get("domain"),
            "name": a.get("name") or inc_id, "currency": a.get("currency") or "USD",
            "balance": money(a.get("balance")), "available_balance": money(a.get("available-balance")),
            "balance_date": bdate.isoformat() if bdate else None, "updated_at": stamp,
        })
        hist_rows.append({
            "account_id": acct_id, "as_of_date": (bdate or now).astimezone(TZ).date().isoformat(),
            "balance": money(a.get("balance")), "available_balance": money(a.get("available-balance")),
        })

    txn_rows = []
    for (inc_id, _), t in txns.items():
        posted = ts(t.get("posted")) or ts(t.get("transacted_at"))
        trans = ts(t.get("transacted_at"))
        txn_rows.append({
            "account_id": id_map[inc_id], "id": t["id"],
            "posted_at": posted.isoformat() if posted else None,
            "posted_date": posted.astimezone(TZ).date().isoformat() if posted else None,
            "transacted_at": trans.isoformat() if trans else None,
            "amount": money(t.get("amount")) or 0,
            "description": t.get("description"), "payee": t.get("payee"), "memo": t.get("memo"),
            "pending": bool(t.get("pending")), "updated_at": stamp,
        })

    start_date = start_all.astimezone(TZ).date()
    # A few days of slack: a re-issued transaction can post a day or two off from the original window
    txn_rows = drop_duplicate_txns(txn_rows, (start_date - timedelta(days=3)).isoformat())

    # Pending transactions get new ids once they post, so clear old pending rows in the window first
    for acct_id in set(id_map.values()):
        sb_delete("finance_transactions", {"account_id": f"eq.{acct_id}", "pending": "eq.true",
                                           "posted_date": f"gte.{start_date.isoformat()}"})

    sb_upsert("finance_accounts", acct_rows, "id")
    sb_upsert("finance_balance_history", hist_rows, "account_id,as_of_date")
    for i in range(0, len(txn_rows), 500):
        sb_upsert("finance_transactions", txn_rows[i:i + 500], "account_id,id")

    stale = stale_banks(sorted(set(id_map.values())), today)
    problems = errors + [f"Stale: {s}" for s in stale]
    sb_insert("finance_sync_runs", {"accounts": len(acct_rows), "transactions": len(txn_rows),
                                    "errors": problems or None})

    print(f"Synced {len(acct_rows)} accounts, {len(txn_rows)} transactions over {SYNC_DAYS} days.")
    for e in errors:
        print("SimpleFIN:", e)
    for s in stale:
        print("Stale:", s)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
