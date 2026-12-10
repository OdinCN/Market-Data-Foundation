from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.pq import TransactionStatus

from market_data_foundation.web import tdx_corporate_actions_api as api


def test_corporate_actions_http_keeps_native_numeric_literals(monkeypatch):
    statements = []
    body = '{"rows":[{"C1":0.10000000000000000000000001}],"provider_requests":0}'

    @contextmanager
    def read_transaction():
        yield

    reader = SimpleNamespace(
        info=SimpleNamespace(transaction_status=TransactionStatus.IDLE),
        transaction=read_transaction,
        execute=statements.append,
    )

    @contextmanager
    def connect():
        yield reader

    def query(connection, schema, security_id, cutoff, version):
        assert connection is reader
        assert statements == ["SET TRANSACTION READ ONLY"]
        assert (schema, security_id, cutoff, version) == (
            "fixture",
            "stock:sh600519",
            datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
            None,
        )
        return body

    monkeypatch.setattr(api, "query_retained", query)
    app = FastAPI()
    app.include_router(api.corporate_actions_router(connect, "fixture"))
    with TestClient(app) as client:
        response = client.get(
            "/api/r5/tdx/corporate-actions/query",
            params={
                "security_id": "stock:sh600519",
                "as_of": "2026-12-07T18:00:00+08:00",
            },
        )
    assert response.status_code == 200
    assert response.text == body


def test_corporate_actions_rejects_wrong_market_without_connecting():
    def connect():
        raise AssertionError("wrong market must be rejected before connecting")

    app = FastAPI()
    app.include_router(api.corporate_actions_router(connect, "fixture"))
    with TestClient(app) as client:
        response = client.get(
            "/api/r5/tdx/corporate-actions/query",
            params={"security_id": "stock:sz600519"},
        )
    assert response.status_code == 400
    assert response.json() == {"detail": "invalid_security_identity"}


@pytest.mark.parametrize(
    "security",
    ["stock:sh603001", "stock:sz002999", "stock:bj920656"],
)
def test_corporate_actions_accepts_valid_identity_and_v100_pin(monkeypatch, security):
    version = "tdx-gbbq-v100-" + "a" * 64
    statements = []

    @contextmanager
    def transaction():
        yield

    @contextmanager
    def connect():
        yield SimpleNamespace(
            info=SimpleNamespace(transaction_status=TransactionStatus.IDLE),
            transaction=transaction,
            execute=statements.append,
        )

    def query(connection, schema, security_id, cutoff, pinned):
        assert statements == ["SET TRANSACTION READ ONLY"]
        assert (security_id, pinned) == (security, version)
        return '{"coverage":"source_no_events","provider_requests":0,"rows":[]}'

    monkeypatch.setattr(api, "query_retained", query)
    app = FastAPI()
    app.include_router(api.corporate_actions_router(connect, "fixture"))
    with TestClient(app) as client:
        response = client.get(
            "/api/r5/tdx/corporate-actions/query",
            params={
                "security_id": security,
                "as_of": "2026-12-07T18:00:00+08:00",
                "version": version,
            },
        )
    assert response.status_code == 200
    assert response.json() == {
        "coverage": "source_no_events",
        "provider_requests": 0,
        "rows": [],
    }
