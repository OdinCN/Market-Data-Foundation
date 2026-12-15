"""Synthetic multi-week recovery in a dedicated, empty PG18 socket database."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Event
from time import monotonic

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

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
    FAMILY,
    StockWeeklyProjector,
    install,
)

pytestmark = pytest.mark.postgres_integration
SYMBOLS = [f"0037{i:02d}" for i in range(20)]
WEEKS = [date(2025, 5, 12) + timedelta(weeks=i) for i in range(6)]
RECHECK, CORRECTED, LATEST = WEEKS[-3:]
TICK = timedelta(microseconds=1)


@pytest.fixture
def isolated_store(monkeypatch):
    dsn = os.getenv("MDF_DOT_WEEKLY_TEST_DSN")
    if not dsn:
        pytest.skip("requires a dedicated empty PG18 socket database")
    params = conninfo_to_dict(dsn)
    for key in (
        "PGSERVICE",
        "PGHOSTADDR",
        "MDF_TDX_STOCK_STATUS_FILE",
        "MDF_TDX_STOCK_STATUS_SHA256",
    ):
        monkeypatch.delenv(key, raising=False)
    if not (
        params.get("host", "").startswith("/")
        and "," not in params["host"]
        and not {"hostaddr", "service"}.intersection(params)
        and params.get("user") == "market_data_foundation_dev"
        and params.get("dbname") == "mdf_dot_weekly_c"
    ):
        pytest.fail("disposable local weekly test DSN required")

    def connector():
        conn = psycopg.connect(dsn, autocommit=True)
        if not conn.execute(
            """SELECT current_database()='mdf_dot_weekly_c'
                AND current_user='market_data_foundation_dev'
                AND current_setting('is_superuser')='off'
                AND inet_server_addr() IS NULL
                AND current_setting('server_version_num')::int / 10000 = 18
                AND current_setting('track_commit_timestamp')='on'"""
        ).fetchone()[0]:
            conn.close()
            pytest.fail("disposable weekly test database failed preflight")
        return conn

    with connector() as conn:
        if conn.execute("SELECT to_regnamespace('mdf_tdx_daily')").fetchone()[0]:
            pytest.fail("test database is not empty")
        for name in (
            "001_current",
            "006_p0",
            "007_p0_publication",
            "010_trading_calendar",
        ):
            conn.execute((SQL_DIR / f"{name}.sql").read_text())
        install_publication_visibility(conn)
        install(conn)
    store = PgStore(connector)
    store.save_trading_calendar(
        2025, {date(2025, 1, 1)}, {"source": "sse_annual_notice"}
    )
    return store


def roster(store, name, *, removed=False):
    clock = datetime.now(UTC)
    friday = (LATEST + timedelta(days=4)).isoformat()
    members = []
    for code in SYMBOLS:
        evidence = dict(listing_date="2020-01-01", valid_through=friday)
        if removed and code == SYMBOLS[-1]:
            evidence.update(delist_date=LATEST.isoformat())
        members.append(
            dict(market=0, instrument=code, name="fixture", evidence=evidence)
        )
    store.save_universe(
        dict(
            snapshot_id=name,
            observed_at=clock,
            available_at=clock,
            details=dict(
                markets=[{"state": "COMPLETE"}] * 3,
                valid_through=friday,
                roster_kind="exchange_lifecycle",
            ),
            members=members,
        )
    )
    return clock


def publish(store, weeks, *, revised=False):
    now = datetime.now(UTC)
    bars = []
    # One batch confirms unchanged earlier days, corrects 19 Friday volumes
    # and introduces a new week whose last symbol has no trade.
    for week in weeks:
        for offset in range(5):
            for code in SYMBOLS:
                if week == LATEST and code == SYMBOLS[-1]:
                    continue
                correction = (
                    revised
                    and week == CORRECTED
                    and offset == 4
                    and code != SYMBOLS[-1]
                )
                values = (1200, 1500, 1100, 1300, 10 + int(correction), 11700)
                bars.append(Bar(0, code, week + timedelta(days=offset), values))
    proof = {
        f"0:{code}": [
            dict(
                request_index=i,
                received_at=now.isoformat(),
                line_sha256="a" * 64,
                wire_sha256="b" * 64,
                request_sha256="c" * 64,
                projection_sha256="d" * 64,
            )
        ]
        for i, code in enumerate(SYMBOLS)
    }
    batch = Batch(
        "revision" if revised else "first",
        PRIMARY_SOURCE,
        now,
        now,
        tuple(bars),
        proof,
        True,
        True,
        bars[0].trading_day,
        bars[-1].trading_day,
    )
    with store.connector() as conn:
        write_batch(conn, batch, independent_instruments=True)
        with conn.transaction():
            evidence = store._register_publication(conn, batch)
        committed, _ = tdx_kline_visibility.seal(
            conn, P0_SCHEMA, P0_COMMIT_FAMILY, evidence
        )
    return committed


def test_multiweek_retry_and_concurrent_rollover(isolated_store, monkeypatch):
    store = isolated_store
    with store.connector() as conn:
        conn.execute((SQL_DIR / "015_stock_weekly_proof.sql").read_text())
        conn.execute((SQL_DIR / "017_stock_weekly_publication_basis.sql").read_text())
    projector = StockWeeklyProjector(store)
    roster(store, "first")
    publish(store, WEEKS[:-1])
    assert len(store.refresh_derived_weeks(CORRECTED)) == 5
    before = datetime.now(UTC)
    old = {week: projector.read(week, before) for week in WEEKS[:-1]}
    revised = publish(store, WEEKS[-3:], revised=True)
    for week in WEEKS[:-3]:
        assert projector.read(week, revised) == old[week]
    for week in WEEKS[-3:]:
        assert projector.read(week, revised) is None

    # Simulate interruption just after the second weekly COMMIT. The next
    # standalone local drain must keep both versions and finish the third.
    original_seal = tdx_kline_visibility.seal
    committed = []

    def interrupt(conn, schema, family, version):
        assert family == FAMILY
        committed.append(version)
        if len(committed) == 2:
            raise InterruptedError
        return original_seal(conn, schema, family, version)

    with monkeypatch.context() as patch:
        patch.setattr(tdx_kline_visibility, "seal", interrupt)
        with pytest.raises(InterruptedError):
            store.refresh_derived_weeks(LATEST)

    [resumed] = projector.drain()
    assert resumed["week_start"] == RECHECK.isoformat()
    assert projector.drain() == []
    after = datetime.now(UTC)
    initial = projector.read(LATEST, after)
    assert initial["version"] == committed[0] and initial["total"] == 20
    rechecked = projector.read(RECHECK, after)
    assert rechecked["version"] != old[RECHECK]["version"]
    assert rechecked["rows"] == old[RECHECK]["rows"]
    fixed = projector.read(CORRECTED, after)
    assert fixed["version"] == committed[1]
    assert fixed["rows"] == [
        dict(row, volume=51 if row["instrument"] != SYMBOLS[-1] else 50)
        for row in old[CORRECTED]["rows"]
    ]
    for week, result in ((RECHECK, rechecked), (CORRECTED, fixed), (LATEST, initial)):
        visible = result["published_at"]
        assert revised <= result["source_cutoff"] <= visible
        assert projector.read(week, visible - TICK) is None
        assert projector.read(week, visible) == result
    for week in WEEKS[:-1]:
        assert projector.read(week, before) == old[week]

    changed = roster(store, "second", removed=True)
    assert projector.read(LATEST, changed) is None
    entered, release = Event(), Event()
    original_publish = StockWeeklyProjector._publish

    def hold(self, conn, cur, week, *args):
        assert week == LATEST
        entered.set()
        assert release.wait(5)
        return original_publish(self, conn, cur, week, *args)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(StockWeeklyProjector, "_publish", hold)
        first = pool.submit(store.refresh_derived_weeks)
        try:
            assert entered.wait(5)
            second = pool.submit(projector.refresh, LATEST)
            end = monotonic() + 3
            with store.connector() as conn:
                while not conn.execute(
                    """SELECT EXISTS(
                        SELECT FROM pg_locks WHERE locktype='advisory' AND NOT granted
                        AND classid=721606 AND objid=%s)""",
                    (LATEST.toordinal(),),
                ).fetchone()[0]:
                    assert monotonic() < end
        finally:
            release.set()
        [receipt] = first.result()
        assert receipt["projection"] == second.result()
    current = projector.read(LATEST, datetime.now(UTC))
    assert current["total"] == 19 and current["version"] != initial["version"]
    assert {row["instrument"] for row in current["rows"]} == set(SYMBOLS[:-1])
    assert projector.read(LATEST, after) == initial
    assert store.refresh_derived_weeks() == []
    with store.connector() as conn:
        assert conn.execute(
            """SELECT count(*),count(e.committed_at),count(e.independently_observed_at)
            FROM mdf_tdx_daily.stock_derived_weekly_generation g
            JOIN mdf_tdx_daily.kline_commit_evidence e ON e.version_id=g.version
            WHERE e.family=%s""",
            (FAMILY,),
        ).fetchone() == (9, 9, 9)
