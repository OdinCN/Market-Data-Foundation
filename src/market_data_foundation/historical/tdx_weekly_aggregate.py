"""Build one weekly bar from daily observations in a single price basis."""

from datetime import date
from decimal import Decimal

from market_data_foundation.canonical.model import require

PRICE_FIELDS = ("open", "high", "low", "close")
QUANTITY_FIELDS = ("volume", "amount")


def _day(value):
    require(type(value) in (date, str), "tdx_weekly_aggregate_day")
    return value if type(value) is date else date.fromisoformat(value)


def _number(value):
    return type(value) is int or isinstance(value, Decimal) and value.is_finite()


def _value(row, key):
    return row.get(key, row.get(f"{key}_native"))


def stock_no_trade_placeholder(row):
    """Recognize a flat stock quote with two verified zero turnover fields."""
    prices = [_value(row, field) for field in PRICE_FIELDS]
    quantities = [_value(row, field) for field in QUANTITY_FIELDS]
    return (
        all(_number(value) for value in prices)
        and all(price == prices[0] for price in prices)
        and all(_number(value) and value == 0 for value in quantities)
    )


def _quantities(rows, field):
    values = [_value(row, field) for row in rows]
    return sum(values) if all(value is not None for value in values) else None


def _iso(days):
    return [day.isoformat() for day in sorted(days)]


def aggregate_week(
    daily, expected_sessions, *, no_trade_sessions=(), pending_sessions=()
):
    """Aggregate one instrument after the caller selects visible daily revisions.

    The caller supplies calendar sessions and confirmed per-instrument no-trade
    dates. An unknown session or absent amount is kept distinct from a zero.
    Dates may be ISO calendar dates or ``date`` values. All supplied numeric
    values must share a price basis and the same unit for each economic field.
    """
    expected = set(map(_day, expected_sessions))
    no_trade = set(map(_day, no_trade_sessions))
    pending = set(map(_day, pending_sessions))
    require(
        no_trade <= expected and pending <= expected and not no_trade & pending,
        "tdx_weekly_aggregate_session_scope",
    )
    observed = {}
    priced = {}
    for row in daily:
        day = _day(row["trading_day"])
        if day not in expected:
            continue
        require(day not in observed, "tdx_weekly_aggregate_duplicate_day")
        observed[day] = row
        quantities = [_value(row, field) for field in QUANTITY_FIELDS]
        require(
            all(value is None or _number(value) for value in quantities),
            "tdx_weekly_aggregate_quantity",
        )
        if day in no_trade:
            require(
                all(value is None or value == 0 for value in quantities),
                "tdx_weekly_aggregate_no_trade_conflict",
            )
            continue
        prices = [_value(row, field) for field in PRICE_FIELDS]
        if all(_number(value) for value in prices):
            priced[day] = row

    missing = expected.difference(priced, no_trade, pending)
    aggregate = None
    if priced:
        rows = [priced[day] for day in sorted(priced)]
        aggregate = dict(
            open=_value(rows[0], "open"),
            high=max(_value(row, "high") for row in rows),
            low=min(_value(row, "low") for row in rows),
            close=_value(rows[-1], "close"),
            volume=_quantities(rows, "volume"),
            amount=_quantities(rows, "amount"),
        )

    if not expected:
        state = "NO_TRADING_SESSIONS"
    elif missing:
        state = "MISSING_DAILY_SESSIONS"
    elif pending:
        state = "WEEK_NOT_CLOSED"
    elif not priced:
        state = "NO_TRADES"
    else:
        state = "COMPLETE_DAILY_EVIDENCE"

    return dict(
        state=state,
        is_complete=state in ("COMPLETE_DAILY_EVIDENCE", "NO_TRADES"),
        observed_sessions=_iso(observed),
        priced_sessions=_iso(priced),
        no_trade_sessions=_iso(no_trade),
        missing_sessions=_iso(missing),
        pending_sessions=_iso(pending),
        aggregate=aggregate,
    )
