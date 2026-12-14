"""Post-commit stock weekly notifications: independent, bounded and restartable."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call
from uuid import uuid4

import pytest

from market_data_foundation.historical import tdx_p0_exchange_import
from market_data_foundation.historical.tdx_p0_jobs import DailyJobs, atomic
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    StockWeeklyProjector,
    _stock_rows,
)


def test_incremental_discovery_is_bounded_and_resumable_without_another_event(
    monkeypatch,
):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = ("generation",)
    cur = conn.cursor.return_value.__enter__.return_value
    stamp = datetime(2025, 12, 22, 9, tzinfo=UTC)
    all_weeks = [stamp.date() - timedelta(weeks=i) for i in range(26)]
    unavailable, fresh = all_weeks[:2]
    stale = set(all_weeks[2:])
    target = all_weeks[-1]

    def execute(sql, params=None):
        if sql.startswith("SELECT week_start"):
            return SimpleNamespace(
                fetchall=lambda: [dict(week_start=w) for w in all_weeks]
            )
        return SimpleNamespace(fetchone=lambda: dict(floor=stamp, now=stamp))

    cur.execute.side_effect = execute

    def context(self, week, cutoff, snapshot_id, *, with_members, connection):
        assert cutoff == stamp and snapshot_id is None and not with_members
        assert connection is conn
        if week != unavailable:
            return ("roster", week)

    def select(self, connection, cursor, week, cutoff, context, **kwargs):
        assert connection is conn and cursor is cur and cutoff == stamp
        assert context == ("roster", week) and kwargs["allow_roster_reuse"]
        return None if week in stale else {"version": "preserved"}

    def refresh(self, week):
        assert week not in (unavailable, fresh)
        stale.remove(week)
        return {"version": week.isoformat()}

    monkeypatch.setattr(StockWeeklyProjector, "_context", context)
    monkeypatch.setattr(StockWeeklyProjector, "_selected_generation", select)
    monkeypatch.setattr(StockWeeklyProjector, "refresh", refresh)
    store = PgStore(lambda: conn)
    first = store.refresh_derived_weeks(target + timedelta(days=3))
    assert first[0]["week_start"] == target.isoformat()
    assert len(first) == 20 and len(stale) == 4
    second = StockWeeklyProjector(store).drain()
    assert len(second) == 4 and not stale
    assert store.refresh_derived_weeks() == []


@pytest.mark.parametrize("action", ["update", "universe"])
def test_daily_and_directory_notify_only_after_final_journal(
    tmp_path, monkeypatch, caplog, action
):
    identity = str(uuid4())
    day = date(2025, 11, 17)
    source = Mock()
    store = Mock()
    jobs = DailyJobs(tmp_path, store, lambda _: source)
    atomic(
        jobs.path(identity),
        dict(
            request_id=identity,
            state="QUEUED",
            origin="periodic",
            steps=[],
            command=dict(action=action, end=day.isoformat()),
        ),
    )

    def complete(record, *_):
        record.update(state="COMPLETE", snapshot_id="fixture")

    monkeypatch.setattr(jobs, "_daily_roster", lambda _: ())
    monkeypatch.setattr(jobs, "_daily", complete)
    monkeypatch.setattr(jobs, "_universe", complete)

    def fail_weekly(_):
        source.close.assert_called_once()
        with jobs.lock(identity):
            assert jobs.read(identity)["finished_at"]
        raise RuntimeError("do-not-include-exception-text")

    store.refresh_derived_weeks.side_effect = fail_weekly
    assert jobs.run(identity)["state"] == "COMPLETE"
    assert jobs.read(identity)["state"] == "COMPLETE"
    store.refresh_derived_weeks.assert_called_once_with(
        day if action == "update" else None
    )
    assert "pending retry (RuntimeError)" in caplog.text
    assert "do-not-include-exception-text" not in caplog.text


def test_exchange_publication_notifies_only_after_save(monkeypatch):
    store = Mock()
    monkeypatch.setattr(
        tdx_p0_exchange_import, "build_roster", lambda *_: {"details": {}}
    )
    args = (
        store,
        b'{"sources":[{"received_at":"fixture"}]}',
        {"snapshot_id": "a"},
        None,
    )
    store.save_universe.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        tdx_p0_exchange_import.publish_roster(*args)
    store.refresh_derived_weeks.assert_not_called()
    store.reset_mock()
    store.save_universe.side_effect = None
    tdx_p0_exchange_import.publish_roster(*args)
    snapshot = store.save_universe.call_args.args[0]
    assert store.method_calls == [
        call.save_universe(snapshot),
        call.refresh_derived_weeks(None),
        call.universe(snapshot_id=snapshot["snapshot_id"]),
    ]


def test_delisting_rebuild_excludes_removed_member_without_closing_open_week():
    monday = date(2025, 11, 17)
    sessions = [monday + timedelta(days=n) for n in range(5)]
    listed = {"listing_date": "2024-01-01", "valid_through": "2025-11-21"}
    snapshot = dict(
        details={},
        members=[
            dict(market=0, instrument="003701", evidence=listed),
            dict(
                market=0,
                instrument="003702",
                evidence=dict(listed, delist_date=monday.isoformat()),
            ),
        ],
    )
    [bar] = _stock_rows(
        snapshot,
        [
            dict(
                market=0,
                instrument="003701",
                trading_day=monday,
                open=10,
                high=12,
                low=9,
                close=11,
                amount=200,
                volume=20,
            )
        ],
        week_start=monday,
        sessions=sessions,
        pending=set(sessions[1:]),
        cutoff=datetime(2025, 11, 17, 9, tzinfo=UTC),
    )
    assert bar["instrument"] == "003701"
    assert not bar["is_complete"] and bar["source_trading_day"] == monday.isoformat()
