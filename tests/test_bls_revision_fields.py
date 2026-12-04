"""Check the additive BLS migration against the actual history reader."""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from market_data_foundation.historical.bls_revision_fields import (
    migration_sql,
    revision_fields,
)
from market_data_foundation.historical.bls_timeseries_profile import (
    EMPLOYMENT_PROFILE,
    JOLTS_PROFILE,
    PPI_PROFILE,
)
from market_data_foundation.historical.cpi_timeseries_store import (
    PostgresTimeSeriesStore,
)

_PROFILES = (PPI_PROFILE, EMPLOYMENT_PROFILE, JOLTS_PROFILE)
_FIRST = datetime(2024, 4, 10, 12, tzinfo=UTC)
_SECOND = _FIRST + timedelta(days=7)
_PENDING = _SECOND + timedelta(days=7)
_RELEASES = (_FIRST, _SECOND, _PENDING)


def test_published_bls_migration_uses_the_store_column_definitions():
    sql_file = Path(__file__).resolve().parents[1] / (
        "scripts/sql/bls-revision-fields-r1.sql"
    )
    assert sql_file.read_text(encoding="utf-8") == migration_sql()


def _seed(conn, profile):
    series = profile.series_ids[0]
    extra = (
        {"net_changes": {"1": "-1.25", "3": "200", "6": "0", "12": "9"}},
        {"net_changes": {"1": "0", "3": None, "6": "NaN", "12": "10.5"}},
        {"net_changes": {"1": "not a number"}},
    )
    notes = ([{}, {"code": "p"}], [{"code": "R"}], [{"code": ["P"]}])
    for i, observed in enumerate(_RELEASES):
        batch = f"fixture-{i}"
        conn.execute(
            f"INSERT INTO {profile.schema}.batches VALUES (%s,%s,%s,%s,0)",
            (batch, str(i) * 64, observed, Jsonb({})),
        )
        conn.execute(
            f"INSERT INTO {profile.schema}.revisions "
            "(series_id,month,revision,observed_at,batch_id,index_value,"
            "provider_extra,footnotes,available_at) "
            "VALUES (%s,'2024-03-01',%s,%s,%s,%s,%s,%s,%s)",
            (
                series,
                i + 1,
                observed,
                batch,
                100 + i,
                Jsonb(extra[i]),
                Jsonb(notes[i]),
                observed + timedelta(minutes=1) if i < 2 else None,
            ),
        )
    return series


@pytest.mark.postgres_integration
def test_bls_existing_schema_history_and_new_revision_columns():
    dsn = os.environ.get("MDF_BLS_REVISION_FIELDS_TEST_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL database")
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.info.dbname.startswith("mdf_bls_fields_test_")
        with conn.transaction(force_rollback=True):
            stores = {}
            for profile in _PROFILES:
                assert conn.execute(
                    "SELECT to_regnamespace(%s)", (profile.schema,)
                ).fetchone() == (None,)
                store = PostgresTimeSeriesStore(conn, None, profile=profile)
                store.ensure_schema()
                fields = revision_fields(profile)
                remove = ", ".join(f"DROP COLUMN {field}" for field in fields)
                conn.execute(f"ALTER TABLE {profile.schema}.revisions {remove}")
                store.ensure_schema()
                stores[profile.schema] = (store, _seed(conn, profile))

            second_at = _SECOND + timedelta(minutes=1)
            cases = (
                (second_at - timedelta(microseconds=1), "available"),
                (second_at, "available"),
                (_PENDING + timedelta(minutes=1), "available"),
                (_SECOND, "observed"),
                (None, "observed"),
            )

            def history():
                return {
                    schema: [
                        store.read_range((series,), "2024-03", "2024-03", cutoff, mode)
                        for cutoff, mode in cases
                    ]
                    for schema, (store, series) in stores.items()
                }

            before = history()
            for rows in before.values():
                assert [row[0]["revision"] if row else None for row in rows] == [
                    1,
                    2,
                    None,
                    2,
                    3,
                ]

            conn.execute(migration_sql())
            conn.execute(migration_sql())
            for profile in _PROFILES:
                stores[profile.schema][0].ensure_schema()
            assert history() == before

            for profile in (PPI_PROFILE, JOLTS_PROFILE):
                assert conn.execute(
                    "SELECT provider_preliminary, provider_revised "
                    f"FROM {profile.schema}.revisions ORDER BY revision"
                ).fetchall() == [(True, None), (None, True), (None, None)]
            for profile in (EMPLOYMENT_PROFILE, JOLTS_PROFILE):
                assert conn.execute(
                    "SELECT bls_net_1m, bls_net_3m, bls_net_6m, bls_net_12m "
                    f"FROM {profile.schema}.revisions ORDER BY revision"
                ).fetchall() == [
                    (Decimal("-1.25"), Decimal("200"), Decimal("0"), Decimal("9")),
                    (Decimal("0"), None, None, Decimal("10.5")),
                    (None, None, None, None),
                ]
