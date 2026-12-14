import json
import sys
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, call

import pytest

from market_data_foundation.storage.tdx_daily_pg import ARCHIVE_SOURCE
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    CURRENT_GENERATION,
    StockWeeklyProjector,
    _stock_rows,
)
from scripts import refresh_tdx_stock_derived_weekly as command


def test_known_zero_trade_placeholders_shrink_605255_ohlc_only():
    start = date(2026, 11, 16)
    sessions = tuple(start + timedelta(days=n) for n in range(5))
    cutoff = datetime(2026, 11, 21, tzinfo=UTC)
    snapshot = {
        "members": [
            {
                "market": 1,
                "instrument": "605255",
                "evidence": {"listing_date": "2020-01-01"},
            }
        ],
        "details": {
            "suspensions": [
                {
                    "market": 1,
                    "instrument": "605255",
                    "start": "2026-11-16",
                    "end": "2026-11-18",
                    "available_at": "2026-11-18T08:00:00+00:00",
                }
            ]
        },
    }
    values = [(73820,) * 4 + (0, 0)] * 3 + [
        (66440, 69980, 66440, 66440, 11950, 79793368000),
        (59800, 59800, 59800, 59800, 1412, 8443760000),
    ]
    fields = ("open", "high", "low", "close", "volume", "amount")
    rows = [
        dict(market=1, instrument="605255", trading_day=day, **dict(zip(fields, point)))
        for day, point in zip(sessions, values, strict=True)
    ]
    expected = (66440, 69980, 59800, 59800, 13362, 88237128000)

    (result,) = _stock_rows(
        snapshot,
        rows,
        week_start=start,
        sessions=sessions,
        pending=set(),
        cutoff=cutoff,
    )
    assert tuple(result[k] for k in fields) == expected
    assert result["observed_sessions"] == [day.isoformat() for day in sessions]
    assert result["priced_sessions"] == ["2026-11-19", "2026-11-20"]
    assert result["no_trade_sessions"] == ["2026-11-16", "2026-11-17", "2026-11-18"]
    assert result["missing_sessions"] == []
    assert result["is_complete"] is True
    assert result["membership_verified"] is False

    # A missing observation before the independent event is published is not a halt.
    (unresolved,) = _stock_rows(
        snapshot,
        rows[1:3],
        week_start=start,
        sessions=sessions,
        pending=set(sessions[3:]),
        cutoff=datetime(2026, 11, 18, 6, tzinfo=UTC),
    )
    assert unresolved["missing_sessions"] == ["2026-11-16"]
    assert unresolved["is_complete"] is False

    snapshot["members"][0]["evidence"] = {
        "listing_date": "2026-11-19",
        "valid_through": "2026-11-20",
    }
    (listed,) = _stock_rows(
        snapshot,
        rows[3:],
        week_start=start,
        sessions=sessions,
        pending=set(),
        cutoff=cutoff,
    )
    assert listed["missing_sessions"] == []
    assert listed["membership_verified"] is True
    assert listed["is_complete"] is True


@pytest.fixture
def inspection():
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = ("generation",)
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.execute.return_value = cursor
    return conn, cursor


def test_drain_cli_spends_limit_on_buildable_stale_weeks(
    monkeypatch, capsys, inspection
):
    conn, cursor = inspection
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    healthy, unavailable, disappeared, stale, older = (
        cutoff.date() - timedelta(weeks=i) for i in range(1, 6)
    )
    weeks = [healthy, unavailable, disappeared, stale, older]
    cursor.fetchall.return_value = [dict(week_start=week) for week in weeks]
    cursor.fetchone.side_effect = [
        dict(now=cutoff),
        dict(floor=cutoff),
        dict(version="current"),
        None,
        None,
        None,
    ]
    schema = "mdf_tdx_p0_test_0123456789ab"

    def store(*, calendar_schema):
        assert calendar_schema == schema
        return PgStore(lambda: conn, calendar_schema=calendar_schema)

    def context(self, week, as_of, snapshot_id, *, with_members, connection):
        assert (as_of, snapshot_id, with_members, connection) == (
            cutoff,
            None,
            False,
            conn,
        )
        conn.transaction.return_value.__exit__.assert_not_called()
        if week != unavailable:
            return (dict(week=week.isoformat()),)

    refreshed = []

    def refresh(self, week):
        conn.transaction.return_value.__exit__.assert_called_once()
        conn.__exit__.assert_called_once()
        refreshed.append(week)
        if week != disappeared:
            return dict(version="rebuilt")

    monkeypatch.setattr(command, "PgStore", store)
    monkeypatch.setattr(StockWeeklyProjector, "_context", context)
    monkeypatch.setattr(StockWeeklyProjector, "refresh", refresh)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "refresh",
            "--dev-opt-in",
            "--calendar-schema",
            schema,
            "drain",
            "--limit",
            "1",
        ],
    )

    command.main()

    assert refreshed == [disappeared, stale]
    assert json.loads(capsys.readouterr().out) == [
        dict(week_start=stale.isoformat(), projection=dict(version="rebuilt"))
    ]
    queries = cursor.execute.call_args_list
    assert queries[:2] == [
        call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"),
        call("SELECT transaction_timestamp() AS now"),
    ]
    candidates, params = queries[3].args
    assert params == dict(cutoff=cutoff, archive=ARCHIVE_SOURCE)
    changes, published = candidates.rsplit("UNION", 1)
    assert changes.count("source <> %(archive)s") == 2
    assert "stock_derived_weekly_generation" in published
    assert "%(archive)s" not in published + CURRENT_GENERATION
    assert [query.args[0] for query in queries[4:]] == [CURRENT_GENERATION] * 4
    assert [
        (query.args[1]["week"], query.args[1]["cutoff"]) for query in queries[4:]
    ] == [(week, cutoff) for week in (healthy, disappeared, stale, older)]


@pytest.mark.parametrize("state", ["uninstalled", "untracked", "empty"])
def test_drain_returns_empty_without_a_build(monkeypatch, inspection, state):
    conn, cursor = inspection
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    if state == "uninstalled":
        conn.execute.return_value.fetchone.return_value = (None,)
    cursor.fetchone.side_effect = [
        dict(now=cutoff),
        dict(floor=None if state == "untracked" else cutoff),
    ]
    cursor.fetchall.return_value = []
    projector = StockWeeklyProjector(PgStore(lambda: conn))
    refresh = MagicMock()
    monkeypatch.setattr(projector, "refresh", refresh)

    assert projector.drain() == []
    refresh.assert_not_called()
