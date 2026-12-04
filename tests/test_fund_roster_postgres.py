"""Opt-in disposable SQL compatibility; never use a LAN database for this test."""

from contextlib import nullcontext
from functools import partial
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import InsufficientPrivilege
from test_index_official_directory_postgres import (
    READ_ROLE,
    SCHEMA,
)
from test_index_official_directory_postgres import (
    catalog_conn as catalog_conn,
)

from market_data_foundation.historical.fund_roster import FundRosterReader
from market_data_foundation.historical.fund_roster_contract import PREFIX
from market_data_foundation.historical.fund_roster_postgres import PostgresFundStore
from market_data_foundation.web.fund_roster_api import fund_roster_router
from tests.fund_roster_fixture import ID, REVISED, TICK

pytestmark = pytest.mark.postgres_integration


@pytest.fixture
def fund_conn(catalog_conn):
    conn = catalog_conn
    conn.execute("RESET ROLE")
    conn.execute(
        Path(__file__)
        .with_name("fixtures")
        .joinpath("fund_roster_read.sql")
        .read_text()
    )
    conn.execute(f"GRANT USAGE ON SCHEMA mdf_fund_fixture TO {READ_ROLE}")
    conn.execute(
        f"GRANT SELECT ON ALL TABLES IN SCHEMA mdf_fund_fixture TO {READ_ROLE}"
    )
    conn.execute(f"SET LOCAL ROLE {READ_ROLE}")
    return conn


def test_existing_public_functions_and_official_alias_at_history_boundary(fund_conn):
    service = FundRosterReader(PostgresFundStore(fund_conn, "mdf_fund_fixture", SCHEMA))
    before = service.query(as_of=REVISED - TICK)
    at = service.query(as_of=REVISED)
    assert before["version"] == at["version"] == "fund-a"
    assert before["rows"][0]["index_link"]["official_id"] is None
    assert at["rows"][0]["index_link"]["official_id"] == ID.replace("csi", "sse")
    assert at["compatibility"] == "classified_members_at"
    assert at["rows"][0]["member_evidence"][0]["raw_exchange_type"] == "synthetic-etf"
    with pytest.raises(InsufficientPrivilege):
        with fund_conn.transaction():
            fund_conn.execute("DELETE FROM mdf_fund_fixture.member_evidence")


def test_missing_subtype_function_uses_same_provider_legacy_projection(fund_conn):
    fund_conn.execute("RESET ROLE")
    fund_conn.execute(
        "DROP FUNCTION mdf_fund_fixture.classified_members_at(timestamptz,text)"
    )
    fund_conn.execute(f"SET LOCAL ROLE {READ_ROLE}")
    result = FundRosterReader(
        PostgresFundStore(fund_conn, "mdf_fund_fixture", SCHEMA)
    ).query(as_of=REVISED)
    assert result["compatibility"] == "members_at"
    row = result["rows"][0]
    assert row["management_style"] == []
    assert row["tracking_target"] is None
    assert row["limit_20pct_status"] == "unknown"
    assert result["provider_requests"] == 0


def test_http_full_detail_and_actual_server_future_exception(fund_conn):
    service = FundRosterReader(PostgresFundStore(fund_conn, "mdf_fund_fixture", SCHEMA))
    app = FastAPI()
    app.include_router(fund_roster_router(read_session=partial(nullcontext, service)))
    with TestClient(app) as http:
        pins = dict(
            version="fund-a", as_of=REVISED.isoformat(), index_snapshot_id="directory-a"
        )
        full = http.get(PREFIX + "/query", params=pins).json()
        assert full["projection"] == "full"
        response = http.get(
            PREFIX + "/query",
            params=pins
            | dict(projection="detail", market=1, instrument="519990", limit=1),
        )
        assert response.status_code == 200
        (row,) = response.json()["rows"]
        assert row["classification_groups"] and row["tdx_reference_evidence"]
        assert row["turnaround_evidence"]["status"] == "yes"
        # Keep the rejected function call inside a disposable savepoint.
        with fund_conn.transaction(force_rollback=True):
            bad = http.get(
                PREFIX + "/query",
                params=dict(version="not-yet-published", as_of=REVISED.isoformat()),
            )
            assert bad.status_code == 400
            assert bad.json() == dict(
                classification="tdx_etf_version_unavailable", provider_requests=0
            )
