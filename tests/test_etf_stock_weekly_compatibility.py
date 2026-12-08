"""Exercise real public readers and HTTP projections with synthetic retained facts."""

import socket
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, date, datetime

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql

from market_data_foundation.historical.etf_kline import EtfKline
from market_data_foundation.historical.etf_kline_postgres import PostgresEtfKlineStore
from market_data_foundation.historical.tdx_stock_weekly import (
    RETAINED_WEEKLY_FIELDS,
    StockWeekly,
)
from market_data_foundation.historical.tdx_stock_weekly_postgres import (
    PostgresStockWeekly,
    supplement_weekly_rows,
)
from market_data_foundation.web.tdx_daily_api import tdx_router
from market_data_foundation.web.tdx_etf_kline_api import etf_kline_router
from market_data_foundation.web.tdx_stock_weekly_api import stock_weekly_router

NOW = datetime(2042, 3, 8, tzinfo=UTC)
RECEIVED = "2042-03-07T09:10:11.123456789Z"
ROUNDED = datetime(2042, 3, 7, 9, 10, 11, 123457, tzinfo=UTC)
VERSION = "synthetic-weekly-compat"
SCHEMA = "mdf_p3_canonical_kernel_r1_weekly_fixture"
VALUES = dict(open=1234, high=1267, low=1200, close=1250, volume=19, amount=23456)
EXTRA = dict(
    raw_sha256="a" * 64,
    received_at=RECEIVED,
    sdk="synthetic-retained-sdk",
    source_event_time=None,
    source_request_offset=0,
    source_count=31,
    expected_sessions=["2042-03-03", "2042-03-07"],
    native_context="synthetic retained page context",
    native_context_reference="synthetic-reference",
    native_context_summary=dict(state="SYNTHETIC_CHECK", max_delta=dict(close=7)),
    price_qualification="SYNTHETIC_QUALIFICATION",
    bar_state="closed",
    daily_reconciliation=dict(
        state="SYNTHETIC_PARTIAL",
        missing_sessions=["2042-03-05"],
        native_minus_daily=dict(volume=-3),
    ),
    unrelated_private_metadata="must-never-be-projected",
)


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("compatibility tests may only use synthetic retained fixtures")

    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr("requests.Session.request", forbidden)


def native(family):
    row = dict(
        version_identity=VERSION,
        market=1,
        instrument="509991" if family == "etf" else "609991",
        trading_day=date(2042, 3, 7),
        week_start=date(2042, 3, 3),
        week_end=date(2042, 3, 7),
        received_at=ROUNDED,
        received_at_raw=RECEIVED,
        is_final=True,
        first_available_at=NOW,
        content_digest="b" * 64,
        native_price_unit="0.001 CNY",
        native_volume_unit="lot",
        native_amount_unit="0.001 CNY",
        **{k + "_native": v for k, v in VALUES.items()},
    )
    if family == "stock":
        row.update(source_trading_day=row["trading_day"], snapshot_available_at=NOW)
    else:
        row.update(
            source_native_day=row["trading_day"],
            available_at=NOW,
            publication_id="synthetic-publication",
        )
    return row


def detail(row, family):
    return dict(
        family=family,
        version_identity=row["version_identity"],
        market=row["market"],
        instrument=row["instrument"],
        trading_day=row["trading_day"],
        week_start=row["week_start"],
        week_end=row["week_end"],
        source_native_day=row.get("source_native_day", row.get("source_trading_day")),
        received_at=row["received_at"],
        is_final=row["is_final"],
        content_digest=row["content_digest"],
        extra=deepcopy(EXTRA),
        **VALUES,
    )


class Connection:
    """Real SQL adapters over controlled rows; no claim of database execution."""

    def __init__(self, details, *, unavailable=False):
        self.details, self.unavailable, self.calls = details, unavailable, []

    def transaction(self):
        return nullcontext()

    def cursor(self, **kwargs):
        return nullcontext(self)

    def execute(self, statement, params=None):
        statement = (
            statement.as_string() if hasattr(statement, "as_string") else statement
        )
        self.calls.append((statement, params))
        if self.unavailable:
            raise psycopg.errors.InsufficientPrivilege("synthetic unavailable metadata")
        if "canonical_schema" in statement:
            self.results = [dict(canonical_schema=SCHEMA)]
        elif "pg_get_functiondef" in statement:
            self.results = [
                dict(definition=f'SELECT * FROM "{SCHEMA}".weekly_facts_at()')
            ]
        else:
            assert f'"{SCHEMA}".weekly_bar' in statement
            assert (
                "JOIN wanted w USING(version_identity,market,instrument,trading_day)"
                in statement
            )
            assert params[1] in {"etf", "stock"}
            self.results = deepcopy(self.details)
        return self

    def fetchall(self):
        return self.results


class Store:
    def __init__(self, family, *, with_evidence):
        self.family = family
        self.row = native(family)
        self.evidence_calls = 0
        self.connection = Connection(
            [detail(self.row, family)] if with_evidence else []
        )

    def version(self, cutoff, fixed):
        assert cutoff == NOW and fixed in (None, VERSION)
        return VERSION

    def bars(self, *args, **kwargs):
        return dict(rows=[deepcopy(self.row)], total=1, version=VERSION)

    def page(self, **kwargs):
        return dict(rows=[deepcopy(self.row)], total=1, version=VERSION)

    def catalog(self, cutoff, fixed):
        return "synthetic-catalog"

    def weekly_evidence(self, rows):
        self.evidence_calls += 1
        adapter = (
            PostgresEtfKlineStore(self.connection, "mdf_fund_fixture")
            if self.family == "etf"
            else PostgresStockWeekly(self.connection, "mdf_stock_fixture")
        )
        return adapter.weekly_evidence(rows)


def client_for(family, store):
    service = (
        EtfKline(store, lambda: NOW)
        if family == "etf"
        else StockWeekly(store, lambda: NOW)
    )

    def session():
        return nullcontext(service)

    app = FastAPI()
    if family == "etf":
        app.include_router(etf_kline_router(read_session=session))
    else:
        app.include_router(stock_weekly_router(read_session=session))
        app.include_router(tdx_router(stock_weekly_read_session=session))
    return TestClient(app)


@pytest.mark.parametrize("family", ["etf", "stock"])
@pytest.mark.parametrize("with_evidence", [True, False])
def test_old_rows_preserve_only_actual_facts_and_new_daily_format(
    family, with_evidence
):
    store = Store(family, with_evidence=with_evidence)
    old = f"/api/r5/tdx/{family}/weekly/query"
    new = (
        "/api/r5/tdx/etf/daily/query" if family == "etf" else "/api/r5/tdx/daily/query"
    )
    with client_for(family, store) as client:
        legacy = client.get(
            old, params=dict(as_of=NOW.isoformat(), missing_offset=7, missing_limit=3)
        )
        modern = client.get(new, params=dict(period="1w", as_of=NOW.isoformat()))
    assert legacy.status_code == modern.status_code == 200, (legacy.text, modern.text)
    body, current = legacy.json(), modern.json()
    assert (
        body["coverage"]
        is body["execution_scope"]
        is body["execution_request_id"]
        is None
    )
    assert body["missing"] == dict(
        assessed=False, rows=[], total=0, offset=7, limit=3, next_offset=None
    )
    assert body["read_mode"] == "restricted_local"
    row, new_row = body["rows"][0], current["rows"][0]
    assert row["received_at"] == RECEIVED
    assert row["open"] == VALUES["open"] and row["volume"] == VALUES["volume"]
    assert row["prices"]["open"] == "1.234"
    assert row["available_at"] == new_row["available_at"] == NOW.isoformat()
    assert row["version"] == new_row["version"] == VERSION
    assert "content_digest" not in row and "received_at_raw" not in row
    assert new_row["received_at_raw"] == RECEIVED
    assert new_row["received_at"] == ROUNDED.isoformat()
    assert new_row["content_digest"] == "b" * 64
    assert current["coverage"]["historical_membership"] == "UNKNOWN"
    assert "execution_request_id" not in current and "execution_scope" not in current
    assert store.evidence_calls == 1
    if with_evidence:
        for field in RETAINED_WEEKLY_FIELDS:
            expected = (
                EXTRA["native_context_summary"]
                if field == "native_context_checks"
                else EXTRA[field]
            )
            assert row[field] == expected
        assert row["raw_sha256"] != new_row["content_digest"]
        assert "unrelated_private_metadata" not in row
    else:
        for field in RETAINED_WEEKLY_FIELDS:
            if field != "bar_state":
                assert field not in row


@pytest.mark.parametrize("family", ["etf", "stock"])
def test_local_default_and_missing_raw_clock_do_not_invent_original_string(family):
    store = Store(family, with_evidence=False)
    del store.row["received_at_raw"]
    with client_for(family, store) as client:
        result = client.get(f"/api/r5/tdx/{family}/weekly/query")
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["read_mode"] == "local_only"
    assert body["rows"][0]["received_at"] == ROUNDED.isoformat()
    assert "raw_sha256" not in body["rows"][0]
    assert body["missing"]["offset"] == 0 and body["missing"]["limit"] == 100


@pytest.mark.parametrize("family", ["etf", "stock"])
def test_retained_null_and_empty_facts_remain_present(family):
    store = Store(family, with_evidence=True)
    extra = dict(
        received_at=RECEIVED,
        sdk=None,
        raw_sha256=None,
        daily_reconciliation=None,
        expected_sessions=[],
        native_context_checks=[],
        source_request_offset=0,
    )
    store.connection.details[0]["extra"] = extra
    with client_for(family, store) as client:
        reply = client.get(f"/api/r5/tdx/{family}/weekly/query")
    assert reply.status_code == 200, reply.text
    row = reply.json()["rows"][0]
    for key, value in extra.items():
        assert key in row and row[key] == value
    assert "native_context" not in row and "native_context_summary" not in row
    assert "source_count" not in row and "price_qualification" not in row


@pytest.mark.parametrize("family", ["etf", "stock"])
def test_unfinished_week_keeps_retained_old_state_and_new_partial_state(family):
    store = Store(family, with_evidence=True)
    store.row["is_final"] = False
    store.connection.details[0]["is_final"] = False
    store.connection.details[0]["extra"]["bar_state"] = "unclosed_or_partial"
    new = (
        "/api/r5/tdx/etf/daily/query" if family == "etf" else "/api/r5/tdx/daily/query"
    )
    with client_for(family, store) as client:
        legacy = client.get(f"/api/r5/tdx/{family}/weekly/query")
        modern = client.get(new, params=dict(period="1w"))
    assert legacy.status_code == modern.status_code == 200
    assert legacy.json()["rows"][0]["bar_state"] == "unclosed_or_partial"
    assert modern.json()["rows"][0]["bar_state"] == "partial"


def test_stock_latest_remains_available_in_new_format_only():
    store = Store("stock", with_evidence=False)
    parameters = dict(market=1, instrument=store.row["instrument"], latest="true")
    with client_for("stock", store) as client:
        modern = client.get(
            "/api/r5/tdx/daily/query", params=dict(period="1w", **parameters)
        )
        legacy = client.get("/api/r5/tdx/stock/weekly/query", params=parameters)
    assert modern.status_code == 200, modern.text
    assert modern.json()["rows"][0]["code"] == "sh609991"
    assert legacy.status_code == 400
    assert legacy.json()["classification"] == "tdx_weekly_latest"


@pytest.mark.parametrize("family", ["etf", "stock"])
@pytest.mark.parametrize(
    "damage",
    [
        "open",
        "instrument",
        "week_start",
        "received_at",
        "is_final",
        "content_digest",
        "raw_receipt",
        "ambiguous",
        "unavailable",
    ],
)
def test_metadata_cannot_backfill_a_different_row_or_receipt(family, damage):
    row = native(family)
    meta = detail(row, family)
    if damage == "raw_receipt":
        meta["extra"]["received_at"] = RECEIVED.replace("789Z", "788Z")
    elif damage == "ambiguous":
        pass
    elif damage == "unavailable":
        pass
    elif damage == "week_start":
        meta[damage] = date(2042, 2, 24)
    elif damage == "received_at":
        meta[damage] = NOW
    elif damage == "is_final":
        meta[damage] = False
    else:
        meta[damage] = "different" if damage != "open" else 9876
    conn = Connection(
        [meta, deepcopy(meta)] if damage == "ambiguous" else [meta],
        unavailable=damage == "unavailable",
    )
    result = supplement_weekly_rows(conn, sql.Identifier(SCHEMA), family, [row])
    assert result == [row]
    assert all(field not in result[0] for field in RETAINED_WEEKLY_FIELDS)


@pytest.mark.parametrize("family", ["etf", "stock"])
@pytest.mark.parametrize(
    ("parameters", "classification"),
    [
        ({"period": "1d"}, "tdx_weekly_period"),
        ({"basis": "adjusted"}, "tdx_weekly_native_basis"),
        ({"security_type": "index"}, "tdx_weekly_security_type"),
        ({"market": "bad"}, "tdx_weekly_market"),
        ({"instrument": "509991"}, "tdx_weekly_exchange_required"),
        ({"market": "1", "instrument": "abc123"}, "tdx_weekly_instrument"),
        (
            {"latest": "true", "market": "1", "instrument": "509991"},
            "tdx_weekly_latest",
        ),
        ({"as_of": ""}, "tdx_weekly_empty_cutoff_or_identity"),
        ({"as_of": "2042-03-08T00:00:00"}, "tdx_weekly_as_of_zone"),
        ({"start": "2042-03-08", "end": "2042-03-07"}, "tdx_weekly_query_range"),
        ({"version": ""}, "tdx_weekly_empty_cutoff_or_identity"),
        ({"offset": "bad"}, "tdx_invalid_parameter"),
        ({"limit": "1001"}, "tdx_weekly_pagination"),
        ({"missing_limit": "0"}, "tdx_weekly_missing_pagination"),
        ({"missing_offset": "-1"}, "tdx_weekly_missing_pagination"),
        ({"start": "2042-02-30"}, "tdx_invalid_parameter"),
        ({"request_id": "unbound"}, "tdx_weekly_parameters"),
        ({"directory_versions": "unbound"}, "tdx_weekly_parameters"),
        ([("market", "0"), ("market", "1")], "tdx_weekly_parameters"),
    ],
)
def test_old_get_validation_is_400_not_framework_422(
    family, parameters, classification
):
    store = Store(family, with_evidence=False)
    with client_for(family, store) as client:
        reply = client.get(f"/api/r5/tdx/{family}/weekly/query", params=parameters)
    assert reply.status_code == 400, reply.text
    assert reply.json() == dict(
        status="NOT_AVAILABLE", classification=classification, provider_requests=0
    )
    assert store.evidence_calls == 0 and not store.connection.calls
