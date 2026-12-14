"""Dated exchange corrections must survive unrelated directory changes."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from itertools import cycle
from unittest.mock import MagicMock

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_stock_weekly_daily import DailyStockWeekly
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    _roster_inputs,
    _stock_rows,
)
from market_data_foundation.storage.tdx_stock_weekly_halts import (
    visible_halt_history,
    with_retained_halts,
)
from tests.test_tdx_stock_exchange_status import postgres_fixture

WEEK = date(2025, 3, 3)
DAYS = tuple(WEEK + timedelta(days=i) for i in range(5))
RECEIVED = datetime(2025, 3, 7, 9, tzinfo=UTC)
RELEASED = RECEIVED + timedelta(minutes=1)
CUTOFF = RELEASED + timedelta(days=4)
LISTED = "2018-01-12"
KEY = 0, "000321"


def roster():
    return dict(
        snapshot_id="new-directory",
        available_at=RECEIVED - timedelta(days=2),
        members=[
            dict(
                market=KEY[0],
                instrument=KEY[1],
                evidence=dict(listing_date=LISTED, valid_through="2025-03-10"),
            )
        ],
        details=dict(roster_kind="exchange_lifecycle", suspensions=[]),
    )


def halt(start=DAYS[0], end=DAYS[-1], received=RECEIVED, released=RELEASED):
    return dict(
        snapshot_id="prior-exchange",
        available_at=released,
        through_day="2025-03-07",
        listed=LISTED,
        event=dict(
            market=KEY[0],
            instrument=KEY[1],
            start=start.isoformat(),
            end=end.isoformat(),
            available_at=received.isoformat(),
            evidence=dict(
                kind="sz_suspension_000321",
                sha256="a" * 64,
                received_at=received.isoformat(),
            ),
        ),
    )


def cursor(*observations):
    cur = MagicMock()
    # Return all rows, including future rows in a cached multi-week scan.
    cur.execute.return_value.fetchall.return_value = list(observations)
    cur.execute.return_value.__iter__.return_value = observations
    return cur


def weekly(snapshot, cutoff=CUTOFF, daily=()):
    (row,) = _stock_rows(
        snapshot, daily, week_start=WEEK, sessions=DAYS, pending=set(), cutoff=cutoff
    )
    return row


def test_omitted_halt_preserved_after_publication_only_and_no_snapshot_mutation():
    selected = roster()
    before = deepcopy(selected)
    cur = cursor(halt())
    history = visible_halt_history(cur, CUTOFF)
    early = RELEASED - timedelta(microseconds=1)
    hidden = with_retained_halts(cur, selected, DAYS, early, history=history)
    assert weekly(hidden, early)["missing_sessions"] == [d.isoformat() for d in DAYS]
    visible = with_retained_halts(cur, selected, DAYS, RELEASED, history=history)
    assert weekly(visible, RELEASED)["state"] == "NO_TRADES"
    assert weekly(visible, RELEASED)["open"] is None
    assert _roster_inputs(visible, DAYS, RELEASED, None)[KEY][4] == frozenset(DAYS)
    assert visible["snapshot_id"] == selected["snapshot_id"]
    assert selected == before
    cur.execute.assert_called_once()
    with pytest.raises(ContractError):
        with_retained_halts(cursor(), selected, DAYS, RELEASED, history=history)
    with pytest.raises(ContractError):
        with_retained_halts(
            cur, selected, DAYS, CUTOFF + timedelta(seconds=1), history=history
        )


def test_invisible_event_no_evidence_and_relisting_never_invent_suspensions():
    future = halt()
    future["event"]["available_at"] = (CUTOFF + timedelta(seconds=1)).isoformat()
    previous = halt()
    previous["event"].update(start="2017-01-01", end="2017-01-05")
    for cur in (cursor(), cursor(future), cursor(previous)):
        result = weekly(with_retained_halts(cur, roster(), DAYS, CUTOFF))
        assert result["no_trade_sessions"] == []
        assert result["missing_sessions"] == [d.isoformat() for d in DAYS]
        assert result["state"] == "MISSING_DAILY_SESSIONS"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("last", [DAYS[1], WEEK - timedelta(days=3)])
def test_explicit_earlier_end_wins_even_if_outside_week_or_old_fact_recopied(
    reverse, last, monkeypatch
):
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_FILE", raising=False)
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_SHA256", raising=False)
    first = WEEK - timedelta(days=4)
    update = halt(
        first,
        last,
        received=RECEIVED + timedelta(hours=1),
        released=RELEASED + timedelta(hours=1),
    )
    copied = halt(first, released=CUTOFF)
    history = [halt(first), update, copied]
    cur = cursor(*(reversed(history) if reverse else history))
    old = with_retained_halts(cur, roster(), DAYS, RELEASED)
    assert weekly(old, RELEASED)["state"] == "NO_TRADES"
    result = weekly(with_retained_halts(cur, roster(), DAYS, CUTOFF))
    assert result["no_trade_sessions"] == [d.isoformat() for d in DAYS if d <= last]
    assert result["missing_sessions"] == [d.isoformat() for d in DAYS if d > last]
    assert result["is_complete"] is False


def test_receipts_with_simultaneous_contradictory_endpoints_are_not_combined():
    cur = cursor(halt(), halt(end=DAYS[2]))
    with pytest.raises(ContractError, match="tdx_stock_weekly_halt_conflict"):
        with_retained_halts(cur, roster(), DAYS, CUTOFF)


@pytest.mark.parametrize(
    "defect", ["kind", "digest", "listed", "clock", "scope", "new"]
)
def test_unverified_halt_or_unknown_correction_cannot_confirm_missing_days(defect):
    wrong = halt()
    event = wrong["event"]
    if defect == "kind":
        event["evidence"]["kind"] = "sz_suspension_000322"
    elif defect == "digest":
        event["evidence"]["sha256"] = None
    elif defect == "listed":
        wrong["listed"] = "2019-07-02"
    elif defect == "clock":
        event["available_at"] = "2025-03-08T09:00:00"
    elif defect == "scope":
        wrong["through_day"] = DAYS[3].isoformat()
    elif defect == "new":
        event["withdrawn"] = True
    with pytest.raises(ContractError):
        with_retained_halts(cursor(halt(), wrong), roster(), DAYS, CUTOFF)


def test_positive_daily_activity_is_never_converted_to_no_trade():
    cur = cursor(halt())
    selected = with_retained_halts(cur, roster(), DAYS, CUTOFF)
    daily = dict(
        market=KEY[0],
        instrument=KEY[1],
        trading_day=WEEK,
        open=50,
        high=65,
        low=40,
        close=51,
        volume=15,
        amount=711,
    )
    result = weekly(selected, daily=[daily])
    assert result["priced_sessions"] == [WEEK.isoformat()]
    assert result["no_trade_sessions"] == [d.isoformat() for d in DAYS[1:]]
    for field in ("open", "high", "low", "close", "volume", "amount"):
        assert result[field] == daily[field]


def test_non_exchange_roster_has_no_implicit_fallback():
    current = roster()
    current["details"].pop("roster_kind")
    cur = cursor(halt())
    assert with_retained_halts(cur, current, DAYS, CUTOFF) is current
    cur.execute.assert_not_called()


def test_explicit_shortening_cannot_be_undone_by_a_stale_independent_file(monkeypatch):
    corrected = halt(
        end=DAYS[1],
        received=RECEIVED + timedelta(hours=1),
        released=RELEASED + timedelta(hours=1),
    )
    exchange = MagicMock()
    exchange.suspensions.return_value = [
        dict(start=DAYS[2].isoformat(), end=DAYS[3].isoformat())
    ]
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_halts.load_exchange_status",
        lambda cutoff: exchange,
    )
    with pytest.raises(ContractError, match="tdx_stock_weekly_halt_conflict"):
        with_retained_halts(cursor(halt(), corrected), roster(), DAYS, CUTOFF)


def test_separate_episodes_do_not_bridge_an_unexplained_gap():
    cur = cursor(halt(end=DAYS[1]), halt(start=DAYS[3]))
    result = weekly(with_retained_halts(cur, roster(), DAYS, CUTOFF))
    assert result["missing_sessions"] == [DAYS[2].isoformat()]
    assert result["is_complete"] is False
    assert result["no_trade_sessions"] == [d.isoformat() for d in DAYS if d != DAYS[2]]


def single_reader(monkeypatch, *events, listed=LISTED, daily=()):
    """Real store and daily-week reader with only their SQL results scripted."""
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_FILE", raising=False)
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_SHA256", raising=False)
    store, _, cur = postgres_fixture(daily)
    store.trading_calendar = lambda **kw: {
        WEEK + timedelta(days=i): i < 5 for i in range(7)
    }
    cur.fetchone.return_value = dict(
        listed=listed,
        evidence=dict(listing_date=listed, valid_through=DAYS[-1].isoformat()),
    )
    cur.fetchall.side_effect = cycle([daily, events])
    reader = DailyStockWeekly(store)
    return lambda at: reader.query(
        market=KEY[0], instrument=KEY[1], day=WEEK, as_of=at, local_only="true"
    )


def test_local_reader_revises_a_warmed_week_without_changing_its_old_cut(monkeypatch):
    revised = RELEASED + timedelta(hours=1)
    correction = halt(
        end=DAYS[1], received=RECEIVED + timedelta(hours=1), released=revised
    )
    correction["event"]["evidence"]["sha256"] = "b" * 64
    query = single_reader(monkeypatch, halt(), correction, halt(released=CUTOFF))
    before = revised - timedelta(microseconds=1)
    original = query(before)
    assert original["rows"][0]["coverage_state"] == "NO_TRADES"
    assert original["missing"]["total"] == 0
    for at in (revised, CUTOFF):
        reply = query(at)
        assert reply["rows"] == [] and reply["provider_requests"] == 0
        (row,) = reply["missing"]["rows"]
        assert row["state"] == "MISSING_DAILY_SESSIONS" and not row["is_complete"]
        assert row["no_trade_sessions"] == [day.isoformat() for day in DAYS[:2]]
        assert row["missing_sessions"] == [day.isoformat() for day in DAYS[2:]]
    assert query(before) == original


def test_local_reader_fails_closed_and_never_hides_positive_activity(monkeypatch):
    with pytest.raises(ContractError, match="tdx_stock_weekly_halt_conflict"):
        single_reader(monkeypatch, halt(), halt(end=DAYS[1]))(CUTOFF)
    absent = single_reader(monkeypatch)(CUTOFF)
    assert absent["missing"]["rows"][0]["no_trade_sessions"] == []
    earlier = halt(start=date(2017, 1, 1), end=date(2017, 1, 3))
    assert single_reader(monkeypatch, earlier)(CUTOFF) == absent
    daily = dict(
        market=KEY[0],
        instrument=KEY[1],
        trading_day=WEEK,
        open=50,
        high=65,
        low=40,
        close=51,
        volume=15,
        amount=711,
    )
    reply = single_reader(monkeypatch, halt(), daily=[daily])(CUTOFF)
    (row,) = reply["rows"]
    assert row["volume"] == 15
    assert row["daily_reconciliation"]["priced_sessions"] == [WEEK.isoformat()]
