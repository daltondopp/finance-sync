# finance-sync

Daily read-only sync of bank and credit card accounts from
[SimpleFIN Bridge](https://beta-bridge.simplefin.org) into Supabase (`finance_*` tables,
schema in `finance_schema.sql`), so Claude can query balances and transactions.

## Setup
1. Get a SimpleFIN access URL: create a setup token in SimpleFIN Bridge, then claim it once
   (tokens are single-use):
   ```sh
   curl -s -X POST "$(echo '<setup token>' | base64 -d)"
   ```
   The response is the access URL (`https://user:pass@bridge.simplefin.org/simplefin`).
2. Repo secrets: `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `SIMPLEFIN_ACCESS_URL`.
3. Actions → **Daily finance sync** → Run workflow with `sync_days` = 90.

Runs daily at 6:47 AM Mountain, and can be started by hand (workflow_dispatch).

## Failing runs
Every run writes a `finance_sync_runs` row first. The job then fails (so GitHub emails you) when:
- SimpleFIN reports errors, e.g. "Auth required" for a bank that needs signing in again, or
  rejects the access URL.
- An account has had no new transactions for 7+ days and its balance hasn't changed over that
  span (a connection that still reports a fresh `balance_date` but has stopped updating).
  Accounts marked `hidden` in `finance_accounts` are skipped.

## Reconnects
Reconnecting a bank in SimpleFIN gives its accounts new ids. The sync matches incoming accounts
to existing ones by `(org_name, name)` and keeps the existing id for the account, its
transactions and balance history. Incoming transactions that repeat an existing one on the same
account (same posted date and amount, similar description) under a new id are skipped.
