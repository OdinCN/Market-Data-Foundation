"""Deterministic policy, identity and HTTP parser tests; no database or network."""

import json
from contextlib import contextmanager
from datetime import UTC, date, datetime

import pytest
from starlette.requests import Request

from market_data_foundation.historical.etf_kline import EtfKline, public_bar
from market_data_foundation.web.tdx_etf_kline_api import etf_kline_router

NOW = datetime(2026, 5, 11, 10, tzinfo=UTC)


def invoke(router, path, query=""):
    endpoint = next(r.endpoint for r in router.routes if r.path == path)
    result = endpoint(
        Request(dict(type="http", query_string=query.encode(), headers=[]))
    )
    return result.status_code, json.loads(result.body)


class Store:
    def catalog(self, cutoff, fixed):
        assert cutoff == NOW
        return fixed or "synthetic-roster"

    def page(self, **params):
        self.params = params
        return dict(
            rows=[],
            total=0,
            version="synthetic-week" if params["period"] == "1w" else params["version"],
        )

    def schedule(self, *params):
        return dict(open_sessions=0, unknown_days=0, unclosed_sessions=0)

    def instruments(self, *params):
        return dict(rows=[], total=0, version=None)


@pytest.fixture
def router():
    store = Store()

    @contextmanager
    def read():
        yield EtfKline(store, lambda: NOW)

    return etf_kline_router(read_session=read)


def test_route_defaults_aliases_and_zero_upstream_even_with_legacy_false(router):
    status, day = invoke(router, "/api/r5/tdx/etf/daily/query", "local_only=false")
    assert status == 200 and day["period"] == "1d" and day["local_only"] is True
    assert day["provider_requests"] == 0 and day["version"] is None
    status, week = invoke(router, "/api/r5/tdx/etf/weekly/query")
    alias, primary = invoke(router, "/api/r5/tdx/etf/daily/query", "period=week")
    assert status == alias == 200
    assert primary["coverage"]["historical_membership"] == "UNKNOWN"
    assert week["coverage"] is None
    assert week["execution_scope"] is week["execution_request_id"] is None
    assert "execution_scope" not in primary and "execution_request_id" not in primary
    assert primary["period"] == week["period"] == "1w"
    assert primary["version"] == week["version"]
    assert week["missing"]["assessed"] is False


@pytest.mark.parametrize(
    "query",
    [
        "market=1&instrument=ABC123",
        "instrument=519990",
        "market=2",
        "security_type=index",
        "period=month",
        "period=1w&period=1d",
        "as_of=2026-05-11T10:00:00",
        "as_of=",
        "version=",
        "catalog_version=",
        "order=bad",
        "offset=-1",
        "limit=0",
        "limit=10001",
        "period=1w&limit=1001",
        "basis=adjusted",
        "request_id=unverified",
        "directory_versions=unverified",
        "start=2026-05-11",
        "start=2026-05-12&end=2026-05-11",
        "period=1w&day=2026-05-11&start=2026-05-12",
        "local_only=bad",
        "missing_limit=0",
    ],
)
def test_reject_unverified_identity_inputs_and_unsupported_contracts(router, query):
    status, body = invoke(router, "/api/r5/tdx/etf/daily/query", query)
    assert status == 400 and body["provider_requests"] == 0


def test_missing_capability_and_exception_messages_are_classified():
    status, body = invoke(etf_kline_router(), "/api/r5/tdx/etf/daily/query")
    assert status == 503 and body["classification"] == "tdx_etf_reader_not_assembled"

    @contextmanager
    def failed():
        raise RuntimeError("synthetic-private-detail-must-not-escape")
        yield

    status, body = invoke(
        etf_kline_router(read_session=failed), "/api/r5/tdx/etf/daily/query"
    )
    assert status == 503 and body == dict(
        classification="tdx_etf_read_unavailable", provider_requests=0
    )


def test_only_evidenced_native_units_convert_and_market_identity_is_not_index():
    row = dict(
        version_identity="synthetic",
        market=0,
        instrument="519990",
        trading_day=date(2026, 5, 8),
        available_at=NOW,
        open_native=4010,
        high_native=4020,
        low_native=4000,
        close_native=4015,
        volume_native=123,
        amount_native=987000,
        native_price_unit="0.001 CNY",
        native_volume_unit="lot",
        native_amount_unit="0.001 CNY",
    )
    projected = public_bar(row, "1d")
    assert projected["security_id"] == "etf:sz519990"
    assert projected["prices"]["close"] == "4.015"
    assert projected["volume_lots"] == 123 and projected["volume_shares"] == 12300
    assert projected["amount_yuan"] == "987"
    unverified = public_bar(row | dict(native_price_unit=None), "1d")
    assert unverified["economic_units"] == "UNVERIFIED" and "prices" not in unverified


def test_host_catalog_admission_and_readonly_session(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from functools import partial

    from market_data_foundation.historical.etf_kline_contract import DEFINITION, PREFIX
    from tests.test_cpi_timeseries_web_host import client, setup

    store = Store()
    store.has_data = lambda cutoff: True
    app, *_ = setup(
        tmp_path,
        monkeypatch,
        etf_kline_read_session=partial(nullcontext, EtfKline(store, lambda: NOW)),
    )
    with client(app) as http:
        response = http.get(PREFIX + "/query")
        assert response.status_code == 200
        assert response.json()["provider_requests"] == 0
        assert http.get(PREFIX + "/help").status_code == 200
        package = http.get("/api/r5/packages/tdx").json()
        asset = next(
            a for a in package["assets"] if a["identity"] == DEFINITION.identity
        )
        revision = asset["revisions"][0]
        assert revision["local_read"]["allowed"] is True
        assert all(
            revision[action]["allowed"] is False
            for action in ("collect", "plan", "upstream_read")
        )
        assert "etf_daily_candidate" in package["configuration_readonly_capability_ids"]
        assert (
            http.request("GET", PREFIX + "/query", content=b"body").status_code == 400
        )
        assert http.post(PREFIX + "/query", json={}).status_code in (403, 405)


def test_session_sets_readonly_repeatable_snapshot_and_timeout_before_reads():
    from contextlib import nullcontext

    from market_data_foundation.historical.etf_kline_postgres import etf_kline_session

    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def transaction(self):
            return nullcontext()

        def execute(self, statement):
            calls.append(statement)
            return self

        def fetchone(self):
            return (NOW,)

    with etf_kline_session("mdf_fund_fixture", connector=Connection)() as service:
        assert service.clock() == NOW
    assert calls == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SET LOCAL statement_timeout = '15s'",
        "SELECT transaction_timestamp()",
    ]


def test_week_compatibility_accepts_one_sided_bound_and_false_latest(router):
    status, body = invoke(
        router,
        "/api/r5/tdx/etf/weekly/query",
        "start=2026-05-04&latest=false&local_only=false",
    )
    assert status == 200 and body["period"] == "1w"
    assert "calendar" not in body and body["provider_requests"] == 0
    assert invoke(router, "/api/r5/tdx/etf/weekly/query", "latest=true")[0] == 400
