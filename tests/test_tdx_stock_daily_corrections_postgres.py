"""Real PostgreSQL coverage using a fresh, disposable local cluster."""

import os
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.storage.tdx_daily_pg import (
    PRIMARY_SOURCE,
    SQL_DIR,
    Bar,
    Batch,
    Counts,
    write_batch,
)
from market_data_foundation.storage.tdx_p0 import (
    DAILY_CORRECTIONS_SQL,
    PgStore,
    install_publication_visibility,
)
from scripts.install_tdx_stock_daily_correction_access import install

pytestmark = pytest.mark.postgres_integration


def test_daily_corrections_follow_actual_batch_publications():
    dsn = os.getenv("MDF_TDX_DAILY_CORRECTIONS_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")
    with psycopg.connect(dsn, autocommit=True) as owner:
        assert owner.info.user == "nobody"
        assert owner.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        owner.execute("CREATE ROLE odin_dba; CREATE ROLE unrelated_reader")
        owner.execute(
            "CREATE SCHEMA mdf_stock; GRANT USAGE ON SCHEMA mdf_stock TO odin_dba"
        )
        for script in ("001_current.sql", "006_p0.sql", "007_p0_publication.sql"):
            owner.execute((SQL_DIR / script).read_text())
        assert owner.execute("SHOW track_commit_timestamp").fetchone() == ("on",)
        install_publication_visibility(owner)
        with owner.transaction(force_rollback=True):
            owner.execute("CREATE ROLE correction_installer")
            owner.execute("ALTER SCHEMA mdf_stock OWNER TO correction_installer")
            owner.execute("ALTER SCHEMA mdf_tdx_daily OWNER TO correction_installer")
            owner.execute("SET LOCAL ROLE correction_installer")
            with pytest.raises(
                ContractError, match="tdx_stock_daily_correction_storage_read_required"
            ):
                install(owner)
            assert owner.execute(
                """SELECT to_regprocedure(
                       'mdf_stock.daily_corrections_at(
                           timestamptz,integer,text,date,date,text,integer,integer)'
                   ) IS NULL"""
            ).fetchone() == (True,)
        install(owner)
        install(owner)

        def batch(name, second, close, volume):
            clock = datetime(2026, 11, 1, 8, tzinfo=UTC) + timedelta(seconds=second)
            same_day = date(2026, 10, 30)
            evidence = dict(
                request_index=0,
                received_at=clock.isoformat(),
                line_sha256="a" * 64,
                wire_sha256="b" * 64,
                request_sha256="c" * 64,
                projection_sha256="d" * 64,
            )
            return Batch(
                name,
                PRIMARY_SOURCE,
                clock,
                clock,
                (Bar(1, "601086", same_day, (1000, 2000, 900, close, volume, 1000)),),
                {"1:601086": [evidence]},
                True,
                True,
                same_day,
                same_day,
            )

        def query(conn, cutoff, field=None, offset=0, limit=1000):
            return conn.execute(
                """SELECT field,old_value,new_value,unit,old_batch_id,new_batch_id,
                          old_available_at,new_available_at,available_at
                   FROM mdf_stock.daily_corrections_at(
                       %s,1,'601086','2026-10-30','2026-10-30',%s,%s,%s
                   )""",
                (cutoff, field, offset, limit),
            ).fetchall()

        def published(name):
            return owner.execute(
                "SELECT available_at FROM mdf_tdx_daily.p0_visible_batch_publications "
                "WHERE source=%s AND batch_id=%s",
                (PRIMARY_SOURCE, name),
            ).fetchone()[0]

        store = PgStore(lambda: psycopg.connect(dsn, autocommit=True))
        try:
            initial = batch("initial", 0, 1100, 10)
            owner.execute(
                DAILY_CORRECTIONS_SQL.read_text().replace(
                    "mdf_tdx_daily.p0_visible_batch_publications",
                    "mdf_tdx_daily.p0_batch_publications",
                )
            )
            with pytest.raises(
                ContractError, match="tdx_p0_daily_corrections_upgrade_required"
            ):
                store.write(initial)
            assert owner.execute(
                "SELECT count(*) FROM mdf_tdx_daily.source_refresh_batches"
            ).fetchone() == (0,)
            install(owner)
            assert store.write(initial) == Counts(new=1)
            assert store.write(batch("confirm", 2, 1100, 10)) == Counts(unchanged=1)
            assert store.write(batch("first-correction", 4, 1300, 20)) == Counts(
                changed=1
            )
            delayed = batch("pending-second-correction", 6, 1300, 15)
            assert write_batch(owner, delayed, independent_instruments=True) == Counts(
                changed=1
            )
            assert store.write(batch("out-of-date", 3, 1200, 30)) == Counts(blocked=1)
            t0, t1 = published("initial"), published("first-correction")

            with psycopg.connect(dsn, autocommit=True) as reader:
                reader.execute("SET ROLE odin_dba")
                assert query(reader, t1 - timedelta(microseconds=1)) == []
                rows = query(reader, t1)
                assert [r[:4] for r in rows] == [
                    ("close", 1100, 1300, "0.001 CNY"),
                    ("volume", 10, 20, "hand"),
                ]
                assert all(
                    r[4:] == ("initial", "first-correction", t0, t1, t1) for r in rows
                )
                assert query(reader, t1, offset=1, limit=1) == rows[1:]
                assert query(reader, t1, "close") == rows[:1]
                assert query(reader, datetime.now(UTC)) == rows
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute("SELECT * FROM mdf_tdx_daily.bars_daily_corrections")
                with pytest.raises(psycopg.errors.InvalidParameterValue):
                    query(reader, t1, "not-a-field")
                assert store.write(delayed) == Counts(changed=1, replay=True)
                t2 = published("pending-second-correction")
                assert query(reader, t2 - timedelta(microseconds=1)) == rows
                assert query(reader, t2) == [
                    (
                        "volume",
                        20,
                        15,
                        "hand",
                        "first-correction",
                        "pending-second-correction",
                        t1,
                        t2,
                        t2,
                    ),
                    *rows,
                ]
                reader.execute("RESET ROLE")
                reader.execute("GRANT USAGE ON SCHEMA mdf_stock TO unrelated_reader")
                reader.execute("SET ROLE unrelated_reader")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    query(reader, t2)
        finally:
            store.close_writer()
