"""Manual investment holdings: search securities, create, update, delete, and
sync an account's holdings from a Fidelity positions CSV.

The library reads holdings but has no holding mutations, so these tools send
the web client's own GraphQL documents through ``gql_call`` (captured from
app.monarch.com on 2026-11-30):

- ``SecuritySearch`` finds securities by ticker or name prefix, ranked by
  popularity.
- ``Common_CreateManualHolding`` takes ``{accountId, securityId, quantity,
  userPrice}``. It has no cost basis field.
- ``Common_UpdateHolding`` takes ``{id, quantity, userCostBasis,
  securityType}``. The web client sends all four on every edit, so these
  tools read the holding first and resend the values they are not changing.
- ``Common_DeleteHolding`` takes ``{id}``.
- ``Web_GetHoldings`` (the read the web client fires after every write) is
  used to look holdings up before a write and to verify the result after it.

``userCostBasis`` is the position's TOTAL cost, not a per-share figure.
Confirmed live on 2026-11-30: after sending ``userCostBasis: 351.385`` for
0.426 shares, the aggregate's ``basis`` read back as 351.385, and a holding
synced from the institution shows ``basis`` = quantity x cost per share. The
tools therefore take a cost per share, send ``quantity x cost per share``,
and report per share as total / quantity. Verification compares Monarch's
own ``basis`` total, not an echo of the value sent.

Only manual holdings are ever modified. Holdings that arrive through an
institution sync (``isManual`` false) are refused by every write path here.
"""

import asyncio
import csv
import io
import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gql import gql

from monarch_mcp_server.app import mcp
from monarch_mcp_server.client import get_monarch_client
from monarch_mcp_server.helpers import (
    json_error,
    json_rejected,
    json_success,
    payload_errors,
)

logger = logging.getLogger(__name__)

ACCOUNT_MAP_PATH = Path("~/.monarch-mcp-server/fidelity_accounts.json").expanduser()
SEARCH_LIMIT = 10
MAX_CSV_BYTES = 5 * 1024 * 1024
# Fidelity reports quantities to 3 decimals; Monarch stores floats.
QTY_TOLERANCE = 1e-6
# Total cost basis is compared to the cent.
COST_TOLERANCE = 0.01

# ---------------------------------------------------------------------------
# GraphQL constants (operation names and shapes match the web client)
# ---------------------------------------------------------------------------

SECURITY_SEARCH_QUERY = gql("""
query SecuritySearch($search: String!, $limit: Int, $orderByPopularity: Boolean) {
  securities(
    search: $search
    limit: $limit
    orderByPopularity: $orderByPopularity
  ) {
    id
    name
    type
    ticker
    typeDisplay
    currentPrice
    closingPrice
    __typename
  }
}
""")

SECURITY_DETAILS_QUERY = gql("""
query GetHoldingDetailsFormSecurityDetails($id: ID!) {
  security(id: $id) {
    id
    name
    ticker
    type
    closingPrice
    currentPrice
    __typename
  }
}
""")

ACCOUNT_HOLDINGS_QUERY = gql("""
query Web_GetHoldings($input: PortfolioInput) {
  portfolio(input: $input) {
    aggregateHoldings {
      edges {
        node {
          id
          quantity
          costBasis
          basis
          totalValue
          holdings {
            id
            type
            name
            ticker
            closingPrice
            isManual
            userPrice
            costBasis
            userCostBasis
            quantity
            __typename
          }
          security {
            id
            name
            type
            ticker
            currentPrice
            closingPrice
            __typename
          }
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}
""")

_PAYLOAD_ERROR_FIELDS = """
fragment PayloadErrorFields on PayloadError {
  fieldErrors {
    field
    messages
    __typename
  }
  message
  code
  __typename
}
"""

CREATE_MANUAL_HOLDING_MUTATION = gql("""
mutation Common_CreateManualHolding($input: CreateManualHoldingInput!) {
  createManualHolding(input: $input) {
    holding {
      id
      ticker
      __typename
    }
    errors {
      ...PayloadErrorFields
      __typename
    }
    __typename
  }
}
""" + _PAYLOAD_ERROR_FIELDS)

UPDATE_HOLDING_MUTATION = gql("""
mutation Common_UpdateHolding($input: UpdateHoldingInput!) {
  updateHolding(input: $input) {
    errors {
      ...PayloadErrorFields
      __typename
    }
    holding {
      id
      userPrice
      userPriceUpdatedAt
      __typename
    }
    __typename
  }
}
""" + _PAYLOAD_ERROR_FIELDS)

DELETE_HOLDING_MUTATION = gql("""
mutation Common_DeleteHolding($id: ID!) {
  deleteHolding(id: $id) {
    deleted
    errors {
      ...PayloadErrorFields
      __typename
    }
    __typename
  }
}
""" + _PAYLOAD_ERROR_FIELDS)

# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

_NULLS = {"", "--", "n/a", "na", "none", "null"}


def parse_number(value: Any) -> Optional[float]:
    """Parse a Fidelity CSV cell such as "$1,234.56", "+$1.20", "(5.00)" or "--".

    Returns None for blanks and placeholders, so a missing value is never
    mistaken for zero.
    """
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _NULLS:
        return None
    negative = text.startswith("(") and text.endswith(")")
    text = re.sub(r"[\s$,+()%]", "", text)
    if text.lower() in _NULLS:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def normalize_ticker(ticker: Optional[str]) -> str:
    """Compare tickers ignoring case, Fidelity's ``**`` cash marker and
    punctuation, so Fidelity's ``BRKB`` matches Monarch's ``BRK.B``."""
    return re.sub(r"[^A-Z0-9]", "", (ticker or "").upper())


def _round_cost(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 4)


# ---------------------------------------------------------------------------
# Fidelity CSV parsing
# ---------------------------------------------------------------------------

# Header names vary in case between exports ("Account Number" vs "Account
# number"), so columns are looked up by their lower-cased, space-collapsed name.
_COLUMNS = {
    "account_number": "account number",
    "account_name": "account name",
    "symbol": "symbol",
    "description": "description",
    "quantity": "quantity",
    "last_price": "last price",
    "current_value": "current value",
    "cost_basis_total": "cost basis total",
    "average_cost_basis": "average cost basis",
}
_CASH_DESCRIPTION = re.compile(r"money market|deposit sweep|cash reserves", re.I)


def _norm_header(name: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


_ACCOUNT_NUMBER = re.compile(r"[A-Za-z]{0,3}\d{4,}")


def _last4(account_number: str) -> Optional[str]:
    """Last four digits of something shaped like an account number, else None.

    The shape check matters: the footer line "Date downloaded Nov-30-2026 at
    7:25 p.m ET" also contains four digits.
    """
    text = (account_number or "").strip()
    return text[-4:] if _ACCOUNT_NUMBER.fullmatch(text) else None


def parse_fidelity_csv(text: str) -> List[Dict[str, Any]]:
    """Parse Fidelity's Portfolio > Positions > Download CSV.

    Each returned row carries ``last4`` (never the full account number), the
    parsed numbers, and ``skip_reason`` when the row should not become a
    holding: core cash and money market positions, pending activity, and rows
    with no quantity. Footer disclaimers, blank lines and a BOM are dropped.
    """
    text = text.lstrip("﻿")
    lines = text.splitlines()
    header_at = next(
        (
            i
            for i, line in enumerate(lines)
            if "symbol" in line.lower() and "quantity" in line.lower()
        ),
        None,
    )
    if header_at is None:
        raise ValueError(
            "This does not look like a Fidelity positions CSV: no header row "
            "with Symbol and Quantity columns"
        )
    reader = csv.reader(io.StringIO("\n".join(lines[header_at:])))
    header = [_norm_header(h) for h in next(reader)]
    index = {h: i for i, h in enumerate(header) if h}
    missing = [
        col
        for key, col in _COLUMNS.items()
        if key in ("account_number", "symbol", "quantity") and col not in index
    ]
    if missing:
        raise ValueError(f"CSV is missing required columns: {', '.join(missing)}")

    def cell(record: List[str], key: str) -> str:
        i = index.get(_COLUMNS[key])
        return record[i].strip() if i is not None and i < len(record) else ""

    rows: List[Dict[str, Any]] = []
    symbol_at = index[_COLUMNS["symbol"]]
    for record in reader:
        if len(record) <= symbol_at or not any(field.strip() for field in record):
            continue
        last4 = _last4(cell(record, "account_number"))
        if last4 is None:
            # Footer lines ("The data and information in this spreadsheet...",
            # "Date downloaded ...") have no account number.
            continue
        symbol = cell(record, "symbol")
        description = cell(record, "description")
        quantity = parse_number(cell(record, "quantity"))
        row: Dict[str, Any] = {
            "last4": last4,
            "account_name": cell(record, "account_name"),
            "symbol": symbol.rstrip("*").strip(),
            "description": description,
            "quantity": quantity,
            "last_price": parse_number(cell(record, "last_price")),
            "current_value": parse_number(cell(record, "current_value")),
            "cost_basis_total": parse_number(cell(record, "cost_basis_total")),
            "average_cost_basis": parse_number(cell(record, "average_cost_basis")),
            "skip_reason": None,
        }
        if "pending activity" in f"{symbol} {description}".lower():
            row["skip_reason"] = "pending activity"
        elif symbol.endswith("**") or _CASH_DESCRIPTION.search(description):
            row["skip_reason"] = "core cash / money market (already in the balance)"
        elif not symbol:
            row["skip_reason"] = "no symbol"
        elif quantity is None or quantity <= 0:
            row["skip_reason"] = "no quantity"
        rows.append(row)
    return rows


def merge_positions(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge one account's holdable rows by ticker.

    The same ticker can sit in several Fidelity baskets. Quantities and cost
    basis totals are summed and the per-share cost is derived from the sums.
    If any lot has no usable cost, the merged cost is unknown (None) rather
    than a misleading partial figure.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if row["skip_reason"]:
            continue
        key = normalize_ticker(row["symbol"])
        total = row["cost_basis_total"]
        if total is None and row["average_cost_basis"] is not None:
            total = row["average_cost_basis"] * row["quantity"]
        entry = merged.setdefault(
            key,
            {
                "ticker": row["symbol"],
                "quantity": 0.0,
                "cost_basis_total": 0.0,
                "current_value": 0.0,
                "lots": 0,
            },
        )
        entry["quantity"] += row["quantity"]
        entry["lots"] += 1
        if entry["cost_basis_total"] is not None:
            entry["cost_basis_total"] = (
                None if total is None else entry["cost_basis_total"] + total
            )
        entry["current_value"] += row["current_value"] or 0.0
    for entry in merged.values():
        entry["quantity"] = round(entry["quantity"], 6)
        total = entry["cost_basis_total"]
        if total is not None:
            entry["cost_basis_total"] = total = round(total, 2)
        entry["cost_basis_per_share"] = (
            _round_cost(total / entry["quantity"])
            if total is not None and entry["quantity"]
            else None
        )
    return list(merged.values())


def load_account_map(path: Path) -> Tuple[Dict[str, str], List[str]]:
    """Read the ``{"last4": "<monarch account id>"}`` map.

    Keys that are not exactly four digits (comments, unfilled placeholders)
    are ignored and reported back, so a placeholder can never match a real
    account by accident.
    """
    if not path.is_file():
        raise ValueError(
            f"Account map {path} not found. Create it as "
            '{"<last 4 digits>": "<Monarch account id>"}; see '
            "fidelity_accounts.example.json next to it."
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a JSON object of last4 -> account id")
    mapping: Dict[str, str] = {}
    ignored: List[str] = []
    for key, value in data.items():
        if re.fullmatch(r"\d{4}", str(key)) and isinstance(value, (str, int)):
            mapping[str(key)] = str(value)
        else:
            ignored.append(str(key))
    return mapping, ignored


# ---------------------------------------------------------------------------
# Monarch reads
# ---------------------------------------------------------------------------


async def fetch_account_holdings(client: Any, account_id: str) -> List[Dict[str, Any]]:
    """Every holding in one account, flattened out of the aggregate nodes."""
    today = date.today().isoformat()
    result = await client.gql_call(
        operation="Web_GetHoldings",
        graphql_query=ACCOUNT_HOLDINGS_QUERY,
        variables={
            "input": {
                "accountIds": [str(account_id)],
                "includeHiddenHoldings": True,
                "startDate": today,
                "endDate": today,
            }
        },
    )
    edges = ((result.get("portfolio") or {}).get("aggregateHoldings") or {}).get(
        "edges"
    ) or []
    holdings: List[Dict[str, Any]] = []
    for edge in edges:
        node = edge.get("node") or {}
        security = node.get("security") or {}
        node_holdings = node.get("holdings") or []
        # The aggregate's ``basis`` is a total for the whole position. It is
        # only attributable to one holding when the node has just one.
        node_basis = node.get("basis") if len(node_holdings) == 1 else None
        for h in node_holdings:
            holdings.append(
                {
                    "holding_id": h.get("id"),
                    "account_id": str(account_id),
                    "ticker": h.get("ticker") or security.get("ticker"),
                    "name": h.get("name") or security.get("name"),
                    "is_manual": bool(h.get("isManual")),
                    "quantity": h.get("quantity"),
                    "cost_basis": h.get("costBasis"),
                    "user_cost_basis": h.get("userCostBasis"),
                    "security_id": security.get("id"),
                    "security_type": security.get("type") or h.get("type"),
                    "current_price": security.get("currentPrice"),
                    "total_basis": node_basis,
                }
            )
    return holdings


def _effective_total(holding: Dict[str, Any]) -> Optional[float]:
    """Total cost basis Monarch uses: the user's override, else its default."""
    value = holding.get("user_cost_basis")
    if value is None:
        value = holding.get("cost_basis")
    return None if value is None else float(value)


def _per_share(total: Optional[float], quantity: Optional[float]) -> Optional[float]:
    if total is None or not quantity:
        return None
    return _round_cost(total / quantity)


def total_from_per_share(quantity: float, per_share: float) -> float:
    """What ``userCostBasis`` must carry for a given cost per share."""
    return round(quantity * per_share, 2)


async def _accounts_by_id(client: Any) -> Dict[str, Dict[str, Any]]:
    accounts = await client.get_accounts()
    return {str(a.get("id")): a for a in (accounts or {}).get("accounts") or []}


async def find_holding(
    client: Any, holding_id: str, account_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Look a holding up by id.

    With ``account_id`` only that account is read. Without it, every account
    that holds investments is read (the web client has no single-holding
    query that was captured).
    """
    if account_id:
        account_ids = [str(account_id)]
    else:
        accounts = await _accounts_by_id(client)
        account_ids = [
            aid
            for aid, a in accounts.items()
            if (a.get("holdingsCount") or 0) > 0
            or (a.get("type") or {}).get("name") == "brokerage"
        ]
    results = await asyncio.gather(
        *(fetch_account_holdings(client, aid) for aid in account_ids)
    )
    for holdings in results:
        for h in holdings:
            if str(h["holding_id"]) == str(holding_id):
                return h
    return None


async def search_security_rows(
    client: Any, query: str, limit: int = SEARCH_LIMIT
) -> List[Dict[str, Any]]:
    result = await client.gql_call(
        operation="SecuritySearch",
        graphql_query=SECURITY_SEARCH_QUERY,
        variables={"search": query, "limit": limit, "orderByPopularity": True},
    )
    return [
        {
            "security_id": s.get("id"),
            "ticker": s.get("ticker"),
            "name": s.get("name"),
            "type": s.get("type"),
            "current_price": s.get("currentPrice"),
        }
        for s in result.get("securities") or []
    ]


class SecurityResolutionError(ValueError):
    """A ticker had no exact match, or more than one."""

    def __init__(self, message: str, candidates: List[Dict[str, Any]]) -> None:
        super().__init__(message)
        self.candidates = candidates


def _is_placeholder(row: Dict[str, Any]) -> bool:
    return row.get("current_price") is None or bool(
        re.match(r"cusip\b", (row.get("name") or "").strip(), re.I)
    )


async def resolve_ticker(client: Any, ticker: str) -> Dict[str, Any]:
    """Resolve a ticker to exactly one security, or raise.

    Search is a popularity-ranked prefix match ("VTI" also returns VTIAX and
    VTIP), so only an exact ticker match counts, and two exact matches are
    refused rather than guessed between.

    Placeholder securities (no current price, or named after a CUSIP such as
    "Cusip 084670702000") lose to a priced match and are never chosen on
    their own, since a holding of one would be valued at $0.
    """
    wanted = normalize_ticker(ticker)
    rows = await search_security_rows(client, ticker)
    exact = [r for r in rows if normalize_ticker(r["ticker"]) == wanted]
    if all(_is_placeholder(r) for r in exact) and len(wanted) >= 3:
        # Fidelity writes class shares without the dot (BRKB for BRK.B), and
        # a prefix search for "BRKB" cannot reach "BRK.B": it finds at most a
        # placeholder whose ticker is literally "BRKB". Search the root too
        # and match ignoring punctuation.
        root, last = wanted[:-1], wanted[-1]
        seen = {r["security_id"] for r in exact}
        for variant in (f"{root}.{last}", f"{root}-{last}", root):
            more = await search_security_rows(client, variant)
            for r in more:
                if (
                    normalize_ticker(r["ticker"]) == wanted
                    and r["security_id"] not in seen
                ):
                    seen.add(r["security_id"])
                    exact.append(r)
            rows = rows + more
    priced = [r for r in exact if not _is_placeholder(r)]
    if len(priced) == 1:
        return priced[0]
    if not priced and exact:
        raise SecurityResolutionError(
            f"Ticker {ticker!r} only matches placeholder securities with no "
            "price; pass security_id if one of them is really right",
            exact,
        )
    if not exact:
        raise SecurityResolutionError(
            f"No security with ticker {ticker!r} found; pass security_id instead",
            rows,
        )
    exact = priced
    raise SecurityResolutionError(
        f"Ticker {ticker!r} matches {len(exact)} securities; pass security_id "
        "to choose one",
        exact,
    )


# ---------------------------------------------------------------------------
# Monarch writes. Each returns the (operation, variables) it sent so live runs
# can report exactly what went over the wire.
# ---------------------------------------------------------------------------


class HoldingWriteRejected(RuntimeError):
    def __init__(self, operation: str, errors: Dict[str, Any]) -> None:
        super().__init__(f"{operation} was rejected by Monarch")
        self.operation = operation
        self.errors = errors


def _sent(operation: str, variables: Dict[str, Any]) -> Dict[str, Any]:
    return {"operation": operation, "variables": variables}


def update_input(
    holding_id: str,
    quantity: float,
    user_cost_basis: Optional[float],
    security_type: Optional[str],
) -> Dict[str, Any]:
    return {
        "input": {
            "id": str(holding_id),
            "quantity": quantity,
            "userCostBasis": user_cost_basis,
            "securityType": security_type,
        }
    }


async def send_create(
    client: Any, account_id: str, security_id: str, quantity: float
) -> Tuple[str, Dict[str, Any]]:
    variables = {
        "input": {
            "accountId": str(account_id),
            "securityId": str(security_id),
            "quantity": quantity,
            "userPrice": None,
        }
    }
    result = await client.gql_call(
        operation="Common_CreateManualHolding",
        graphql_query=CREATE_MANUAL_HOLDING_MUTATION,
        variables=variables,
    )
    errors = payload_errors(result, "createManualHolding")
    if errors:
        raise HoldingWriteRejected("Common_CreateManualHolding", errors)
    holding = (result.get("createManualHolding") or {}).get("holding") or {}
    if not holding.get("id"):
        raise RuntimeError("Common_CreateManualHolding returned no holding id")
    return str(holding["id"]), _sent("Common_CreateManualHolding", variables)


async def send_update(client: Any, variables: Dict[str, Any]) -> Dict[str, Any]:
    result = await client.gql_call(
        operation="Common_UpdateHolding",
        graphql_query=UPDATE_HOLDING_MUTATION,
        variables=variables,
    )
    errors = payload_errors(result, "updateHolding")
    if errors:
        raise HoldingWriteRejected("Common_UpdateHolding", errors)
    return _sent("Common_UpdateHolding", variables)


async def send_delete(client: Any, holding_id: str) -> Dict[str, Any]:
    variables = {"id": str(holding_id)}
    result = await client.gql_call(
        operation="Common_DeleteHolding",
        graphql_query=DELETE_HOLDING_MUTATION,
        variables=variables,
    )
    errors = payload_errors(result, "deleteHolding")
    if errors:
        raise HoldingWriteRejected("Common_DeleteHolding", errors)
    if not (result.get("deleteHolding") or {}).get("deleted"):
        raise RuntimeError("Common_DeleteHolding did not report the holding deleted")
    return _sent("Common_DeleteHolding", variables)


def _holding_view(h: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if h is None:
        return None
    view: Dict[str, Any] = {
        "holding_id": h["holding_id"],
        "ticker": h["ticker"],
        "is_manual": h["is_manual"],
        "quantity": h["quantity"],
        "cost_basis_total": _effective_total(h),
        "cost_basis_per_share": _per_share(_effective_total(h), h["quantity"]),
    }
    if h.get("total_basis") is not None:
        # The aggregate's own total, read independently of userCostBasis.
        view["monarch_basis"] = h["total_basis"]
    return view


def _matches(
    h: Optional[Dict[str, Any]], quantity: float, total: Optional[float]
) -> bool:
    """Whether a re-read holding shows the quantity and total cost sent.

    The cost check uses the aggregate's ``basis`` when Monarch reports one
    for this holding, so a wrong interpretation of ``userCostBasis`` fails
    here instead of passing as an echo of the value that was sent.
    """
    if h is None or h.get("quantity") is None:
        return False
    if abs(h["quantity"] - quantity) > QTY_TOLERANCE:
        return False
    if total is None:
        return True
    actual = h.get("total_basis")
    if actual is None:
        actual = h.get("user_cost_basis")
    return actual is not None and abs(actual - total) <= COST_TOLERANCE


def _refuse_plaid(holding: Dict[str, Any], tool: str) -> Optional[str]:
    if holding["is_manual"]:
        return None
    return json_success(
        {
            "success": False,
            "refused": True,
            "tool": tool,
            "message": (
                f"Holding {holding['holding_id']} ({holding['ticker']}) comes from "
                "the institution sync (isManual is false). Only manual holdings "
                "can be changed here."
            ),
            "holding": _holding_view(holding),
        }
    )


def _rejection(tool: str, exc: HoldingWriteRejected, sent: List[Dict[str, Any]]) -> str:
    logger.warning(f"{tool}: {exc.operation} rejected: {exc.errors}")
    return json.dumps(
        {
            "success": False,
            "tool": tool,
            "operation": exc.operation,
            "errors": exc.errors,
            "sent": sent,
        },
        indent=2,
        default=str,
    )


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def search_securities(query: str, limit: int = SEARCH_LIMIT) -> str:
    """
    Search Monarch's securities by ticker or name.

    Monarch's search is a prefix match ranked by popularity, so "VTI" also
    returns VTIAX, VTIP and others. Use the security_id of the exact match
    with create_manual_holding.

    Args:
        query: Ticker or name prefix, e.g. "VTI".
        limit: Maximum results (default 10).

    Returns:
        securities: rows of security_id, ticker, name, type and current_price.

    Example:
        search_securities(query="VTI")
    """
    try:
        if not query.strip():
            raise ValueError("query must not be blank")
        if limit < 1:
            raise ValueError("limit must be at least 1")
        client = await get_monarch_client()
        rows = await search_security_rows(client, query.strip(), limit)
        return json_success({"query": query, "count": len(rows), "securities": rows})
    except Exception as e:
        return json_error("search_securities", e)


@mcp.tool()
async def create_manual_holding(
    account_id: str,
    quantity: float,
    ticker: Optional[str] = None,
    security_id: Optional[str] = None,
    cost_basis_per_share: Optional[float] = None,
    dry_run: bool = True,
) -> str:
    """
    Add a manual holding to an investment account. Dry run by default.

    Give exactly one of ticker or security_id. A ticker is resolved with
    search_securities and must match exactly one security; otherwise the
    call is refused and lists the candidates so you can pass security_id.

    Monarch's create takes no cost basis. When cost_basis_per_share is
    given, the holding is created and then updated with the total cost
    (quantity x cost_basis_per_share), since Monarch's userCostBasis is a
    total. Without it Monarch fills in a default.

    With dry_run=True (the default) nothing is written: the tool resolves the
    security and shows the request it would send. With dry_run=False it
    sends the writes, reports each operation and its variables, then
    re-reads the account to verify the holding landed.

    Args:
        account_id: Monarch account id (from get_accounts).
        quantity: Number of shares, greater than zero.
        ticker: Ticker to resolve, e.g. "VTI".
        security_id: Monarch security id (from search_securities).
        cost_basis_per_share: Optional cost per share. The tool sends
            quantity x this as the total Monarch stores.
        dry_run: Preview only (default True).

    Returns:
        The account, the resolved security, any existing holdings of that
        security in the account, and for live runs the operations sent and
        the verified holding.

    Example:
        create_manual_holding(account_id="123", quantity=10, ticker="VTI")
    """
    tool = "create_manual_holding"
    sent: List[Dict[str, Any]] = []
    try:
        if bool(ticker) == bool(security_id):
            raise ValueError("Provide exactly one of ticker or security_id")
        if quantity is None or quantity <= 0:
            raise ValueError("quantity must be greater than zero")
        if cost_basis_per_share is not None and cost_basis_per_share < 0:
            raise ValueError("cost_basis_per_share must not be negative")

        client = await get_monarch_client()
        accounts = await _accounts_by_id(client)
        account = accounts.get(str(account_id))
        if not account:
            return json_success(
                {"success": False, "message": f"No account found with ID {account_id}"}
            )

        if ticker:
            try:
                security = await resolve_ticker(client, ticker)
            except SecurityResolutionError as e:
                # If the account already holds one of the candidates (e.g.
                # BRK.B for Fidelity's "BRKB"), that is the useful answer.
                candidate_ids = {str(c["security_id"]) for c in e.candidates}
                held = [
                    h
                    for h in await fetch_account_holdings(client, account_id)
                    if str(h["security_id"]) in candidate_ids
                ]
                if len(held) == 1:
                    return json_success(
                        {
                            "success": False,
                            "refused": True,
                            "message": "The account already holds this security "
                            f"as {held[0]['ticker']}, and Monarch allows only one "
                            "holding per security per account. Use update_holding "
                            "on the existing holding instead.",
                            "existing_holdings_of_security": [_holding_view(held[0])],
                        }
                    )
                return json_success(
                    {
                        "success": False,
                        "refused": True,
                        "message": str(e),
                        "candidates": e.candidates,
                    }
                )
        else:
            result = await client.gql_call(
                operation="GetHoldingDetailsFormSecurityDetails",
                graphql_query=SECURITY_DETAILS_QUERY,
                variables={"id": str(security_id)},
            )
            s = result.get("security")
            if not s:
                return json_success(
                    {
                        "success": False,
                        "message": f"No security found with ID {security_id}",
                    }
                )
            security = {
                "security_id": s.get("id"),
                "ticker": s.get("ticker"),
                "name": s.get("name"),
                "type": s.get("type"),
                "current_price": s.get("currentPrice"),
            }

        existing = [
            h
            for h in await fetch_account_holdings(client, account_id)
            if str(h["security_id"]) == str(security["security_id"])
        ]
        cost_total = (
            None
            if cost_basis_per_share is None
            else total_from_per_share(quantity, cost_basis_per_share)
        )
        report: Dict[str, Any] = {
            "account_id": str(account_id),
            "account_name": account.get("displayName"),
            "security": security,
            "quantity": quantity,
            "cost_basis_per_share": cost_basis_per_share,
            "cost_basis_total": cost_total,
            "existing_holdings_of_security": [_holding_view(h) for h in existing],
        }
        if existing:
            # Monarch refuses this itself ("An account cannot have multiple
            # holdings of the same security"), so say so before sending.
            report.update(
                {
                    "success": False,
                    "refused": True,
                    "message": "The account already holds this security, and "
                    "Monarch allows only one holding per security per account. "
                    "Use update_holding on the existing holding instead.",
                }
            )
            return json_success(report)

        if dry_run:
            report["dry_run"] = True
            report["would_send"] = [
                _sent(
                    "Common_CreateManualHolding",
                    {
                        "input": {
                            "accountId": str(account_id),
                            "securityId": str(security["security_id"]),
                            "quantity": quantity,
                            "userPrice": None,
                        }
                    },
                )
            ]
            if cost_total is not None:
                report["would_send"].append(
                    _sent(
                        "Common_UpdateHolding",
                        update_input(
                            "<new holding id>",
                            quantity,
                            cost_total,
                            security["type"],
                        ),
                    )
                )
            return json_success(report)

        holding_id, create_sent = await send_create(
            client, account_id, security["security_id"], quantity
        )
        sent.append(create_sent)
        if cost_total is not None:
            sent.append(
                await send_update(
                    client,
                    update_input(holding_id, quantity, cost_total, security["type"]),
                )
            )
        after = await find_holding(client, holding_id, account_id)
        verified = _matches(after, quantity, cost_total)
        report.update(
            {
                "success": verified,
                "dry_run": False,
                "holding_id": holding_id,
                "sent": sent,
                "verified": verified,
                "result": _holding_view(after),
            }
        )
        return json_success(report)
    except HoldingWriteRejected as e:
        return _rejection(tool, e, sent)
    except Exception as e:
        return json_error(tool, e, {"sent": sent} if sent else None)


@mcp.tool()
async def update_holding(
    holding_id: str,
    quantity: Optional[float] = None,
    cost_basis_per_share: Optional[float] = None,
    account_id: Optional[str] = None,
    dry_run: bool = True,
) -> str:
    """
    Change a manual holding's quantity and/or cost basis. Dry run by default.

    Refuses holdings that come from the institution sync (isManual false);
    only manual holdings can be changed.

    Monarch's update always takes the quantity, the cost basis and the
    security type together, so the holding is read first and the value you
    are not changing is resent as it is. Monarch stores the cost basis as a
    total: cost_basis_per_share is sent as new quantity x cost per share.
    Changing only the quantity keeps the stored total (as Monarch's own
    editor does), so the cost per share changes with it; pass
    cost_basis_per_share as well to keep a per-share figure.

    Args:
        holding_id: Holding id (from get_account_holdings or the sync plan).
        quantity: New number of shares, greater than zero.
        cost_basis_per_share: New cost per share; sent as a total.
        account_id: Optional account holding it; skips scanning every
            investment account to find the holding.
        dry_run: Preview only (default True).

    Returns:
        The holding before, the requested values and, for live runs, the
        operation sent and the verified result.

    Example:
        update_holding(holding_id="123", quantity=12.5, dry_run=False)
    """
    tool = "update_holding"
    sent: List[Dict[str, Any]] = []
    try:
        if quantity is None and cost_basis_per_share is None:
            raise ValueError("Provide quantity and/or cost_basis_per_share")
        if quantity is not None and quantity <= 0:
            raise ValueError(
                "quantity must be greater than zero; use delete_manual_holding "
                "to remove a holding"
            )
        if cost_basis_per_share is not None and cost_basis_per_share < 0:
            raise ValueError("cost_basis_per_share must not be negative")

        client = await get_monarch_client()
        holding = await find_holding(client, holding_id, account_id)
        if holding is None:
            return json_success(
                {"success": False, "message": f"No holding found with ID {holding_id}"}
            )
        refused = _refuse_plaid(holding, tool)
        if refused:
            return refused

        new_quantity = holding["quantity"] if quantity is None else quantity
        new_total = (
            holding["user_cost_basis"]
            if cost_basis_per_share is None
            else total_from_per_share(new_quantity, cost_basis_per_share)
        )
        variables = update_input(
            holding["holding_id"], new_quantity, new_total, holding["security_type"]
        )
        report: Dict[str, Any] = {
            "holding_id": holding["holding_id"],
            "account_id": holding["account_id"],
            "before": _holding_view(holding),
            "requested": {
                "quantity": new_quantity,
                "cost_basis_total": new_total,
                "cost_basis_per_share": _per_share(new_total, new_quantity),
            },
        }
        if dry_run:
            report["dry_run"] = True
            report["would_send"] = [_sent("Common_UpdateHolding", variables)]
            return json_success(report)

        sent.append(await send_update(client, variables))
        after = await find_holding(client, holding["holding_id"], holding["account_id"])
        verified = _matches(after, new_quantity, new_total)
        report.update(
            {
                "success": verified,
                "dry_run": False,
                "sent": sent,
                "verified": verified,
                "result": _holding_view(after),
            }
        )
        return json_success(report)
    except HoldingWriteRejected as e:
        return _rejection(tool, e, sent)
    except Exception as e:
        return json_error(tool, e, {"sent": sent} if sent else None)


@mcp.tool()
async def delete_manual_holding(
    holding_id: str,
    account_id: Optional[str] = None,
    dry_run: bool = True,
) -> str:
    """
    Delete a manual holding. Dry run by default.

    Refuses holdings that come from the institution sync (isManual false).

    Args:
        holding_id: Holding id (from get_account_holdings or the sync plan).
        account_id: Optional account holding it; skips scanning every
            investment account to find the holding.
        dry_run: Preview only (default True).

    Returns:
        The holding that would be or was deleted and, for live runs, the
        operation sent and whether a re-read confirms it is gone.

    Example:
        delete_manual_holding(holding_id="123", dry_run=False)
    """
    tool = "delete_manual_holding"
    sent: List[Dict[str, Any]] = []
    try:
        client = await get_monarch_client()
        holding = await find_holding(client, holding_id, account_id)
        if holding is None:
            return json_success(
                {"success": False, "message": f"No holding found with ID {holding_id}"}
            )
        refused = _refuse_plaid(holding, tool)
        if refused:
            return refused

        report: Dict[str, Any] = {
            "holding_id": holding["holding_id"],
            "account_id": holding["account_id"],
            "holding": _holding_view(holding),
        }
        if dry_run:
            report["dry_run"] = True
            report["would_send"] = [
                _sent("Common_DeleteHolding", {"id": str(holding["holding_id"])})
            ]
            return json_success(report)

        sent.append(await send_delete(client, holding["holding_id"]))
        after = await find_holding(client, holding["holding_id"], holding["account_id"])
        report.update(
            {
                "success": after is None,
                "dry_run": False,
                "sent": sent,
                "verified": after is None,
            }
        )
        return json_success(report)
    except HoldingWriteRejected as e:
        return _rejection(tool, e, sent)
    except Exception as e:
        return json_error(tool, e, {"sent": sent} if sent else None)


# ---------------------------------------------------------------------------
# CSV sync
# ---------------------------------------------------------------------------


def _compact(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in row.items() if v is not None}


def plan_account(
    positions: List[Dict[str, Any]],
    skipped_tickers: List[str],
    holdings: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Diff merged CSV positions against an account's Monarch holdings.

    Pure: securities for creates are resolved by the caller. Rows have an
    ``action`` of create, update, delete, unchanged or skipped. Holdings from
    the institution sync are never planned for change, and only manual
    holdings are ever planned for deletion.
    """
    by_ticker: Dict[str, List[Dict[str, Any]]] = {}
    for h in holdings:
        by_ticker.setdefault(normalize_ticker(h["ticker"]), []).append(h)

    plan: List[Dict[str, Any]] = []
    in_csv = set()
    for pos in positions:
        key = normalize_ticker(pos["ticker"])
        in_csv.add(key)
        matches = by_ticker.get(key, [])
        plaid = [h for h in matches if not h["is_manual"]]
        manual = [h for h in matches if h["is_manual"]]
        base = {
            "ticker": pos["ticker"],
            "quantity": pos["quantity"],
            "cost_basis_total": pos["cost_basis_total"],
            "cost_basis_per_share": pos["cost_basis_per_share"],
            "lots": pos["lots"] if pos["lots"] > 1 else None,
        }
        if plaid:
            plan.append(
                {
                    **base,
                    "action": "skipped",
                    "holding_id": plaid[0]["holding_id"],
                    "current_quantity": plaid[0]["quantity"],
                    "reason": "synced from the institution (not manual); left alone",
                }
            )
        elif len(manual) > 1:
            plan.append(
                {
                    **base,
                    "action": "skipped",
                    "reason": f"{len(manual)} manual holdings of this ticker; "
                    "merge them by hand first",
                }
            )
        elif manual:
            h = manual[0]
            qty_changed = abs((h["quantity"] or 0) - pos["quantity"]) > QTY_TOLERANCE
            current_total = _effective_total(h)
            cost_changed = pos["cost_basis_total"] is not None and (
                h.get("user_cost_basis") is None
                or abs(h["user_cost_basis"] - pos["cost_basis_total"]) > COST_TOLERANCE
            )
            plan.append(
                {
                    **base,
                    "action": "update" if qty_changed or cost_changed else "unchanged",
                    "holding_id": h["holding_id"],
                    "security_type": h["security_type"],
                    "current_quantity": h["quantity"],
                    "current_cost_basis_total": current_total,
                    "current_cost_basis_per_share": _per_share(
                        current_total, h["quantity"]
                    ),
                    "changes": (
                        [
                            c
                            for c, changed in (
                                ("quantity", qty_changed),
                                ("cost_basis", cost_changed),
                            )
                            if changed
                        ]
                        or None
                    ),
                }
            )
        else:
            plan.append({**base, "action": "create"})

    skipped_keys = {normalize_ticker(t) for t in skipped_tickers}
    for key, matches in by_ticker.items():
        if key in in_csv:
            continue
        for h in matches:
            if not h["is_manual"]:
                plan.append(
                    {
                        "action": "skipped",
                        "ticker": h["ticker"],
                        "holding_id": h["holding_id"],
                        "current_quantity": h["quantity"],
                        "reason": "synced from the institution and not in the CSV; "
                        "left alone",
                    }
                )
            elif key in skipped_keys:
                plan.append(
                    {
                        "action": "skipped",
                        "ticker": h["ticker"],
                        "holding_id": h["holding_id"],
                        "current_quantity": h["quantity"],
                        "reason": "manual holding whose CSV row is skipped (cash or "
                        "no quantity); not deleted",
                    }
                )
            else:
                plan.append(
                    {
                        "action": "delete",
                        "ticker": h["ticker"],
                        "holding_id": h["holding_id"],
                        "current_quantity": h["quantity"],
                        "current_cost_basis_total": _effective_total(h),
                    }
                )
    return plan


async def _resolve_creates(
    client: Any, plan: List[Dict[str, Any]], cache: Dict[str, Any]
) -> None:
    """Attach a security to each create row, or downgrade it to skipped."""
    for row in plan:
        if row["action"] != "create":
            continue
        key = normalize_ticker(row["ticker"])
        if key not in cache:
            try:
                cache[key] = await resolve_ticker(client, row["ticker"])
            except SecurityResolutionError as e:
                cache[key] = e
        found = cache[key]
        if isinstance(found, SecurityResolutionError):
            row["action"] = "skipped"
            row["reason"] = str(found).replace("; pass security_id instead", "")
            row["candidates"] = [c["ticker"] for c in found.candidates][:5] or None
        else:
            row["security_id"] = found["security_id"]
            row["security_type"] = found["type"]
            row["security_name"] = found["name"]


async def _execute_row(
    client: Any, account_id: str, row: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Send one plan row's writes; returns what was sent."""
    if row["action"] == "delete":
        return [await send_delete(client, row["holding_id"])]
    if row["action"] == "update":
        cost = (
            row["cost_basis_total"]
            if row["cost_basis_total"] is not None
            else row.get("_user_cost_basis")
        )
        return [
            await send_update(
                client,
                update_input(
                    row["holding_id"], row["quantity"], cost, row["security_type"]
                ),
            )
        ]
    sent: List[Dict[str, Any]] = []
    holding_id, create_sent = await send_create(
        client, account_id, row["security_id"], row["quantity"]
    )
    row["holding_id"] = holding_id
    sent.append(create_sent)
    if row["cost_basis_total"] is not None:
        sent.append(
            await send_update(
                client,
                update_input(
                    holding_id,
                    row["quantity"],
                    row["cost_basis_total"],
                    row["security_type"],
                ),
            )
        )
    return sent


def _verify_row(row: Dict[str, Any], after: Dict[str, Dict[str, Any]]) -> None:
    h = after.get(str(row.get("holding_id")))
    if row["action"] == "delete":
        row["verified"] = h is None
        return
    expected_cost = row["cost_basis_total"]
    if expected_cost is None and row["action"] == "update":
        expected_cost = row.get("_user_cost_basis")
    row["verified"] = _matches(h, row["quantity"], expected_cost)
    row["result"] = _holding_view(h)


@mcp.tool()
async def sync_holdings_from_fidelity_csv(csv_path: str, dry_run: bool = True) -> str:
    """
    Plan (and optionally apply) manual holdings from a Fidelity positions CSV.
    Dry run by default.

    Reads Fidelity's Portfolio > Positions > Download CSV and maps its
    accounts to Monarch accounts through ~/.monarch-mcp-server/
    fidelity_accounts.json, a {"<last 4 digits>": "<Monarch account id>"}
    map. Only the last four digits of an account number are ever used or
    reported. Accounts missing from the map are listed as skipped.

    Per mapped account the CSV is diffed against the account's Monarch
    holdings:
      - create: in the CSV, no holding yet (the ticker must resolve to
        exactly one security, else the row is skipped).
      - update: a manual holding whose quantity or total cost differs.
      - delete: a manual holding that is not in the CSV.
      - unchanged / skipped: everything else, with the reason.
    Holdings synced from the institution (isManual false) are never changed
    or deleted. A ticker in several Fidelity baskets is merged: quantities
    and cost totals are summed. Monarch stores the total cost, so the CSV's
    total is sent as is; cost per share (total / quantity) is shown for
    reading only. Core
    cash and money market rows, pending activity and rows with no quantity
    are skipped, since the synced balance already includes cash.

    Each account also reports the CSV's total value (cash included) against
    Monarch's balance, with the gap in percent.

    With dry_run=False the plan is executed, every operation sent is
    reported with its variables, and the account is re-read to verify each
    change landed.

    Args:
        csv_path: Path to the downloaded CSV (~ is expanded).
        dry_run: Plan only (default True).

    Returns:
        accounts: per mapped account, the counts by action, the plan rows,
        CSV total vs Monarch balance and the gap. skipped_accounts lists CSV
        accounts with no mapping (last four digits and name only).

    Example:
        sync_holdings_from_fidelity_csv(
            csv_path="~/Downloads/Portfolio_Positions_Nov-30-2026.csv")
    """
    tool = "sync_holdings_from_fidelity_csv"
    try:
        path = Path(csv_path).expanduser()
        if not path.is_file():
            raise ValueError(f"{path} is not a file")
        if path.stat().st_size > MAX_CSV_BYTES:
            raise ValueError(f"{path} exceeds {MAX_CSV_BYTES // (1024 * 1024)} MB")
        rows = parse_fidelity_csv(path.read_text(encoding="utf-8-sig"))
        mapping, ignored_keys = load_account_map(ACCOUNT_MAP_PATH)

        by_last4: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            by_last4.setdefault(row["last4"], []).append(row)

        client = await get_monarch_client()
        accounts = await _accounts_by_id(client)
        security_cache: Dict[str, Any] = {}
        results: List[Dict[str, Any]] = []
        skipped_accounts: List[Dict[str, Any]] = []

        for last4, account_rows in by_last4.items():
            csv_name = account_rows[0]["account_name"]
            account_id = mapping.get(last4)
            if not account_id:
                skipped_accounts.append(
                    {
                        "last4": last4,
                        "csv_account_name": csv_name,
                        "rows": len(account_rows),
                        "reason": "no mapping in the account map",
                    }
                )
                continue
            account = accounts.get(account_id)
            if not account:
                skipped_accounts.append(
                    {
                        "last4": last4,
                        "csv_account_name": csv_name,
                        "monarch_account_id": account_id,
                        "reason": "mapped Monarch account not found",
                    }
                )
                continue

            holdings = await fetch_account_holdings(client, account_id)
            positions = merge_positions(account_rows)
            skipped_rows = [r for r in account_rows if r["skip_reason"]]
            plan = plan_account(
                positions, [r["symbol"] for r in skipped_rows if r["symbol"]], holdings
            )
            await _resolve_creates(client, plan, security_cache)
            # Updates resend the cost basis when only the quantity changes.
            user_costs = {str(h["holding_id"]): h["user_cost_basis"] for h in holdings}
            for row in plan:
                if row["action"] == "update":
                    row["_user_cost_basis"] = user_costs.get(str(row["holding_id"]))
            for r in skipped_rows:
                plan.append(
                    {
                        "action": "skipped",
                        "ticker": r["symbol"] or None,
                        "quantity": r["quantity"],
                        "current_value": r["current_value"],
                        "reason": r["skip_reason"],
                    }
                )

            csv_total = round(sum(r["current_value"] or 0.0 for r in account_rows), 2)
            balance = account.get("displayBalance")
            if balance is None:
                balance = account.get("currentBalance")
            gap = (
                round((balance - csv_total) / csv_total * 100, 2)
                if balance is not None and csv_total
                else None
            )
            entry: Dict[str, Any] = {
                "last4": last4,
                "csv_account_name": csv_name,
                "monarch_account_id": account_id,
                "monarch_account_name": account.get("displayName"),
                "csv_total_value": csv_total,
                "monarch_balance": balance,
                "gap_percent": gap,
            }

            if not dry_run:
                for row in plan:
                    if row["action"] not in ("create", "update", "delete"):
                        continue
                    try:
                        row["sent"] = await _execute_row(client, account_id, row)
                    except HoldingWriteRejected as e:
                        row["error"] = {"operation": e.operation, "errors": e.errors}
                    except Exception as e:  # keep going; report per row
                        row["error"] = {"message": str(e) or type(e).__name__}
                after = {
                    str(h["holding_id"]): h
                    for h in await fetch_account_holdings(client, account_id)
                }
                for row in plan:
                    if "sent" in row:
                        _verify_row(row, after)

            for row in plan:
                row.pop("_user_cost_basis", None)
            counts: Dict[str, int] = {}
            for row in plan:
                counts[row["action"]] = counts.get(row["action"], 0) + 1
            entry["counts"] = counts
            entry["plan"] = [_compact(r) for r in plan]
            if not dry_run:
                writes = [
                    r for r in plan if r["action"] in ("create", "update", "delete")
                ]
                entry["all_verified"] = all(r.get("verified") for r in writes)
            results.append(entry)

        report: Dict[str, Any] = {
            "dry_run": dry_run,
            "csv": str(path),
            "accounts": results,
            "skipped_accounts": skipped_accounts,
        }
        if ignored_keys:
            report["ignored_map_keys"] = ignored_keys
        if not dry_run:
            report["success"] = all(a.get("all_verified") for a in results)
        return json_success(report)
    except Exception as e:
        return json_error(tool, e)
