from datetime import date
from decimal import Decimal

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_weekly_aggregate import (
    aggregate_week,
    stock_no_trade_placeholder,
)


def day(number, prices, volume, amount):
    return dict(
        trading_day=date(2026, 11, number),
        **dict(zip(("open", "high", "low", "close"), prices, strict=True)),
        volume=volume,
        amount=amount,
    )


def test_stock_605255_resume_midweek_keeps_only_traded_session_prices():
    sessions = [date(2026, 11, number) for number in range(16, 21)]
    daily = [day(number, (73820,) * 4, 0, 0) for number in (16, 17, 18)]
    daily += [
        day(19, (66440, 69980, 66440, 66440), 11950, 79_793_368_000),
        day(20, (59800,) * 4, 1412, 8_443_760_000),
    ]

    no_trade = [row["trading_day"] for row in daily if stock_no_trade_placeholder(row)]
    weekly = aggregate_week(reversed(daily), sessions, no_trade_sessions=no_trade)

    assert weekly == dict(
        state="COMPLETE_DAILY_EVIDENCE",
        is_complete=True,
        observed_sessions=[str(value) for value in sessions],
        priced_sessions=["2026-11-19", "2026-11-20"],
        no_trade_sessions=["2026-11-16", "2026-11-17", "2026-11-18"],
        pending_sessions=[],
        missing_sessions=[],
        aggregate=dict(
            open=66440,
            high=69980,
            low=59800,
            close=59800,
            volume=13362,
            amount=88_237_128_000,
        ),
    )


def test_known_no_trade_missing_day_and_pending_observation_remain_distinct():
    sessions = [date(2026, 11, number) for number in range(16, 21)]
    daily = [
        day(17, (10, 12, 8, 11), 4, None),
        day(19, (11, 14, 10, 13), 6, 4),
    ]

    weekly = aggregate_week(
        daily, sessions, no_trade_sessions=sessions[:1], pending_sessions=sessions[3:]
    )

    assert weekly["state"] == "MISSING_DAILY_SESSIONS"
    assert weekly["is_complete"] is False
    assert weekly["observed_sessions"] == ["2026-11-17", "2026-11-19"]
    assert weekly["priced_sessions"] == ["2026-11-17", "2026-11-19"]
    assert weekly["no_trade_sessions"] == ["2026-11-16"]
    assert weekly["missing_sessions"] == ["2026-11-18"]
    assert weekly["pending_sessions"] == ["2026-11-19", "2026-11-20"]
    assert weekly["aggregate"] == dict(
        open=10, high=14, low=8, close=13, volume=10, amount=None
    )


def test_current_day_observation_can_contribute_before_week_is_closed():
    weekly = aggregate_week(
        [day(16, (10, 13, 9, 11), 4, 60), day(17, (11, 18, 11, 18), 6, 90)],
        ["2026-11-16", "2026-11-17", "2026-11-18"],
        pending_sessions=["2026-11-17", "2026-11-18"],
    )

    assert weekly["state"] == "WEEK_NOT_CLOSED"
    assert weekly["is_complete"] is False
    assert weekly["priced_sessions"] == ["2026-11-16", "2026-11-17"]
    assert weekly["aggregate"]["close"] == 18


def test_no_trade_and_market_holiday_produce_distinct_no_bar_statuses():
    no_trades = aggregate_week(
        [day(16, (80,) * 4, 0, 0)],
        ["2026-11-16", "2026-11-17"],
        no_trade_sessions=["2026-11-16", "2026-11-17"],
    )
    holiday = aggregate_week([], [])

    assert no_trades["state"] == "NO_TRADES"
    assert no_trades["is_complete"] is True
    assert no_trades["aggregate"] is None
    assert no_trades["missing_sessions"] == []
    assert holiday["state"] == "NO_TRADING_SESSIONS"
    assert holiday["is_complete"] is False
    assert holiday["aggregate"] is None


def test_zero_or_missing_quantities_do_not_disqualify_index_prices():
    weekly = aggregate_week(
        [
            dict(
                trading_day="2026-11-16",
                open_native=Decimal("2.01"),
                high_native=Decimal("2.10"),
                low_native=Decimal("2.00"),
                close_native=Decimal("2.09"),
                volume_native=0,
                amount_native=None,
            )
        ],
        ["2026-11-16"],
    )

    assert weekly["state"] == "COMPLETE_DAILY_EVIDENCE"
    assert weekly["aggregate"] == dict(
        open=Decimal("2.01"),
        high=Decimal("2.10"),
        low=Decimal("2.00"),
        close=Decimal("2.09"),
        volume=0,
        amount=None,
    )


def test_duplicate_visible_daily_rows_and_conflicting_no_trade_are_rejected():
    row = day(16, (10,) * 4, 1, 10)
    with pytest.raises(ContractError, match="tdx_weekly_aggregate_duplicate_day"):
        aggregate_week([row, row], ["2026-11-16"])
    with pytest.raises(ContractError, match="tdx_weekly_aggregate_no_trade_conflict"):
        aggregate_week([row], ["2026-11-16"], no_trade_sessions=["2026-11-16"])


@pytest.mark.parametrize(
    "prices, volume, amount",
    [
        ((10, 11, 9, 10), 0, 0),
        ((None,) * 4, 0, 0),
        ((10,) * 4, 0, None),
        ((10,) * 4, False, 0),
        ((10,) * 4, 1, 0),
    ],
)
def test_incomplete_or_non_flat_values_are_not_stock_placeholders(
    prices, volume, amount
):
    assert not stock_no_trade_placeholder(day(16, prices, volume, amount))
