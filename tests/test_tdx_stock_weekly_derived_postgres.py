"""Daily and context invalidation on a disposable local PostgreSQL database."""

import os
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.storage import tdx_kline_visibility
from market_data_foundation.storage.tdx_daily_pg import (
    PRIMARY_SOURCE,
    SQL_DIR,
    Bar,
    Batch,
    write_batch,
)
from market_data_foundation.storage.tdx_p0 import (
    P0_COMMIT_FAMILY,
    P0_SCHEMA,
    PgStore,
    install_publication_visibility,
)
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    StockWeeklyProjector,
    install,
)

pytestmark = pytest.mark.postgres_integration


def test_drain_rebuilds_daily_roster_and_calendar_revisions(monkeypatch):
    dsn = os.getenv("MDF_TDX_DERIVED_WEEKLY_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_FILE", raising=False)
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_SHA256", raising=False)

    def connector():
        conn = psycopg.connect(dsn, autocommit=True)
        assert conn.info.user == "nobody"
        assert conn.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        return conn

    week = date(2025, 11, 17)
    older_week = week - timedelta(weeks=1)
    newer_week = week + timedelta(weeks=1)
    calendar_schema = "mdf_tdx_p0_test_0123456789ab"
    base_holidays = {date(2025, 1, 1)}
    calendar_evidence = {"source": "sse_annual_notice"}
    store = PgStore(connector, calendar_schema=calendar_schema)
    projection = StockWeeklyProjector(store)

    def publish(week, name, *, changed=False):
        clock = datetime.now(UTC)
        last_day = week + timedelta(days=4)
        first = Bar(1, "605255", week, (1000, 1000, 1000, 1000, 0, 0))
        bars = (
            (Bar(1, "605255", last_day, (2000, 4000, 1500, 3600, 5, 12000)),)
            if changed
            else (first,)
            + tuple(
                Bar(
                    1,
                    "605255",
                    week + timedelta(days=index),
                    (2000, 3000, 1500, 2600, 5, 10000),
                )
                for index in range(1, 5)
            )
        )
        summary = dict(
            request_index=0,
            received_at=clock.isoformat(),
            line_sha256="a" * 64,
            wire_sha256="b" * 64,
            request_sha256="c" * 64,
            projection_sha256="d" * 64,
        )
        batch = Batch(
            name,
            PRIMARY_SOURCE,
            clock,
            clock,
            bars,
            {"1:605255": [summary]},
            True,
            True,
            week,
            last_day,
        )
        with connector() as conn:
            write_batch(conn, batch, independent_instruments=True)
            with conn.transaction():
                evidence = store._register_publication(conn, batch)
            visible_at, _ = tdx_kline_visibility.seal(
                conn, P0_SCHEMA, P0_COMMIT_FAMILY, evidence
            )
        return visible_at

    def publish_roster(week, snapshot_id, instrument="605255", *, name="fixture"):
        clock = datetime.now(UTC)
        friday = (week + timedelta(days=4)).isoformat()
        store.save_universe(
            dict(
                snapshot_id=snapshot_id,
                observed_at=clock,
                available_at=clock,
                details={
                    "markets": [{"state": "COMPLETE"}] * 3,
                    "valid_through": friday,
                },
                members=[
                    dict(
                        market=1,
                        instrument=instrument,
                        name=name,
                        evidence={
                            "listing_date": "2020-01-01",
                            "valid_through": friday,
                        },
                    )
                ],
            )
        )
        return clock

    with connector() as owner:
        for filename in ("001_current.sql", "006_p0.sql", "007_p0_publication.sql"):
            owner.execute((SQL_DIR / filename).read_text())
        install_publication_visibility(owner)
        owner.execute(f"CREATE SCHEMA {calendar_schema}")
        owner.execute(
            (SQL_DIR / "010_trading_calendar.sql")
            .read_text()
            .replace(P0_SCHEMA, calendar_schema)
        )
        assert projection.read(week, datetime.now(UTC)) is None
        assert projection.drain(limit=1) == []
        install(owner)
        install(owner)
    assert projection.drain(limit=1) == []
    with pytest.raises(
        ContractError, match="tdx_stock_derived_weekly_before_change_tracking"
    ):
        projection.refresh(week, source_cutoff=datetime(2025, 11, 22, tzinfo=UTC))
    assert store.save_trading_calendar(2025, base_holidays, calendar_evidence)[1]
    publish_roster(week, "weekly-fixture")
    old_source = publish(week, "weekly-old-batch")
    assert projection.read(week, old_source) is None
    [first_result] = projection.drain(limit=1)
    assert first_result["week_start"] == week.isoformat()
    first = first_result["projection"]
    original = projection.read(week, first["published_at"])
    assert original["total"] == 1
    assert original["rows"][0]["open"] == 2000
    assert original["rows"][0]["high"] == 3000
    assert original["provider_requests"] == 0
    assert projection.refresh(week)["version"] == first["version"]
    assert projection.drain() == []

    rollover = publish_roster(week, "equivalent-roster", name="renamed")
    assert projection.read(week, rollover - timedelta(microseconds=1)) == original
    assert projection.read(week, rollover) == original
    assert projection.read(week, rollover, snapshot_id="weekly-fixture") == original
    assert projection.read(week, rollover, snapshot_id="equivalent-roster") is None
    assert projection.refresh(week) == first
    assert projection.drain(limit=1) == []

    publish_roster(newer_week, "newer-fixture")
    publish(newer_week, "weekly-newer-batch")
    newer = projection.refresh(newer_week)
    unchanged = publish(week, "weekly-unchanged-batch")
    assert projection.read(week, unchanged)["version"] == first["version"]
    corrected = publish(week, "weekly-corrected-batch", changed=True)
    assert projection.read(week, corrected) is None
    assert projection.read(week, first["published_at"]) == original
    [result] = projection.drain(limit=1)
    assert result["week_start"] == week.isoformat()
    refreshed = result["projection"]
    replacement = projection.read(week, refreshed["published_at"])
    assert replacement["rows"][0]["high"] == 4000
    assert replacement["rows"][0]["close"] == 3600
    assert replacement["version"] != first["version"]
    assert projection.read(week, first["published_at"]) == original

    # This older week has a generation but has never had tracked daily changes.
    publish_roster(older_week, "older-roster")
    older = projection.refresh(older_week)
    prior = projection.read(older_week, older["published_at"])
    assert prior["rows"][0]["instrument"] == "605255"
    roster_clock = publish_roster(older_week, "revised-roster", "605256")
    assert projection.read(older_week, roster_clock) is None
    assert projection.read(newer_week, roster_clock)["version"] == newer["version"]
    [roster_result] = projection.drain(limit=1)
    assert roster_result["week_start"] == older_week.isoformat()
    roster_receipt = roster_result["projection"]
    with_roster = projection.read(older_week, roster_receipt["published_at"])
    assert with_roster["scope"]["snapshot_id"] == "revised-roster"
    assert with_roster["rows"][0]["instrument"] == "605256"
    assert projection.read(older_week, older["published_at"]) == prior
    assert projection.drain(limit=1) == []

    calendar_clock, changed = store.save_trading_calendar(
        2025, base_holidays | {older_week}, calendar_evidence
    )
    assert changed
    assert projection.read(older_week, calendar_clock) is None
    assert projection.read(newer_week, calendar_clock)["version"] == newer["version"]
    [calendar_result] = projection.drain(limit=1)
    assert calendar_result["week_start"] == older_week.isoformat()
    with_calendar = projection.read(
        older_week, calendar_result["projection"]["published_at"]
    )
    assert with_calendar["scope"]["sessions"] == with_roster["scope"]["sessions"][1:]
    assert with_calendar["scope"]["snapshot_id"] == "revised-roster"
    assert projection.read(older_week, roster_receipt["published_at"]) == with_roster
    assert projection.drain(limit=1) == []
