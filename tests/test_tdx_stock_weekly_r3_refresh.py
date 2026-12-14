"""A notification hint must not hide a session change or a later halt."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_data_foundation.storage import tdx_stock_weekly_refresh as refresh
from market_data_foundation.storage.tdx_daily_pg import SQL_DIR
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import StockWeeklyProjector
from tests.test_mdf_dot_weekly_refresh_postgres import (
    LATEST,
    SYMBOLS,
    TICK,
    publish,
)
from tests.test_mdf_dot_weekly_refresh_postgres import (
    isolated_store as isolated_store,
)


def test_forked_notifier_rechecks_before_using_inherited_hints(monkeypatch):
    # An exchange task may start with a copy of the daily worker's hot keys.
    monkeypatch.setattr(refresh, "_VERIFIED", {})
    monkeypatch.setattr(refresh, "_proof_scope", lambda *_: ("pg", "roster", None))
    monkeypatch.setattr(refresh, "getpid", lambda: 17)
    monday = date(2026, 12, 14)
    weeks = [monday, monday - timedelta(days=7)]
    ledger = [
        dict(
            week_start=w,
            generations=b"published",
            daily=b"same",
            uncertain=False,
            unsealed=[],
        )
        for w in weeks
    ]

    def calendar(*, as_of, start, end):
        days = (start + timedelta(days=i) for i in range((end - start).days + 1))
        return {d: d.weekday() < 5 for d in days}

    store = SimpleNamespace(
        _calendar_table="fixture",
        on_connection=lambda _: SimpleNamespace(trading_calendar=calendar),
    )
    floor = datetime(2026, 12, 1, tzinfo=UTC)

    def changed(now):
        keys = refresh.inspection_keys(store, None, None, ledger, now, floor, {})
        return {w: key for w, key in keys.items() if not refresh.already_checked(key)}

    close = datetime(2026, 12, 14, 7, 5, tzinfo=UTC)  # 15:05 Beijing
    first = changed(close)
    assert set(first) == set(weeks)
    refresh.remember_checked(first.values())
    tuesday = close + timedelta(days=1)
    assert not changed(tuesday - TICK)
    assert set(changed(tuesday)) == {monday}
    monkeypatch.setattr(refresh, "getpid", lambda: 18)
    assert set(changed(close)) == set(weeks)


def _directory(store, name, through, last_halted):
    clock = datetime.now(UTC)
    halt = dict(
        market=0,
        instrument=SYMBOLS[-1],
        start=LATEST.isoformat(),
        end=last_halted,
        available_at=clock.isoformat(),
        evidence=dict(
            kind=f"sz_suspension_{SYMBOLS[-1]}",
            received_at=clock.isoformat(),
            sha256="c" * 64 if name == "friday" else "d" * 64,
        ),
    )
    store.save_universe(
        dict(
            snapshot_id=name,
            observed_at=clock,
            available_at=clock,
            details=dict(
                markets=[{"state": "COMPLETE"}] * 3,
                valid_through=through,
                roster_kind="exchange_lifecycle",
                suspensions=[halt],
            ),
            members=[
                dict(
                    market=0,
                    instrument=code,
                    name="synthetic",
                    evidence=dict(listing_date="2020-01-01", valid_through=through),
                )
                for code in SYMBOLS
            ],
        )
    )
    return clock


@pytest.mark.postgres_integration
def test_warm_notifier_keeps_friday_id_but_sees_monday_correction(isolated_store):
    store = isolated_store
    with store.connector() as conn:
        conn.execute((SQL_DIR / "015_stock_weekly_proof.sql").read_text())
        conn.execute((SQL_DIR / "017_stock_weekly_publication_basis.sql").read_text())
    weeks = [LATEST - timedelta(weeks=i) for i in reversed(range(24))]
    days = [(LATEST + timedelta(days=i)).isoformat() for i in range(5)]
    _directory(store, "friday", days[-1], days[-1])
    # This fixture publishes no daily row for the last instrument in LATEST.
    publish(store, weeks)
    first = store.refresh_derived_weeks(weeks[0])
    assert len(first) == 20 and first[0]["week_start"] == weeks[0].isoformat()
    resumed = PgStore(store.connector).refresh_derived_weeks()
    assert len(resumed) == 4
    assert {r["week_start"] for r in first + resumed} == {str(w) for w in weeks}
    assert store.refresh_derived_weeks() == []
    assert store.refresh_derived_weeks() == []  # all notification hints warm
    projection = StockWeeklyProjector(store)
    old = datetime.now(UTC)
    before = projection.read(LATEST, old)
    assert before["rows"][-1]["no_trade_sessions"] == days

    # A later directory shortens the event, but Friday still wins selection.
    monday = (LATEST + timedelta(days=7)).isoformat()
    stamp = _directory(store, "monday", monday, days[1])
    assert store.universe(day=date.fromisoformat(days[-1]))["snapshot_id"] == "friday"
    [receipt] = PgStore(store.connector).refresh_derived_weeks()
    assert receipt["week_start"] == LATEST.isoformat()
    visible = receipt["projection"]["published_at"]
    assert stamp <= receipt["projection"]["source_cutoff"] <= visible
    assert projection.read(LATEST, visible - TICK) is None
    current = projection.read(LATEST, visible)
    assert current["scope"]["snapshot_id"] == "friday"
    assert current["version"] != before["version"]
    row = current["rows"][-1]
    assert row["instrument"] == SYMBOLS[-1]
    assert row["no_trade_sessions"] == days[:2]
    assert row["missing_sessions"] == days[2:] and not row["is_complete"]
    assert projection.read(LATEST, old) == before
    assert store.refresh_derived_weeks(LATEST) == []
    with store.connector() as conn:
        assert conn.execute(
            "SELECT count(*) FROM mdf_tdx_daily.stock_derived_weekly_generation"
        ).fetchone() == (25,)
