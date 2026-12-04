# finance-sync

Daily read-only sync of bank and credit card accounts from
[SimpleFIN Bridge](https://beta-bridge.simplefin.org) into Supabase (`finance_*` tables,
schema in `finance_schema.sql`), so Claude can query balances and transactions.

## Setup
1. Repo secrets: `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `SIMPLEFIN_SETUP_TOKEN`.
2. Actions → **Daily finance sync** → Run workflow with `sync_days` = 90.

The setup token is claimed once; the access URL is stored in `finance_config` and reused.
Runs daily at 6:47 AM Mountain, and can be started by hand (workflow_dispatch).

## Failing runs
Every run writes a `finance_sync_runs` row first. The job then fails (so GitHub emails you) when:
- SimpleFIN reports errors, e.g. "Auth required" for a bank that needs signing in again, or
  rejects the access URL.
- A bank looks stuck: none of its accounts has had a new transaction or a balance change in
  7+ days (a connection that still reports a fresh `balance_date` but has stopped updating).
  It's judged per bank, so a quiet card at a bank whose other accounts are active isn't
  flagged. Accounts marked `hidden` in `finance_accounts` are ignored.

## Reconnects
Reconnecting a bank in SimpleFIN gives its accounts new ids. The sync matches incoming accounts
to existing ones by `(org_name, name)` and keeps the existing id for the account, its
transactions and balance history. Incoming transactions that repeat an existing one on the same
account (same posted date and amount, similar description) under a new id are skipped.
