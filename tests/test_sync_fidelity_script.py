"""Tests for the command-line wrapper around the Fidelity holdings sync."""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "sync_fidelity_holdings.py"


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("sync_fidelity_holdings", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _report(success=True, verified=True):
    return {
        "dry_run": False,
        "success": success,
        "skipped_accounts": [{"last4": "9999", "reason": "no mapping"}],
        "accounts": [
            {
                "last4": "1234",
                "monarch_account_id": "a1",
                "monarch_account_name": "Brokerage",
                "csv_total_value": 100.0,
                "monarch_balance": 99.0,
                "gap_percent": -1.0,
                "counts": {"create": 1, "skipped": 2},
                "all_verified": verified,
                "plan": [
                    {
                        "action": "create",
                        "ticker": "VTI",
                        "quantity": 1,
                        "cost_basis_total": 90.0,
                        "verified": verified,
                    },
                    {
                        "action": "skipped",
                        "ticker": "BRKB",
                        "quantity": 10,
                        "reason": "Ticker 'BRKB' matches 2 securities",
                        "candidates": ["BRK.B", "BRK-B"],
                    },
                    {
                        "action": "skipped",
                        "ticker": "SPAXX",
                        "reason": "core cash / money market (already in the balance)",
                    },
                ],
            }
        ],
    }


async def test_dry_run_is_the_default(script, monkeypatch, capsys):
    sync = AsyncMock(return_value=json.dumps({**_report(), "dry_run": True}))
    monkeypatch.setattr(script, "sync_holdings_from_fidelity_csv", sync)
    monkeypatch.setattr(sys, "argv", ["prog", "positions.csv"])
    assert await script.main() == 0
    assert sync.await_args.kwargs == {"csv_path": "positions.csv", "dry_run": True}
    out = capsys.readouterr().out
    assert "nothing was written" in out
    assert "BRKB" in out and "SPAXX" not in out  # cash is not noteworthy


async def test_live_run_fails_when_a_change_did_not_verify(
    script, monkeypatch, capsys, tmp_path
):
    sync = AsyncMock(return_value=json.dumps(_report(success=False, verified=False)))
    monkeypatch.setattr(script, "sync_holdings_from_fidelity_csv", sync)
    report = tmp_path / "r.json"
    monkeypatch.setattr(
        sys, "argv", ["prog", "positions.csv", "--live", "--report", str(report)]
    )
    assert await script.main() == 1
    assert sync.await_args.kwargs["dry_run"] is False
    assert json.loads(report.read_text())["success"] is False
    assert "failures" in capsys.readouterr().out


async def test_tool_error_exits_non_zero(script, monkeypatch):
    sync = AsyncMock(return_value=json.dumps({"error": True, "message": "no map"}))
    monkeypatch.setattr(script, "sync_holdings_from_fidelity_csv", sync)
    monkeypatch.setattr(sys, "argv", ["prog", "positions.csv"])
    assert await script.main() == 1
