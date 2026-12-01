"""Tests for the manual investment holdings tools."""

import json
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

import pytest

from monarch_mcp_server import read_only
from monarch_mcp_server.tools import holdings as hd
from monarch_mcp_server.tools.holdings import (
    create_manual_holding,
    delete_manual_holding,
    load_account_map,
    merge_positions,
    normalize_ticker,
    parse_fidelity_csv,
    parse_number,
    plan_account,
    search_securities,
    sync_holdings_from_fidelity_csv,
    update_holding,
)

WRITE_OPS = {
    "Common_CreateManualHolding",
    "Common_UpdateHolding",
    "Common_DeleteHolding",
}

SECURITIES = {
    "s-vti": {
        "id": "s-vti",
        "ticker": "VTI",
        "name": "Vanguard Total Stock",
        "type": "etf",
        "currentPrice": 361.08,
    },
    "s-vtiax": {
        "id": "s-vtiax",
        "ticker": "VTIAX",
        "name": "Vanguard Intl Admiral",
        "type": "mutual_fund",
        "currentPrice": 43.07,
    },
    "s-nvda": {
        "id": "s-nvda",
        "ticker": "NVDA",
        "name": "NVIDIA",
        "type": "equity",
        "currentPrice": 152.55,
    },
    "s-brkb": {
        "id": "s-brkb",
        "ticker": "BRK.B",
        "name": "Berkshire Hathaway B",
        "type": "equity",
        "currentPrice": 574.12,
    },
    "s-voo": {
        "id": "s-voo",
        "ticker": "VOO",
        "name": "Vanguard S&P 500",
        "type": "etf",
        "currentPrice": 672.84,
    },
    "s-aapl": {
        "id": "s-aapl",
        "ticker": "AAPL",
        "name": "Apple",
        "type": "equity",
        "currentPrice": 354.00,
    },
    # Monarch has a placeholder record named after Berkshire B's CUSIP whose
    # ticker is literally "BRKB", and it has no price.
    "s-brkb-cusip": {
        "id": "s-brkb-cusip",
        "ticker": "BRKB",
        "name": "Cusip 084670702000",
        "type": "equity",
        "currentPrice": None,
    },
    "s-ph": {
        "id": "s-ph",
        "ticker": "ZZPH",
        "name": "Cusip 000000000000",
        "type": "equity",
        "currentPrice": None,
    },
    "s-dup1": {
        "id": "s-dup1",
        "ticker": "DUP",
        "name": "Dup One",
        "type": "equity",
        "currentPrice": 1.0,
    },
    "s-dup2": {
        "id": "s-dup2",
        "ticker": "DUP",
        "name": "Dup Two",
        "type": "equity",
        "currentPrice": 1.0,
    },
}


class FakeMonarch:
    """Just enough of Monarch's GraphQL surface, with state, to test writes."""

    def __init__(self, accounts: Dict[str, Dict[str, Any]], holdings: Dict[str, List]):
        self.accounts = accounts
        self.holdings = holdings  # account id -> list of holding dicts
        self.calls: List[Dict[str, Any]] = []
        self.next_id = 900
        self.reject: Dict[str, Dict[str, Any]] = {}

    async def get_accounts(self):
        return {"accounts": list(self.accounts.values())}

    def ops(self) -> List[str]:
        return [c["operation"] for c in self.calls]

    def write_ops(self) -> List[str]:
        return [op for op in self.ops() if op in WRITE_OPS]

    def _find(self, holding_id):
        for account_id, rows in self.holdings.items():
            for h in rows:
                if h["id"] == holding_id:
                    return account_id, h
        return None, None

    async def gql_call(self, operation, graphql_query, variables=None):
        variables = variables or {}
        self.calls.append({"operation": operation, "variables": variables})
        if operation in self.reject:
            key = {
                "Common_CreateManualHolding": "createManualHolding",
                "Common_UpdateHolding": "updateHolding",
                "Common_DeleteHolding": "deleteHolding",
            }[operation]
            return {key: {"errors": self.reject[operation]}}
        if operation == "SecuritySearch":
            q = variables["search"].upper()
            found = [s for s in SECURITIES.values() if s["ticker"].startswith(q)]
            return {"securities": found[: variables.get("limit") or 10]}
        if operation == "GetHoldingDetailsFormSecurityDetails":
            return {"security": SECURITIES.get(variables["id"])}
        if operation == "Web_GetHoldings":
            (account_id,) = variables["input"]["accountIds"]
            edges = []
            for h in self.holdings.get(account_id, []):
                sec = SECURITIES[h["security_id"]]
                edges.append(
                    {
                        "node": {
                            "id": f"agg-{h['id']}",
                            # Like Monarch: the aggregate's basis is the
                            # stored total (userCostBasis is a total).
                            "basis": (
                                h.get("userCostBasis")
                                if h.get("userCostBasis") is not None
                                else h.get("costBasis", sec["currentPrice"])
                            ),
                            "holdings": [
                                {
                                    "id": h["id"],
                                    "type": sec["type"],
                                    "name": sec["name"],
                                    "ticker": sec["ticker"],
                                    "isManual": h["isManual"],
                                    "quantity": h["quantity"],
                                    "costBasis": h.get(
                                        "costBasis", sec["currentPrice"]
                                    ),
                                    "userCostBasis": h.get("userCostBasis"),
                                    "userPrice": None,
                                    "closingPrice": sec["currentPrice"],
                                }
                            ],
                            "security": sec,
                        }
                    }
                )
            return {"portfolio": {"aggregateHoldings": {"edges": edges}}}
        if operation == "Common_CreateManualHolding":
            inp = variables["input"]
            self.next_id += 1
            new = {
                "id": f"h{self.next_id}",
                "security_id": inp["securityId"],
                "isManual": True,
                "quantity": inp["quantity"],
            }
            self.holdings.setdefault(inp["accountId"], []).append(new)
            return {
                "createManualHolding": {
                    "holding": {"id": new["id"], "ticker": "X"},
                    "errors": None,
                }
            }
        if operation == "Common_UpdateHolding":
            inp = variables["input"]
            _, h = self._find(inp["id"])
            h["quantity"] = inp["quantity"]
            h["userCostBasis"] = inp["userCostBasis"]
            return {"updateHolding": {"holding": {"id": inp["id"]}, "errors": None}}
        if operation == "Common_DeleteHolding":
            account_id, h = self._find(variables["id"])
            self.holdings[account_id].remove(h)
            return {"deleteHolding": {"deleted": True, "errors": None}}
        raise AssertionError(f"unexpected operation {operation}")


ACCOUNTS = {
    "acc-ind": {
        "id": "acc-ind",
        "displayName": "Fidelity Individual",
        "displayBalance": 10000.0,
        "holdingsCount": 2,
        "type": {"name": "brokerage"},
    },
    "acc-synced": {
        "id": "acc-synced",
        "displayName": "Synced Brokerage",
        "displayBalance": 700.0,
        "holdingsCount": 1,
        "type": {"name": "brokerage"},
    },
}


@pytest.fixture
def fake():
    client = FakeMonarch(
        {k: dict(v) for k, v in ACCOUNTS.items()},
        {
            "acc-ind": [
                {
                    "id": "h-vti",
                    "security_id": "s-vti",
                    "isManual": True,
                    "quantity": 10.0,
                    "userCostBasis": 300.0,
                },
                {
                    "id": "h-aapl",
                    "security_id": "s-aapl",
                    "isManual": True,
                    "quantity": 5.0,
                    "userCostBasis": None,
                },
            ],
            "acc-synced": [
                {
                    "id": "h-voo-plaid",
                    "security_id": "s-voo",
                    "isManual": False,
                    "quantity": 1.0,
                },
            ],
        },
    )
    with patch.object(hd, "get_monarch_client", AsyncMock(return_value=client)):
        yield client


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------

CSV_TEXT = (
    "﻿Account number,Account name,Sleeve name,Basket name,Symbol,Description,"
    "Quantity,Last price,Last price change,Current value,Today's gain/loss dollar,"
    "Today's gain/loss percent,Total gain/loss dollar,Total gain/loss percent,"
    "Percent of account,Cost basis total,Average cost basis,Type\n"
    "Z11114321,Individual,,Top Stocks,NVDA,NVIDIA CORPORATION COM,52,$152.55,+$1.20,"
    '"$7,932.60",+$62.40,+0.79%,"+$7,100.25",+853.03%,1.2%,$832.35,$16.01,Cash,\n'
    "Z11114321,Individual,,Tech AI,NVDA,NVIDIA CORPORATION COM,0.825,$152.55,+$1.20,"
    "$125.85,+$0.99,+0.79%,-$41.99,-25.02%,0.1%,$167.84,$203.44,Margin,\n"
    "Z11114321,Individual,,2 Fund,BRKB,BERKSHIRE HATHAWAY,10,$574.12,--,$5741.20,"
    "--,--,--,--,--,n/a,--,Cash,\n"
    "Z11114321,Individual,,,SPAXX,HELD IN MONEY MARKET,,,,$230.78,,,,,0.1%,,,Cash,\n"
    "Z11114321,Individual,,,FDRXX**,HELD IN MONEY MARKET,,,,$10.00,,,,,,,,Cash,\n"
    "Z11114321,Individual,,,Pending Activity,,,,,$-5.00,,,,,,,,,\n"
    "Z11114321,Individual,,,XYZ,NO QUANTITY CORP,--,$1.00,,$0.00,,,,,,,,Cash,\n"
    "Z22228765,Risky,,Tech AI,AAPL,APPLE INC,1,$354.00,,$354.00,,,,,,$300.00,"
    "$300.00,Margin,\n"
    "\n"
    '"The data and information in this spreadsheet is provided to you solely"\n'
    "\n"
    '"Date downloaded Nov-30-2026 at 7:25 p.m ET"\n'
)


class TestParseNumber:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("$1,234.56", 1234.56),
            ("+$1.20", 1.20),
            ("-$41.99", -41.99),
            ("$-5.00", -5.0),
            ("(5.00)", -5.0),
            ("+853.03%", 853.03),
            ("0.825", 0.825),
            ("--", None),
            ("n/a", None),
            ("N/A", None),
            ("", None),
            (None, None),
            ("abc", None),
        ],
    )
    def test_values(self, raw, expected):
        assert parse_number(raw) == expected


class TestNormalizeTicker:
    def test_punctuation_and_cash_marker_are_ignored(self):
        assert normalize_ticker("BRKB") == normalize_ticker("BRK.B")
        assert normalize_ticker("SPAXX**") == "SPAXX"
        assert normalize_ticker(" vti ") == "VTI"


class TestParseFidelityCsv:
    def test_rows_skips_and_footer(self):
        rows = parse_fidelity_csv(CSV_TEXT)
        assert {r["last4"] for r in rows} == {"4321", "8765"}
        by = {(r["symbol"], r["description"][:4]): r for r in rows}
        assert len(rows) == 8  # footer and blank lines dropped
        nvda = [r for r in rows if r["symbol"] == "NVDA"]
        assert [r["quantity"] for r in nvda] == [52.0, 0.825]
        assert nvda[0]["current_value"] == 7932.60
        assert nvda[0]["skip_reason"] is None
        brkb = by[("BRKB", "BERK")]
        assert brkb["cost_basis_total"] is None and brkb["average_cost_basis"] is None
        reasons = {r["symbol"]: r["skip_reason"] for r in rows if r["skip_reason"]}
        assert reasons["SPAXX"].startswith("core cash")  # no ** in newer exports
        assert reasons["FDRXX"].startswith("core cash")  # ** stripped from symbol
        assert reasons["Pending Activity"] == "pending activity"
        assert reasons["XYZ"] == "no quantity"

    def test_full_account_numbers_never_appear(self):
        rows = parse_fidelity_csv(CSV_TEXT)
        dumped = json.dumps(rows)
        assert "11114321" not in dumped and "Z1111" not in dumped
        assert all(set(r) >= {"last4"} and "account_number" not in r for r in rows)

    def test_capitalized_headers_from_older_exports(self):
        text = (
            "Account Number,Account Name,Symbol,Description,Quantity,Last Price,"
            "Current Value,Cost Basis Total,Average Cost Basis,Type\n"
            "X99991234,Roth,VTI,VANGUARD,3,$361.08,$1083.24,$900.00,$300.00,Cash\n"
        )
        (row,) = parse_fidelity_csv(text)
        assert row["last4"] == "1234" and row["cost_basis_total"] == 900.0

    def test_not_a_positions_csv(self):
        with pytest.raises(ValueError, match="Fidelity positions CSV"):
            parse_fidelity_csv("Date,Amount\n2026-01-01,5\n")


class TestMergePositions:
    def test_duplicate_symbols_across_baskets_are_summed(self):
        rows = [r for r in parse_fidelity_csv(CSV_TEXT) if r["last4"] == "4321"]
        merged = {p["ticker"]: p for p in merge_positions(rows)}
        nvda = merged["NVDA"]
        assert nvda["quantity"] == pytest.approx(52.825)
        assert nvda["lots"] == 2
        assert nvda["cost_basis_total"] == pytest.approx(832.35 + 167.84)
        assert nvda["cost_basis_per_share"] == pytest.approx(
            (832.35 + 167.84) / 52.825, abs=1e-4
        )
        assert set(merged) == {"NVDA", "BRKB"}  # cash, pending, no-qty excluded
        assert merged["BRKB"]["cost_basis_per_share"] is None

    def test_average_cost_fills_a_missing_total(self):
        rows = [
            {
                "symbol": "VTI",
                "quantity": 2.0,
                "cost_basis_total": None,
                "average_cost_basis": 100.0,
                "current_value": 700.0,
                "skip_reason": None,
            },
            {
                "symbol": "VTI",
                "quantity": 2.0,
                "cost_basis_total": 300.0,
                "average_cost_basis": 150.0,
                "current_value": 700.0,
                "skip_reason": None,
            },
        ]
        (vti,) = merge_positions(rows)
        assert vti["cost_basis_per_share"] == pytest.approx(125.0)

    def test_one_unknown_lot_makes_merged_cost_unknown(self):
        rows = [
            {
                "symbol": "VTI",
                "quantity": 2.0,
                "cost_basis_total": 200.0,
                "average_cost_basis": None,
                "current_value": 1,
                "skip_reason": None,
            },
            {
                "symbol": "VTI",
                "quantity": 2.0,
                "cost_basis_total": None,
                "average_cost_basis": None,
                "current_value": 1,
                "skip_reason": None,
            },
        ]
        (vti,) = merge_positions(rows)
        assert vti["quantity"] == 4.0 and vti["cost_basis_per_share"] is None


class TestAccountMap:
    def test_placeholders_and_comments_are_ignored(self, tmp_path):
        path = tmp_path / "map.json"
        path.write_text(
            json.dumps(
                {
                    "_comment": "fill me in",
                    "LAST4_ROTH": "acc-roth",
                    "4321": "acc-ind",
                    "123": "x",
                    "12345": "y",
                }
            )
        )
        mapping, ignored = load_account_map(path)
        assert mapping == {"4321": "acc-ind"}
        assert set(ignored) == {"_comment", "LAST4_ROTH", "123", "12345"}

    def test_missing_file_explains_the_format(self, tmp_path):
        with pytest.raises(ValueError, match="last 4 digits"):
            load_account_map(tmp_path / "nope.json")


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _h(holding_id, ticker, qty, manual=True, user_cost=None, cost=None):
    return {
        "holding_id": holding_id,
        "ticker": ticker,
        "quantity": qty,
        "is_manual": manual,
        "user_cost_basis": user_cost,
        "cost_basis": cost,
        "security_type": "etf",
        "security_id": f"s-{ticker}",
    }


def _p(ticker, qty, total=None, lots=1):
    return {
        "ticker": ticker,
        "quantity": qty,
        "cost_basis_total": total,
        "cost_basis_per_share": None if total is None else total / qty,
        "lots": lots,
    }


class TestPlanAccount:
    def test_every_action(self):
        plan = plan_account(
            positions=[
                _p("VTI", 12.0, 300.0),  # qty changed -> update
                _p("AAPL", 5.0, 150.0),  # no user cost yet -> update (cost)
                _p("MSFT", 3.0, 200.0),  # same -> unchanged
                _p("NVDA", 1.0, 10.0),  # not in Monarch -> create
                _p("VOO", 2.0, 500.0),  # Plaid holding -> skipped
            ],
            skipped_tickers=["SPAXX"],
            holdings=[
                _h("h1", "VTI", 10.0, user_cost=300.0),
                _h("h2", "AAPL", 5.0, cost=354.0),
                _h("h3", "MSFT", 3.0, user_cost=200.001),
                _h("h4", "VOO", 1.0, manual=False),
                _h("h5", "OLD", 7.0),  # manual, gone -> delete
                _h("h6", "IAU", 4.0, manual=False),  # Plaid, gone -> skipped
                _h("h7", "SPAXX", 100.0),  # manual cash row -> kept
            ],
        )
        by = {(r["ticker"], r["action"]) for r in plan}
        assert ("VTI", "update") in by
        assert ("AAPL", "update") in by
        assert ("MSFT", "unchanged") in by
        assert ("NVDA", "create") in by
        assert ("VOO", "skipped") in by
        assert ("OLD", "delete") in by
        assert ("IAU", "skipped") in by
        assert ("SPAXX", "skipped") in by
        vti = next(r for r in plan if r["ticker"] == "VTI")
        assert vti["changes"] == ["quantity"]
        aapl = next(r for r in plan if r["ticker"] == "AAPL")
        assert aapl["changes"] == ["cost_basis"]

    def test_never_deletes_or_updates_a_plaid_holding(self):
        plan = plan_account(
            positions=[_p("VOO", 5.0, 1.0)],
            skipped_tickers=[],
            holdings=[
                _h("p1", "VOO", 1.0, manual=False),
                _h("p2", "BND", 9.0, manual=False),
            ],
        )
        assert {r["action"] for r in plan} == {"skipped"}

    def test_ticker_punctuation_matches(self):
        plan = plan_account([_p("BRKB", 10.0)], [], [_h("h1", "BRK.B", 10.0)])
        assert [r["action"] for r in plan] == ["unchanged"]

    def test_two_manual_holdings_of_one_ticker_are_left_alone(self):
        plan = plan_account(
            [_p("VTI", 1.0)], [], [_h("a", "VTI", 1.0), _h("b", "VTI", 2.0)]
        )
        assert [r["action"] for r in plan] == ["skipped"]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


class TestSearchSecurities:
    async def test_returns_compact_rows(self, fake):
        out = json.loads(await search_securities(query="VTI"))
        assert [s["ticker"] for s in out["securities"]] == ["VTI", "VTIAX"]
        assert out["securities"][0] == {
            "security_id": "s-vti",
            "ticker": "VTI",
            "name": "Vanguard Total Stock",
            "type": "etf",
            "current_price": 361.08,
        }
        assert fake.calls[0]["variables"] == {
            "search": "VTI",
            "limit": 10,
            "orderByPopularity": True,
        }


class TestCreateManualHolding:
    async def test_requires_exactly_one_of_ticker_or_security_id(self, fake):
        none = json.loads(await create_manual_holding(account_id="acc-ind", quantity=1))
        both = json.loads(
            await create_manual_holding(
                account_id="acc-ind", quantity=1, ticker="VTI", security_id="s-vti"
            )
        )
        assert none["error"] and "exactly one" in none["message"]
        assert both["error"] and "exactly one" in both["message"]
        assert fake.calls == []

    async def test_ambiguous_ticker_is_refused(self, fake):
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind", quantity=1, ticker="DUP", dry_run=False
            )
        )
        assert out["refused"] is True and "security_id" in out["message"]
        assert {c["security_id"] for c in out["candidates"]} == {"s-dup1", "s-dup2"}
        assert fake.write_ops() == []

    async def test_placeholder_loses_to_the_priced_class_share(self, fake):
        out = json.loads(
            await create_manual_holding(account_id="acc-ind", quantity=1, ticker="BRKB")
        )
        assert out["security"]["security_id"] == "s-brkb"
        assert out["security"]["ticker"] == "BRK.B"

    async def test_ambiguous_ticker_already_held_points_to_the_holding(self, fake):
        # Two Berkshire B records; the account already holds one of them.
        brk_dash = {
            "id": "s-brk-dash",
            "ticker": "BRK-B",
            "name": "Berkshire Hathaway Inc.",
            "type": "equity",
            "currentPrice": 574.12,
        }
        with patch.dict(SECURITIES, {"s-brk-dash": brk_dash}):
            fake.holdings["acc-ind"].append(
                {
                    "id": "h-brk",
                    "security_id": "s-brkb",
                    "isManual": True,
                    "quantity": 10.0,
                    "userCostBasis": 2970.82,
                }
            )
            out = json.loads(
                await create_manual_holding(
                    account_id="acc-ind", quantity=10, ticker="BRKB", dry_run=False
                )
            )
        assert out["refused"] is True and "already holds" in out["message"]
        assert "BRK.B" in out["message"]
        assert out["existing_holdings_of_security"][0]["holding_id"] == "h-brk"
        assert fake.write_ops() == []

    async def test_only_a_placeholder_match_is_refused(self, fake):
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind", quantity=1, ticker="ZZPH", dry_run=False
            )
        )
        assert out["refused"] is True and "placeholder" in out["message"]
        assert fake.write_ops() == []

    async def test_prefix_only_match_is_refused(self, fake):
        # "VTIA" prefix-matches VTIAX but is not its ticker.
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind", quantity=1, ticker="VTIA", dry_run=False
            )
        )
        assert out["refused"] is True
        assert fake.write_ops() == []

    async def test_dry_run_sends_no_mutation(self, fake):
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind",
                quantity=3,
                ticker="NVDA",
                cost_basis_per_share=12.34,
            )
        )
        assert out["dry_run"] is True
        assert out["security"]["security_id"] == "s-nvda"
        assert [s["operation"] for s in out["would_send"]] == [
            "Common_CreateManualHolding",
            "Common_UpdateHolding",
        ]
        assert fake.write_ops() == []

    async def test_refuses_when_the_security_is_already_held(self, fake):
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind", quantity=1, ticker="VTI", dry_run=False
            )
        )
        assert out["refused"] is True and "update_holding" in out["message"]
        assert out["existing_holdings_of_security"][0]["holding_id"] == "h-vti"
        assert fake.write_ops() == []

    async def test_live_creates_then_sets_cost_and_verifies(self, fake):
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind",
                quantity=3,
                ticker="NVDA",
                cost_basis_per_share=12.34,
                dry_run=False,
            )
        )
        assert out["success"] is True and out["verified"] is True
        assert out["sent"] == [
            {
                "operation": "Common_CreateManualHolding",
                "variables": {
                    "input": {
                        "accountId": "acc-ind",
                        "securityId": "s-nvda",
                        "quantity": 3,
                        "userPrice": None,
                    }
                },
            },
            {
                "operation": "Common_UpdateHolding",
                "variables": {
                    "input": {
                        "id": out["holding_id"],
                        "quantity": 3,
                        "userCostBasis": 37.02,  # 3 x 12.34: Monarch wants the total
                        "securityType": "equity",
                    }
                },
            },
        ]
        assert out["result"]["cost_basis_per_share"] == pytest.approx(12.34)
        assert out["result"]["cost_basis_total"] == 37.02
        # Verified against Monarch's own aggregate total, not an echo.
        assert out["result"]["monarch_basis"] == 37.02

    async def test_verification_reads_monarchs_basis_not_an_echo(self, fake):
        # If Monarch stored something other than the total sent, the
        # aggregate basis disagrees and the write is reported unverified.
        original = fake.gql_call

        async def skewed(operation, graphql_query, variables=None):
            result = await original(operation, graphql_query, variables)
            if operation == "Web_GetHoldings":
                for edge in result["portfolio"]["aggregateHoldings"]["edges"]:
                    edge["node"]["basis"] = 1.0
            return result

        fake.gql_call = skewed
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind",
                quantity=3,
                ticker="NVDA",
                cost_basis_per_share=12.34,
                dry_run=False,
            )
        )
        assert out["verified"] is False and out["success"] is False

    async def test_rejection_reports_what_was_sent(self, fake):
        fake.reject["Common_CreateManualHolding"] = {"message": "nope", "code": "X"}
        out = json.loads(
            await create_manual_holding(
                account_id="acc-ind", quantity=3, ticker="NVDA", dry_run=False
            )
        )
        assert out["success"] is False
        assert out["operation"] == "Common_CreateManualHolding"
        assert out["errors"]["message"] == "nope"

    async def test_unknown_account(self, fake):
        out = json.loads(
            await create_manual_holding(account_id="nope", quantity=1, ticker="VTI")
        )
        assert out["success"] is False
        assert fake.write_ops() == []


class TestUpdateHolding:
    async def test_refuses_a_plaid_holding(self, fake):
        out = json.loads(
            await update_holding(holding_id="h-voo-plaid", quantity=5, dry_run=False)
        )
        assert out["refused"] is True and "isManual" in out["message"]
        assert fake.write_ops() == []
        assert fake.holdings["acc-synced"][0]["quantity"] == 1.0

    async def test_dry_run_resends_the_unchanged_cost(self, fake):
        out = json.loads(await update_holding(holding_id="h-vti", quantity=12))
        assert out["dry_run"] is True
        assert out["would_send"][0]["variables"] == {
            "input": {
                "id": "h-vti",
                "quantity": 12,
                "userCostBasis": 300.0,
                "securityType": "etf",
            }
        }
        assert fake.write_ops() == []

    async def test_live_updates_cost_keeps_quantity_and_verifies(self, fake):
        out = json.loads(
            await update_holding(
                holding_id="h-vti",
                cost_basis_per_share=15.67,
                account_id="acc-ind",
                dry_run=False,
            )
        )
        assert out["success"] is True and out["verified"] is True
        assert out["sent"][0]["variables"]["input"] == {
            "id": "h-vti",
            "quantity": 10.0,
            "userCostBasis": 156.7,  # 10 x 15.67
            "securityType": "etf",
        }
        assert out["result"]["quantity"] == 10.0
        assert out["result"]["cost_basis_per_share"] == pytest.approx(15.67)

    async def test_needs_a_change_and_a_positive_quantity(self, fake):
        empty = json.loads(await update_holding(holding_id="h-vti"))
        zero = json.loads(await update_holding(holding_id="h-vti", quantity=0))
        assert empty["error"] and zero["error"]
        assert "delete_manual_holding" in zero["message"]

    async def test_unknown_holding(self, fake):
        out = json.loads(await update_holding(holding_id="nope", quantity=1))
        assert out["success"] is False


class TestDeleteManualHolding:
    async def test_refuses_a_plaid_holding(self, fake):
        out = json.loads(
            await delete_manual_holding(holding_id="h-voo-plaid", dry_run=False)
        )
        assert out["refused"] is True
        assert fake.write_ops() == []
        assert len(fake.holdings["acc-synced"]) == 1

    async def test_dry_run_sends_no_mutation(self, fake):
        out = json.loads(await delete_manual_holding(holding_id="h-aapl"))
        assert out["dry_run"] is True
        assert out["would_send"] == [
            {"operation": "Common_DeleteHolding", "variables": {"id": "h-aapl"}}
        ]
        assert fake.write_ops() == []

    async def test_live_deletes_and_verifies(self, fake):
        out = json.loads(
            await delete_manual_holding(holding_id="h-aapl", dry_run=False)
        )
        assert out["success"] is True and out["verified"] is True
        assert out["sent"] == [
            {"operation": "Common_DeleteHolding", "variables": {"id": "h-aapl"}}
        ]
        assert all(h["id"] != "h-aapl" for h in fake.holdings["acc-ind"])


class TestSyncFromFidelityCsv:
    @pytest.fixture
    def files(self, tmp_path, monkeypatch):
        csv_path = tmp_path / "Portfolio_Positions.csv"
        csv_path.write_text(CSV_TEXT, encoding="utf-8")
        map_path = tmp_path / "fidelity_accounts.json"
        # 8765 is deliberately unmapped.
        map_path.write_text(json.dumps({"4321": "acc-ind", "LAST4_ROTH": "acc-x"}))
        monkeypatch.setattr(hd, "ACCOUNT_MAP_PATH", map_path)
        return csv_path

    async def test_dry_run_plans_without_writing(self, fake, files):
        out = json.loads(await sync_holdings_from_fidelity_csv(csv_path=str(files)))
        assert out["dry_run"] is True
        assert fake.write_ops() == []
        (acct,) = out["accounts"]
        assert acct["last4"] == "4321"
        actions = {(r.get("ticker"), r["action"]) for r in acct["plan"]}
        assert ("NVDA", "create") in actions
        assert ("BRKB", "create") in actions  # resolved to BRK.B
        assert ("VTI", "delete") in actions  # manual and absent from the CSV
        assert ("AAPL", "delete") in actions
        assert ("SPAXX", "skipped") in actions
        assert ("Pending Activity", "skipped") in actions
        nvda = next(r for r in acct["plan"] if r.get("ticker") == "NVDA")
        assert nvda["quantity"] == pytest.approx(52.825) and nvda["lots"] == 2
        assert nvda["security_id"] == "s-nvda"
        brkb = next(r for r in acct["plan"] if r.get("ticker") == "BRKB")
        assert brkb["security_id"] == "s-brkb"
        # CSV value includes the cash rows; the gap is against displayBalance.
        expected_total = round(7932.60 + 125.85 + 5741.20 + 230.78 + 10.0 - 5.0, 2)
        assert acct["csv_total_value"] == expected_total
        assert acct["monarch_balance"] == 10000.0
        assert acct["gap_percent"] == round(
            (10000.0 - expected_total) / expected_total * 100, 2
        )
        assert out["skipped_accounts"] == [
            {
                "last4": "8765",
                "csv_account_name": "Risky",
                "rows": 1,
                "reason": "no mapping in the account map",
            }
        ]
        assert out["ignored_map_keys"] == ["LAST4_ROTH"]
        assert "11114321" not in json.dumps(out)

    async def test_live_run_executes_and_verifies(self, fake, files):
        out = json.loads(
            await sync_holdings_from_fidelity_csv(csv_path=str(files), dry_run=False)
        )
        (acct,) = out["accounts"]
        assert out["success"] is True and acct["all_verified"] is True
        writes = [r for r in acct["plan"] if r["action"] in ("create", "delete")]
        assert writes and all(r["verified"] for r in writes)
        assert all(r["sent"] for r in writes)
        tickers = {
            SECURITIES[h["security_id"]]["ticker"]: h for h in fake.holdings["acc-ind"]
        }
        assert set(tickers) == {"NVDA", "BRK.B"}
        assert tickers["NVDA"]["quantity"] == pytest.approx(52.825)
        # The CSV's merged total is sent as is.
        assert tickers["NVDA"]["userCostBasis"] == pytest.approx(832.35 + 167.84)
        # BRKB had no cost in the CSV: created without a cost update.
        assert "userCostBasis" not in tickers["BRK.B"]

    async def test_plaid_holding_in_a_mapped_account_is_never_touched(
        self, fake, tmp_path, monkeypatch
    ):
        csv_path = tmp_path / "p.csv"
        csv_path.write_text(
            "Account number,Account name,Symbol,Description,Quantity,"
            "Current value,Cost basis total,Average cost basis\n"
            "Z00004444,Synced,VOO,VANGUARD,9,$6000.00,$4000.00,$444.44\n"
        )
        map_path = tmp_path / "m.json"
        map_path.write_text(json.dumps({"4444": "acc-synced"}))
        monkeypatch.setattr(hd, "ACCOUNT_MAP_PATH", map_path)
        out = json.loads(
            await sync_holdings_from_fidelity_csv(csv_path=str(csv_path), dry_run=False)
        )
        assert fake.write_ops() == []
        (acct,) = out["accounts"]
        assert [r["action"] for r in acct["plan"]] == ["skipped"]
        assert fake.holdings["acc-synced"][0]["quantity"] == 1.0

    async def test_live_update_resends_existing_cost_when_csv_has_none(
        self, fake, tmp_path, monkeypatch
    ):
        csv_path = tmp_path / "p.csv"
        csv_path.write_text(
            "Account number,Account name,Symbol,Description,Quantity,"
            "Current value,Cost basis total,Average cost basis\n"
            "Z00004321,Ind,VTI,VANGUARD,11,$4000.00,--,--\n"
            "Z00004321,Ind,AAPL,APPLE,5,$1770.00,--,--\n"
        )
        map_path = tmp_path / "m.json"
        map_path.write_text(json.dumps({"4321": "acc-ind"}))
        monkeypatch.setattr(hd, "ACCOUNT_MAP_PATH", map_path)
        out = json.loads(
            await sync_holdings_from_fidelity_csv(csv_path=str(csv_path), dry_run=False)
        )
        (acct,) = out["accounts"]
        vti = next(r for r in acct["plan"] if r["ticker"] == "VTI")
        assert vti["action"] == "update" and vti["verified"] is True
        assert vti["sent"][0]["variables"]["input"]["userCostBasis"] == 300.0
        aapl = next(r for r in acct["plan"] if r["ticker"] == "AAPL")
        assert aapl["action"] == "unchanged"


class TestGating:
    def test_write_tools_are_hidden_in_read_only_mode(self):
        assert {
            "create_manual_holding",
            "update_holding",
            "delete_manual_holding",
            "sync_holdings_from_fidelity_csv",
        } <= read_only.MUTATING_TOOLS
        assert "search_securities" not in read_only.MUTATING_TOOLS
