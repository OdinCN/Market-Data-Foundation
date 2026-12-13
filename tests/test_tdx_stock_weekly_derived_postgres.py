"""Commit and correction coverage on a disposable local PostgreSQL database."""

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


class CalendarFixtureStore(PgStore):
    def trading_calendar(self, *, as_of, start, end):
        days = (
            start + timedelta(days=index) for index in range((end - start).days + 1)
        )
        return {day: day.weekday() < 5 for day in days}


def test_projection_fails_closed_until_corrected_week_uses_the_new_source_commit():
    dsn = os.getenv("MDF_TDX_DERIVED_WEEKLY_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")

    def connector():
        conn = psycopg.connect(dsn, autocommit=True)
        assert conn.info.user == "nobody"
        assert conn.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        return conn

    week = date(2025, 11, 17)
    store = CalendarFixtureStore(connector)
    projection = StockWeeklyProjector(store)

    def publish(name, changed=False):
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

    with connector() as owner:
        for filename in ("001_current.sql", "006_p0.sql", "007_p0_publication.sql"):
            owner.execute((SQL_DIR / filename).read_text())
        install_publication_visibility(owner)
        assert projection.read(week, datetime.now(UTC)) is None
        install(owner)
        install(owner)
    with pytest.raises(
        ContractError, match="tdx_stock_derived_weekly_before_change_tracking"
    ):
        projection.refresh(week, source_cutoff=datetime(2025, 11, 22, tzinfo=UTC))
    store.save_universe(
        dict(
            snapshot_id="weekly-fixture",
            observed_at=datetime(2025, 11, 18, tzinfo=UTC),
            available_at=datetime(2025, 11, 18, tzinfo=UTC),
            details={
                "markets": [{"state": "COMPLETE"}] * 3,
                "valid_through": "2025-11-21",
            },
            members=[
                dict(
                    market=1,
                    instrument="605255",
                    name="fixture",
                    evidence={
                        "listing_date": "2020-01-01",
                        "valid_through": "2025-11-21",
                    },
                )
            ],
        )
    )
    old_source = publish("weekly-old-batch")
    assert projection.read(week, old_source) is None
    first = projection.refresh(week)
    original = projection.read(week, first["published_at"])
    assert original["total"] == 1
    assert original["rows"][0]["open"] == 2000
    assert original["rows"][0]["high"] == 3000
    assert original["provider_requests"] == 0
    assert projection.refresh(week)["version"] == first["version"]
    assert projection.drain() == []

    unchanged = publish("weekly-unchanged-batch")
    assert projection.read(week, unchanged)["version"] == first["version"]
    corrected = publish("weekly-corrected-batch", changed=True)
    assert projection.read(week, corrected) is None
    assert projection.read(week, first["published_at"]) == original
    [result] = projection.drain()
    refreshed = result["projection"]
    replacement = projection.read(week, refreshed["published_at"])
    assert replacement["rows"][0]["high"] == 4000
    assert replacement["rows"][0]["close"] == 3600
    assert replacement["version"] != first["version"]
    assert projection.read(week, first["published_at"]) == original
