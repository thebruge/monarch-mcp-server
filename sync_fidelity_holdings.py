#!/usr/bin/env python3
"""
Run the Fidelity positions CSV sync from the command line.

This runs the same code as the ``sync_holdings_from_fidelity_csv`` tool,
outside an MCP client. A whole positions file means one security search per
new ticker plus two writes per new holding, which can take several minutes:
longer than MCP clients usually wait for one tool call. Run it here instead
so a long sync is not cut off halfway through.

Uses the session saved by ``login_setup.py`` and the account map at
``~/.monarch-mcp-server/fidelity_accounts.json`` (see the README).

Usage:
    uv run python sync_fidelity_holdings.py ~/Downloads/Portfolio_Positions.csv
    uv run python sync_fidelity_holdings.py ~/Downloads/Portfolio_Positions.csv --live
    uv run python sync_fidelity_holdings.py <csv> --live --report sync.json

Without --live nothing is written: it prints the plan. With --live it
creates, updates and deletes manual holdings, re-reads each account to
verify every change, and exits non-zero if any change did not verify.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

src_path = Path(__file__).parent / "src"
sys.path.insert(0, str(src_path))

from monarch_mcp_server.tools.holdings import (  # noqa: E402
    sync_holdings_from_fidelity_csv,
)

WRITES = ("create", "update", "delete")


def _summarise(account: Dict[str, Any], live: bool) -> Dict[str, Any]:
    plan: List[Dict[str, Any]] = account["plan"]
    summary: Dict[str, Any] = {
        "counts": account["counts"],
        "csv_total_value": account["csv_total_value"],
        "monarch_balance": account["monarch_balance"],
        "gap_percent": account["gap_percent"],
    }
    # CSV positions that were not synced (ambiguous ticker, institution-synced
    # holding), leaving out cash, pending activity and rows with no quantity.
    noteworthy = [
        {k: r.get(k) for k in ("ticker", "reason", "candidates") if r.get(k)}
        for r in plan
        if r["action"] == "skipped"
        and r.get("quantity")
        and "cash" not in (r.get("reason") or "")
    ]
    if noteworthy:
        summary["not_synced"] = noteworthy
    if live:
        summary["all_verified"] = account.get("all_verified")
        failures = [
            {
                k: r.get(k)
                for k in ("action", "ticker", "holding_id", "error", "result")
                if r.get(k) is not None
            }
            for r in plan
            if r["action"] in WRITES and (r.get("error") or not r.get("verified"))
        ]
        if failures:
            summary["failures"] = failures
    else:
        summary["changes"] = [
            {
                k: r.get(k)
                for k in (
                    "action",
                    "ticker",
                    "quantity",
                    "cost_basis_total",
                    "current_quantity",
                    "current_cost_basis_total",
                )
                if r.get(k) is not None
            }
            for r in plan
            if r["action"] in WRITES
        ]
    return summary


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync Monarch manual holdings from a Fidelity positions CSV."
    )
    parser.add_argument("csv", help="Fidelity Portfolio > Positions > Download CSV")
    parser.add_argument(
        "--live",
        action="store_true",
        help="apply the plan (default: dry run, nothing is written)",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="also write the full JSON report, with every operation sent, here",
    )
    args = parser.parse_args()

    if args.live:
        print("LIVE run: manual holdings will be created, updated and deleted.")
    print("Working; a full positions file can take several minutes...")
    out = json.loads(
        await sync_holdings_from_fidelity_csv(csv_path=args.csv, dry_run=not args.live)
    )
    if args.report:
        args.report.write_text(json.dumps(out, indent=1, default=str))

    if out.get("error"):
        print(json.dumps(out, indent=1, default=str))
        return 1

    for account in out["accounts"]:
        title = account["monarch_account_name"] or account["monarch_account_id"]
        print(f"\n=== {title} (…{account['last4']})")
        print(json.dumps(_summarise(account, args.live), indent=1, default=str))
    if out["skipped_accounts"]:
        print("\n=== Skipped accounts")
        print(json.dumps(out["skipped_accounts"], indent=1, default=str))
    if out.get("ignored_map_keys"):
        print(f"\nIgnored account map keys: {out['ignored_map_keys']}")
    if args.report:
        print(f"\nFull report: {args.report}")

    if args.live:
        print(f"\nAll changes verified: {out.get('success')}")
        return 0 if out.get("success") else 1
    print("\nDry run: nothing was written. Add --live to apply.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
