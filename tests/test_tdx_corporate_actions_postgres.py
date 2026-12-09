"""Database regression for the GetGbbq as-of read contract."""

import hashlib
import os
from contextlib import contextmanager
from datetime import timedelta

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.storage import tdx_corporate_actions as gbbq
from market_data_foundation.storage import tdx_kline_visibility as visibility
from market_data_foundation.web.tdx_corporate_actions_api import (
    corporate_actions_router,
)

pytestmark = pytest.mark.postgres_integration


def test_getgbbq_pinned_and_as_of_survive_sealing_with_narrow_read_grants():
    dsn = os.getenv("MDF_TDX_GBBQ_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")

    body = '{"List":[{"Code":"sz123456","Time":"2026-01-05","Category":1,"C1":1}]}'
    digest = hashlib.sha256(body.encode()).hexdigest()
    security = "stock:sz123456"
    version = "tdx-gbbq-v0087-" + digest
    schema = "gbbq_asof_test"
    role = "gbbq_asof_reader"
    route = "/api/r5/tdx/corporate-actions/query"

    @contextmanager
    def read_connection():
        with psycopg.connect(dsn, autocommit=True) as reader:
            reader.execute("SET ROLE gbbq_asof_reader")
            reader.execute("SET default_transaction_read_only = on")
            assert reader.execute(
                """SELECT current_user,
                    has_table_privilege(
                        current_user, 'gbbq_asof_test.kline_commit_evidence', 'SELECT'
                    )"""
            ).fetchone() == (role, False)
            yield reader

    with psycopg.connect(dsn, autocommit=True) as owner:
        assert owner.info.user == "nobody"
        assert owner.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        assert owner.execute("SHOW track_commit_timestamp").fetchone() == ("on",)
        owner.execute("CREATE ROLE gbbq_asof_reader; CREATE SCHEMA gbbq_asof_test")
        gbbq.install(owner, schema)
        owner.execute("""
            GRANT USAGE ON SCHEMA gbbq_asof_test TO gbbq_asof_reader;
            GRANT SELECT ON gbbq_asof_test.tdx_corporate_action_snapshots
                TO gbbq_asof_reader;
            GRANT EXECUTE ON FUNCTION gbbq_asof_test.kline_visible_at(
                text, text, timestamptz
            ) TO gbbq_asof_reader
        """)
        app = FastAPI()
        app.include_router(corporate_actions_router(read_connection, schema))
        with TestClient(app) as client:

            def get(cutoff, pinned):
                params = {"security_id": security, "as_of": cutoff.isoformat()}
                if pinned:
                    params["version"] = version
                response = client.get(route, params=params)
                assert response.status_code == 200
                assert "commit_observed_at" not in response.json()
                assert response.json()["provider_requests"] == 0
                return response

            with owner.transaction():
                owner.execute(
                    """INSERT INTO gbbq_asof_test.tdx_corporate_action_snapshots
                       (version_id, security_id, source_code, raw_sha256, raw_payload,
                        sdk_version, sdk_commit, ledger_sha256, observed_from,
                        observed_through)
                       VALUES (%s, %s, 'sz123456', %s, %s,
                               'fixture', 'fixture', 'fixture',
                               'fixture', 'fixture')""",
                    (version, security, digest, body),
                )
                visibility.register(owner, schema, gbbq.EVIDENCE_FAMILY, version)
                in_flight = owner.execute("SELECT clock_timestamp()").fetchone()[0]
                assert get(in_flight, True).json()["rows"] == []

            commit, observed = owner.execute(
                "SELECT pg_xact_commit_timestamp(xmin), independently_observed_at "
                "FROM gbbq_asof_test.kline_commit_evidence"
            ).fetchone()
            assert commit is not None and observed is None
            earlier = commit - timedelta(microseconds=1)
            for pinned in (False, True):
                assert get(earlier, pinned).json()["rows"] == []
            unsealed = [get(commit, pinned) for pinned in (False, True)]
            assert all(v.json()["version"] == version for v in unsealed)
            assert all(v.json()["rows"][0]["C1"] == 1 for v in unsealed)

            sealed = visibility.seal(owner, schema, gbbq.EVIDENCE_FAMILY, version)
            assert sealed[0] == commit and sealed[1] > commit
            for pinned, before in zip((False, True), unsealed, strict=True):
                assert get(commit, pinned).content == before.content
                assert get(earlier, pinned).json()["rows"] == []
