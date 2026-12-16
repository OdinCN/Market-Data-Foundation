"""Synthetic transaction tests using the explicitly supplied retained Store.

These tests qualify the COMMIT boundary, not real index source coverage. The
native runtime source path and its SHA256 must be recorded by the runner.
"""

import importlib.util
import os
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from market_data_foundation.historical.index_kline_store import Store as PublicStore
from market_data_foundation.storage.tdx_index_projection_change import (
    bind,
    seal,
    snapshot,
)

pytestmark = pytest.mark.postgres_integration


def test_retained_store_real_commits_retries_rollback_bypasses_and_zero_releases():
    dsn = os.getenv("MDF_INDEX_PROJECTION_TEST_DSN")
    source = os.getenv("MDF_INDEX_STORE_SOURCE")
    if not dsn or not source:
        pytest.skip("requires disposable Unix PG18 and explicit retained Store source")
    spec = importlib.util.spec_from_file_location("isolated_index_store", source)
    runtime = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = runtime
    spec.loader.exec_module(runtime)
    schema = "mdf_p3_canonical_kernel_r1_index_projection_" + uuid4().hex[:12]

    def connect():
        conn = psycopg.connect(dsn, autocommit=True)
        assert conn.info.host.startswith("/tmp/")
        assert conn.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        assert conn.execute("SHOW server_version_num").fetchone()[0].startswith("18")
        return conn

    def clock(conn):
        return conn.execute("SELECT clock_timestamp()").fetchone()[0]

    store = runtime.Store(connect, schema)
    day = date(2026, 11, 16)

    reader = PublicStore(schema)

    def check(conn, cutoff, version, expected):
        args = dict(
            period="1d",
            cutoff=cutoff,
            start=day,
            end=day,
            official_ids=["synthetic:index"],
            security_ids=["index:1:009999"],
            source_version=version,
            source_run=None,
            upper=None,
            upper_at=None,
            latest=True,
            exact_sid=True,
            offset=0,
            limit=1,
        )
        page = reader.read(conn, args, slots=True)
        assert page.total == len(page.rows) == int(expected is not None)
        assert [r["source_version"] for r in page.rows] == (
            [expected] if expected else []
        )
        assert page.observed == ({day} if expected else set())
        assert len(reader.instruments(conn, args)) == page.total

    def committed(conn, publication):
        return conn.execute(
            sql.SQL(
                "SELECT pg_xact_commit_timestamp(xmin) FROM {} WHERE publication_id=%s"
            ).format(sql.Identifier(schema, "index_projection_change")),
            (publication,),
        ).fetchone()[0]

    def release(version):
        with connect() as conn:
            now = clock(conn)
        return runtime.Release(
            "synthetic:index",
            "index:1:009999",
            "1d",
            version,
            "synthetic://isolation-only",
            "a" * 64,
            now,
            "SYNTHETIC",
            (
                runtime.Bar(
                    day,
                    day,
                    None,
                    None,
                    Decimal(1),
                    Decimal(2),
                    Decimal(1),
                    Decimal(2),
                    None,
                    None,
                ),
            ),
            source_available_at=now,
        )

    with connect() as owner, connect() as witness:
        owner.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            ddl = Path(__file__).with_name("fixtures") / "index_native_read.sql"
            owner.execute(
                ddl.read_text().replace(
                    "__SCHEMA__", sql.Identifier(schema).as_string(owner)
                )
            )
            old = release("synthetic-old")
            assert store.publish(owner, (old,))
            check(witness, clock(witness), None, old.source_version)
            old_rows = store.execute(
                owner, "SELECT r::text,xmin::text FROM __SCHEMA__.index_kline_release r"
            )
            bind(owner, schema, enabled=True)
            bind(owner, schema, enabled=True)
            assert (
                store.execute(
                    owner,
                    "SELECT r::text,xmin::text FROM __SCHEMA__.index_kline_release r",
                )
                == old_rows
            )
            before = snapshot(witness, schema, clock(witness))
            assert not before["complete"] and before["events"] == []
            check(witness, clock(witness), None, old.source_version)
            new = release("synthetic-correction")
            with owner.transaction():
                decided = clock(owner)
                decision = dict(
                    publication_id="original-publish",
                    source_version=new.source_version,
                    decision_at=decided,
                    visible_at=decided,
                    decision="publish",
                    releases=1,
                    skipped_rows=0,
                )
                assert store.publish(owner, (new,), decision=decision)
                held = clock(witness)
                assert snapshot(witness, schema, held)["events"] == []
                check(owner, held, new.source_version, None)  # no physical clock
            published_at = committed(witness, decision["publication_id"])
            tick = timedelta(microseconds=1)
            for sealed in (False, True):
                if sealed:
                    seal(owner, schema)
                check(witness, published_at - tick, new.source_version, None)
                check(witness, published_at - tick, None, old.source_version)
                check(witness, published_at, None, new.source_version)
            after = clock(witness)
            published = snapshot(witness, schema, after)
            assert len(published["events"]) == 2
            assert all(
                datetime.fromisoformat(event["commit_at"]) > held
                for event in published["events"]
            )
            assert snapshot(witness, schema, held)["events"] == []
            assert not store.publish(owner, (new,), decision=decision)
            assert snapshot(witness, schema, after) == published
            for action in ("withdraw", "restore"):
                decided = clock(owner)
                event = dict(
                    decision,
                    publication_id="same-version-" + action,
                    decision=action,
                    decision_at=decided,
                    visible_at=decided,
                    releases=0,
                )
                with owner.transaction():
                    assert store.publish(owner, (), decision=event)
                    check(owner, clock(owner), new.source_version, None)
                at = committed(witness, event["publication_id"])
                prior = new.source_version if action == "withdraw" else None
                current = new.source_version if action == "restore" else None
                for sealed in (False, True):
                    if sealed:
                        seal(owner, schema)
                    check(witness, at - tick, new.source_version, prior)
                    check(witness, at, new.source_version, current)
                    check(witness, at, None, current or old.source_version)
                latest = snapshot(witness, schema, clock(witness))
                assert any(
                    row["publication_id"] == event["publication_id"]
                    and row["decision"] == action
                    for row in latest["events"]
                )
                assert snapshot(witness, schema, after) == published
            for route in (
                "tdx-index-kline-coverage-synthetic",
                "read-through:synthetic",
            ):
                assert store.publish(owner, (release(route),))
            seal(owner, schema)
            routes = {
                row["route"]
                for row in snapshot(witness, schema, clock(witness))["events"]
            }
            assert routes == {"canonical", "coverage", "read_through"}
            with pytest.raises(RuntimeError), owner.transaction():
                assert store.publish(owner, (release("synthetic-rolled-back"),))
                raise RuntimeError("isolation rollback")
            assert not any(
                row["source_version"] == "synthetic-rolled-back"
                for row in snapshot(witness, schema, clock(witness))["events"]
            )
            for statement in (
                "UPDATE __SCHEMA__.index_kline_bar SET close=1",
                "DELETE FROM __SCHEMA__.index_kline_release",
                "TRUNCATE __SCHEMA__.index_kline_ingest",
                "INSERT INTO __SCHEMA__.index_kline_empty "
                "VALUES (%s,DATE '2026-11-17')",
            ):
                with pytest.raises(psycopg.errors.RaiseException), owner.transaction():
                    store.execute(
                        owner, statement, (old.identity,) if "%s" in statement else None
                    )
            assert snapshot(witness, schema, after) == published
        finally:
            owner.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )
