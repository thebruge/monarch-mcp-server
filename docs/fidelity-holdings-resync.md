# Fidelity → Monarch holdings re-sync

A runbook for keeping manual holdings in Monarch in step with Fidelity, for
accounts whose institution sync reports the right balance but no holdings
(for example accounts holding Fidelity Basket Portfolios). It is written for
an assistant using this MCP server: paste it into a chat, a project's
instructions or the assistant's memory, then ask it to "re-sync my Fidelity
holdings".

Setup (once) is in the README under "Manual Investment Holdings": the
account map at `~/.monarch-mcp-server/fidelity_accounts.json`, and a first
sync of everything, best run with `sync_fidelity_holdings.py`.

## When

After downloading a fresh positions file from Fidelity (Portfolio →
Positions → Download). It usually lands in `~/Downloads` as
`Portfolio_Positions_<Mon-DD-YYYY>.csv`. Use the newest one unless told
otherwise.

## Steps

1. **Dry run.** Call `sync_holdings_from_fidelity_csv` with `csv_path` set to
   the file, leaving `dry_run` at its default (true).
2. **Report** for each account:
   - only the rows whose action is `create`, `update` or `delete`, as a
     table: action, ticker, quantity (current → new), cost basis total
     (current → new); give a count of unchanged rows;
   - the CSV total vs Monarch balance, and the gap %;
   - then anything that needs attention:
     - any `delete` (a manual holding no longer in the CSV, usually a sale);
     - any `skipped` row that is not cash, pending activity or a
       holding the institution syncs (for example an ambiguous ticker),
       with its candidates;
     - any gap larger than ±2%;
     - any account in `skipped_accounts` that is not deliberately unmapped.
3. **Stop and wait** for an explicit go-ahead.
4. **Apply.** Call `sync_holdings_from_fidelity_csv` again with the same
   `csv_path` and `dry_run=false`. Report the counts per account,
   `all_verified`, and every row that failed or did not verify, with its
   error.
5. If the dry run plans more than about 20 creates (a new basket, a newly
   mapped account), do not apply it from the chat: it can outlast an MCP
   client's tool-call timeout. Run it from a terminal in the repo instead:
   `uv run python sync_fidelity_holdings.py <csv> --live`.

## Facts and rules

- The account map links the last four digits of each Fidelity account number
  to a Monarch account id. Accounts left out of it are skipped.
- Only manual holdings are ever changed. Holdings the institution sync
  supplies (`isManual` false) are always skipped; never call
  `update_holding` or `delete_manual_holding` on them (the tools refuse
  anyway).
- Monarch stores cost basis as the position's **total** cost. The sync sends
  Fidelity's cost basis total as is. `create_manual_holding` and
  `update_holding` take a cost per share and send quantity × that. Results
  show `cost_basis_total`, `cost_basis_per_share` and `monarch_basis`
  (Monarch's own total); `verified` compares Monarch's total with what was
  sent.
- Core cash rows (SPAXX, FDRXX, CORE and other money market or sweep rows)
  are skipped: the synced balance already includes cash. The gap % is
  normally slightly negative (about −0.3% to −1%) because the CSV is priced
  later than Monarch's last institution sync.
- Tickers are matched ignoring punctuation, so Fidelity's `BRKB` matches an
  existing `BRK.B` holding. A new ticker that matches several securities is
  skipped; add it with `create_manual_holding` and an explicit
  `security_id` (from `search_securities`).
- Monarch allows one holding per security per account, so change an existing
  holding with `update_holding` rather than creating a second one.
