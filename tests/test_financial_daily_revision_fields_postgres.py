"""Exercise in-place revision field promotion against disposable PostgreSQL."""

import os
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from market_data_foundation.historical.claims_source import ClaimsResponse
from market_data_foundation.historical.financial_daily import (
    DATASET_ID,
    DEFINITION_REVISION,
    digest,
)
from market_data_foundation.historical.financial_daily_origin import OriginSource
from market_data_foundation.historical.financial_daily_service import (
    FinancialDailyService,
)
from market_data_foundation.historical.financial_daily_store import (
    DDL,
    PREVIOUS_REVISION,
    REVISION,
    SECOND_REVISION,
    THIRD_REVISION,
    PostgresDailyStore,
)
from tests.test_financial_daily import AT, Control
from tests.test_financial_daily_origin import POLICY

pytestmark = pytest.mark.postgres_integration


def test_financial_revision_fields_upgrade_and_keep_historical_versions():
    dsn = os.getenv("MDF_FINANCIAL_FIELDS_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")

    class Raw:
        def put_verified(self, raw):
            return "synthetic://" + digest(raw)

    schema = "test_financial_daily_revision_fields"
    sid, at = "DFEDTARL", "2026-10-30"

    def batch(raw, observed):
        source = OriginSource(
            controls={"www.federalreserve.gov": Control()},
            transport=lambda _: ClaimsResponse(200, raw),
            clock=lambda: observed,
        )
        return source.fetch(sid, at, at)

    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.info.user == "nobody"
        assert conn.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)

        def old_schema(name, previous):
            conn.execute(f"CREATE SCHEMA {name}")
            for layout in (
                DDL,
                DDL.with_name("002_origin.sql"),
                DDL.with_name("003_credit.sql"),
            ):
                conn.execute(layout.read_text().replace("{s}", name))
                if layout == DDL and previous == PREVIOUS_REVISION:
                    break
                if layout.name == "002_origin.sql" and previous == SECOND_REVISION:
                    break
            conn.execute(
                f"INSERT INTO {name}.schema_metadata VALUES(true,%s,%s,%s)",
                (previous, DATASET_ID, DEFINITION_REVISION),
            )
            return PostgresDailyStore(conn, Raw(), schema=name)

        store = old_schema(schema, THIRD_REVISION)
        service = FinancialDailyService(store, None)

        def read(cutoff):
            result = service.query(at, at, selected=(sid,), as_of=cutoff)
            assert result["provider_requests"] == 0
            return result["rows"][0]

        original = store.save(batch(POLICY, AT))
        available = conn.execute(
            f"SELECT available_at FROM {schema}.revisions WHERE revision=1"
        ).fetchone()[0]
        before_upgrade = read(available)
        assert before_upgrade["policy_effective_date"] == "2026-09-17"

        assert store.migrate()["previous_revision"] == THIRD_REVISION
        assert store.migrate()["state"] == "already_prepared"
        assert read(available) == before_upgrade
        assert conn.execute(
            f"""SELECT policy_effective_date,semantic_identity,batch_id
                FROM {schema}.revisions WHERE revision=1"""
        ).fetchone() == (date(2026, 9, 17), "2026-09-17", original["batch_id"])

        amended_raw = POLICY.replace(b"September 17", b"September 16")
        amended = store.save(batch(amended_raw, AT + timedelta(seconds=1)))
        available2 = conn.execute(
            f"SELECT available_at FROM {schema}.revisions WHERE revision=2"
        ).fetchone()[0]
        assert read(available2 - timedelta(microseconds=1)) == before_upgrade
        amended_row = read(available2)
        assert amended_row["revision"] == 2
        assert amended_row["batch_id"] == amended["batch_id"]
        assert amended_row["value"] == before_upgrade["value"]
        assert amended_row["policy_effective_date"] == "2026-09-16"
        assert amended_row["provider_extra"]["semantic_identity"] == "2026-09-16"
        assert conn.execute(
            f"""SELECT policy_effective_date,semantic_identity
                FROM {schema}.revisions WHERE revision=2"""
        ).fetchone() == (date(2026, 9, 16), "2026-09-16")

        # An old writer after migration can still retain only the original JSON.
        conn.execute(
            f"""UPDATE {schema}.revisions
                SET policy_effective_date=NULL,semantic_identity=NULL
                WHERE revision=2"""
        )
        assert read(available2) == amended_row
        repeat = store.save(batch(amended_raw + b"\n", AT + timedelta(seconds=2)))
        assert repeat["saved_points"] == 0
        assert read(datetime.now(UTC)) == amended_row

        for suffix, previous in (("r1", PREVIOUS_REVISION), ("r2", SECOND_REVISION)):
            older = old_schema(f"{schema}_{suffix}", previous)
            assert older.migrate()["schema_revision"] == REVISION
        fresh = PostgresDailyStore(conn, Raw(), schema=f"{schema}_new")
        assert fresh.migrate()["schema_revision"] == REVISION
