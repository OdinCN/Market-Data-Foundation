"""Offline contracts for native weekly stock reads and daily route dispatch."""

import socket
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from types import SimpleNamespace

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_stock_weekly import StockWeekly, public_bar
from market_data_foundation.historical.tdx_stock_weekly_postgres import (
    stock_weekly_session,
)
from market_data_foundation.web.tdx_daily_api import tdx_router
from market_data_foundation.web.tdx_stock_weekly_api import stock_weekly_router

DAILY = "/api/r5/tdx/daily/query"
WEEKLY = "/api/r5/tdx/stock/weekly"
AS_OF = "2026-12-05T09:30:00+08:00"
DAY = "2026-12-03"
VERSION = "synthetic-stock-week"
SECURITIES = ((0, "300999"), (1, "600999"), (2, "920999"))


class WeeklyReader:
    def __init__(self):
        self.calls = []

    @contextmanager
    def session(self):
        yield self

    def query(self, **parameters):
        self.calls.append(("query", parameters))
        offset = parameters.get("offset", 0)
        market = parameters.get("market")
        instrument = parameters.get("instrument")
        return {
            "rows": [{"market": market, "instrument": instrument, "ordinal": offset}],
            "period": "1w",
            "as_of": AS_OF,
            "version": VERSION,
            "next_offset": 1 if offset == 0 else None,
            "local_only": True,
            "provider_requests": 0,
        }

    def instruments(self, **parameters):
        self.calls.append(("instruments", parameters))
        return {"rows": [], "provider_requests": 0}


def client_for(read_session=None, runtime=None):
    app = FastAPI()
    app.include_router(tdx_router(runtime, stock_weekly_read_session=read_session))
    app.include_router(stock_weekly_router(read_session=read_session))
    return TestClient(app)


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("stock weekly route attempted external IO")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def read_client():
    reader = WeeklyReader()
    with client_for(reader.session) as client:
        yield client, reader


def checked_json(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("application/json")
    result = response.json()
    assert result["provider_requests"] == 0
    return result


def test_legacy_daily_defaults_and_explicit_daily_keep_the_existing_query_path():
    daily_calls = []
    weekly = WeeklyReader()

    def existing_query(**parameters):
        daily_calls.append(parameters)
        return {"existing_daily_reply": True, "provider_requests": 0}

    daily = SimpleNamespace(
        options=SimpleNamespace(allow_read=True, allow_source_query=False),
        query=SimpleNamespace(query=existing_query),
    )
    with client_for(weekly.session, daily) as client:
        for period in ({}, {"period": "1d"}):
            response = client.get(
                DAILY,
                params={"day": DAY, "market": 2, "instrument": "920999", **period},
            )
            assert response.status_code == 200, response.text
            assert response.json() == {
                "existing_daily_reply": True,
                "provider_requests": 0,
            }
        assert not weekly.calls
        result = checked_json(
            client.get(
                DAILY,
                params={
                    "period": "1w",
                    "day": DAY,
                    "market": 2,
                    "instrument": "920999",
                },
            )
        )
    assert result["period"] == "1w"
    assert len(daily_calls) == 2 and daily_calls[0] == daily_calls[1]
    assert daily_calls[0] == {
        "local_only": False,
        "snapshot_id": None,
        "start": date.fromisoformat(DAY),
        "end": date.fromisoformat(DAY),
        "market": 2,
        "instrument": "920999",
        "as_of": None,
        "offset": 0,
        "limit": 100,
        "order": "asc",
    }
    assert len(weekly.calls) == 1 and weekly.calls[0][0] == "query"


@pytest.mark.parametrize(("market", "instrument"), SECURITIES)
def test_week_compatibility_query_preserves_each_market_identity(
    read_client, market, instrument
):
    client, reader = read_client
    result = checked_json(
        client.get(
            WEEKLY + "/query",
            params={
                "period": "week",
                "market": market,
                "instrument": instrument,
                "start": DAY,
                "as_of": AS_OF,
            },
        )
    )
    assert result["rows"] == [
        {"market": market, "instrument": instrument, "ordinal": 0}
    ]
    query, parameters = reader.calls[0]
    assert query == "query"
    assert parameters["as_of"] == datetime.fromisoformat(AS_OF)
    assert parameters["market"] == market
    assert parameters["instrument"] == instrument
    assert parameters["start"] == date.fromisoformat(DAY)
    assert parameters.get("end") is None


def test_direct_and_compatibility_queries_with_no_daily_runtime_preserve_pins(
    read_client,
):
    client, reader = read_client
    requested = {"market": 0, "instrument": "300999", "day": DAY, "limit": 1}
    first = checked_json(client.get(DAILY, params={"period": "week", **requested}))
    pins = {"as_of": first["as_of"], "version": first["version"]}
    second = checked_json(
        client.get(
            WEEKLY + "/query",
            params={**requested, **pins, "offset": first["next_offset"]},
        )
    )
    assert first["local_only"] is True and second["local_only"] is True
    assert second["rows"] != first["rows"]
    assert second["next_offset"] is None
    assert second["version"] == first["version"]
    checked_json(
        client.get(
            WEEKLY + "/instruments",
            params={**pins, "market": 0, "search": "300", "limit": 1},
        )
    )
    assert [method for method, _ in reader.calls] == ["query", "query", "instruments"]
    for _, parameters in reader.calls[1:]:
        assert parameters["as_of"] == datetime.fromisoformat(AS_OF)
        assert parameters["version"] == VERSION
    assert reader.calls[1][1]["offset"] == 1
    assert reader.calls[2][1]["search"] == "300"


@pytest.mark.parametrize(
    ("parameters", "classification"),
    [
        ([("market", "0"), ("market", "1")], "tdx_weekly_parameters"),
        ({"period": "1d"}, "tdx_weekly_period"),
        ({"market": "3"}, "tdx_weekly_market"),
        ({"start": "2026-02-30"}, "tdx_invalid_parameter"),
        ({"as_of": "2026-12-05T09:30:00"}, "tdx_weekly_as_of_zone"),
        ({"offset": "1.5"}, "tdx_invalid_parameter"),
        ({"limit": "0"}, "tdx_weekly_pagination"),
        ({"unknown": "value"}, "tdx_weekly_parameters"),
    ],
)
def test_bad_parameters_do_not_enter_weekly_reader(
    read_client, parameters, classification
):
    client, reader = read_client
    body = checked_json(client.get(WEEKLY + "/query", params=parameters), 400)
    assert body["classification"] == classification
    assert body["status"] == "NOT_AVAILABLE"
    assert not reader.calls


@pytest.mark.parametrize(
    "parameters",
    [
        {"instrument": "300999"},
        {"security_type": "etf"},
        {"basis": "adjusted"},
        {"day": date(2026, 12, 3), "start": date(2026, 12, 2)},
        {"latest": "true", "market": 0},
        {
            "latest": "true",
            "market": 0,
            "instrument": "300999",
            "day": date(2026, 12, 3),
        },
    ],
)
def test_business_filters_reject_invalid_security_or_range_before_database(parameters):
    service = StockWeekly(object(), lambda: datetime.fromisoformat(AS_OF))
    with pytest.raises(ContractError, match="tdx_stock_weekly_parameters"):
        service.query(**parameters)


def test_no_publication_is_an_empty_page_but_unknown_version_is_an_error():
    class EmptyStore:
        def version(self, cutoff, fixed):
            assert cutoff == datetime.fromisoformat(AS_OF)
            return None

        def bars(self, *args, **kwargs):
            return {"rows": [], "total": 0, "version": None}

        def instruments(self, *args, **kwargs):
            return {"rows": [], "total": 0, "version": None}

    service = StockWeekly(EmptyStore(), lambda: datetime.fromisoformat(AS_OF))
    with client_for(lambda: nullcontext(service)) as client:
        for route in ("/query", "/instruments"):
            empty = checked_json(client.get(WEEKLY + route))
            assert empty["rows"] == [] and empty["total"] == 0
            assert empty["next_offset"] is None and empty["version"] is None
            pinned = checked_json(
                client.get(WEEKLY + route, params={"version": "unpublished"}), 400
            )
            assert pinned["classification"] == "tdx_stock_weekly_version_unavailable"


@pytest.mark.parametrize("path", [DAILY, WEEKLY + "/query"])
def test_unpinned_weekly_pages_keep_row_versions_without_selecting_a_batch(path):
    cutoff = datetime.fromisoformat(AS_OF)
    week_ends = (date(2026, 12, 4), date(2026, 11, 27))
    versions = ("isolated-week-b", "isolated-week-a")

    class TwoWeeks:
        def bars(self, as_of, version, market, instrument, start, end, **page):
            assert (as_of, version, market, instrument, start, end) == (
                cutoff,
                None,
                0,
                "002436",
                week_ends[1],
                week_ends[0],
            )
            offset = page["offset"]
            assert page["limit"] == 1 and page["order"] == "desc"
            row = dict(
                market=market,
                instrument=instrument,
                trading_day=week_ends[offset],
                is_final=True,
                version_identity=versions[offset],
            )
            return dict(rows=[row], total=2, version=None)

        def weekly_evidence(self, rows):
            return rows

    service = StockWeekly(TwoWeeks(), lambda: cutoff)
    arguments = dict(
        market=0,
        instrument="002436",
        start=week_ends[1],
        end=week_ends[0],
        limit=1,
        period="1w",
    )
    with client_for(lambda: nullcontext(service)) as client:
        page_one = checked_json(client.get(path, params=arguments))
        page_two = checked_json(
            client.get(path, params=dict(arguments, as_of=page_one["as_of"], offset=1))
        )
    for index, page in enumerate((page_one, page_two)):
        assert page["version"] is None and page["total"] == 2
        assert page["rows"][0]["version"] == versions[index]
        assert page["rows"][0]["trading_day"] == week_ends[index].isoformat()
        assert page["next_offset"] == (1 if index == 0 else None)


def test_compatibility_week_paths_are_get_only_and_need_read_session():
    with client_for() as client:
        checked_json(client.get(WEEKLY + "/help"))
        for path in (WEEKLY + "/query", WEEKLY + "/instruments", DAILY):
            query = {"period": "1w"} if path == DAILY else {}
            body = checked_json(client.get(path, params=query), 503)
            assert body["classification"] == "tdx_stock_weekly_reader_not_assembled"
        for path in (
            WEEKLY + "/query",
            WEEKLY + "/instruments",
            WEEKLY + "/help",
            DAILY,
        ):
            assert client.post(path, json={}).status_code == 405


def test_unavailable_weekly_reader_hides_private_error_text():
    @contextmanager
    def failed_read():
        raise RuntimeError("private test fixture error")
        yield

    with client_for(failed_read) as client:
        body = checked_json(client.get(WEEKLY + "/query"), 503)
    assert body == {
        "classification": "tdx_stock_weekly_read_unavailable",
        "provider_requests": 0,
        "status": "NOT_AVAILABLE",
    }


def native_row(market, instrument):
    return {
        "market": market,
        "instrument": instrument,
        "version_identity": VERSION,
        "trading_day": date.fromisoformat(DAY),
        "source_trading_day": date.fromisoformat(DAY),
        "week_start": date(2026, 11, 30),
        "week_end": date(2026, 12, 4),
        "first_available_at": datetime.fromisoformat(AS_OF),
        "is_final": False,
        "open_native": 12345,
        "volume_native": 11,
        "amount_native": 112233,
        "native_price_unit": "0.001 CNY",
        "native_volume_unit": "lot",
        "native_amount_unit": "0.001 CNY",
    }


@pytest.mark.parametrize(
    ("market", "instrument", "code"),
    [(0, "300999", "sz300999"), (1, "600999", "sh600999"), (2, "920999", "bj920999")],
)
def test_native_projection_keeps_stock_identity_and_unfinished_week(
    market, instrument, code
):
    item = native_row(market, instrument)
    bar = public_bar(item)
    assert bar["code"] == code
    assert bar["security_id"] == "stock:" + code
    assert bar["trading_day"] == bar["source_trading_day"] == item["source_trading_day"]
    assert (
        bar["week_start"] == item["week_start"] and bar["week_end"] == item["week_end"]
    )
    assert bar["available_at"] == item["first_available_at"]
    assert bar["version"] == VERSION
    assert not bar["is_final"] and not bar["is_complete"]
    assert bar["bar_state"] == "partial"
    assert bar["open"] == 12345 and bar["prices"]["open"] == "12.345"
    assert bar["volume"] == bar["volume_lots"] == 11
    assert bar["volume_shares"] == 1100
    assert bar["amount"] == 112233 and bar["amount_yuan"] == "112.233"

    partial = public_bar(item | {"native_volume_unit": "unverified"})
    assert partial["economic_units"] == "PARTIAL"
    assert partial["volume"] == 11 and "volume_lots" not in partial
    assert partial["prices"]["open"] == "12.345"
    assert partial["amount_yuan"] == "112.233"


def test_sql_uses_read_only_snapshot_and_passes_each_day_to_native_week_reader():
    cutoff = datetime.fromisoformat(AS_OF)
    native = native_row(2, "920999")
    statements = []
    date_filters = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def transaction(self):
            return nullcontext()

        def cursor(self, *, row_factory):
            return nullcontext(self)

        def execute(self, statement, parameters=None):
            if parameters is None:
                statements.append(statement)
                return self
            assert '"mdf_stock_fixture".weekly_at' in statement.as_string()
            if isinstance(parameters, tuple):
                assert parameters == (cutoff, VERSION)
                self.result = [{"version_identity": VERSION}]
            else:
                assert parameters["cutoff"] == cutoff
                assert parameters["version"] == VERSION
                assert (parameters["market"], parameters["instrument"]) == (2, "920999")
                date_filters.append((parameters["start"], parameters["end"]))
                self.result = [{"total": 1, "rows": [native], "version": VERSION}]
            return self

        def fetchone(self):
            return (cutoff,)

        def fetchall(self):
            return self.result

    days = (date(2026, 12, 2), date(2026, 12, 3))
    with stock_weekly_session("mdf_stock_fixture", connector=Connection)() as service:
        results = [
            service.query(market=2, instrument="920999", day=day, version=VERSION)
            for day in days
        ]
    assert date_filters == [(day, day) for day in days]
    assert results[0]["rows"] == results[1]["rows"]
    assert results[0]["rows"][0]["source_trading_day"] == native["source_trading_day"]
    assert statements == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SET LOCAL statement_timeout = '15s'",
        "SELECT transaction_timestamp()",
    ]
    with pytest.raises(ContractError, match="unsafe_stock_weekly_public_namespace"):
        stock_weekly_session("public", connector=Connection)


@pytest.mark.parametrize("assembled", [False, True])
def test_real_host_shares_week_session_and_enforces_read_boundary(
    tmp_path, monkeypatch, assembled
):
    from tests.test_cpi_timeseries_web_host import client, setup

    weekly = WeeklyReader()
    app, *_ = setup(
        tmp_path,
        monkeypatch,
        stock_weekly_read_session=weekly.session if assembled else None,
    )
    paths = (DAILY + "?period=1w", WEEKLY + "/query")
    with client(app) as http:
        results = [
            checked_json(http.get(path), 200 if assembled else 503) for path in paths
        ]
        if assembled:
            assert results[0]["rows"] == results[1]["rows"]
            assert results[0]["version"] == results[1]["version"]
            assert results[1]["coverage"] is None
            assert results[1]["execution_scope"] is None
            assert "execution_scope" not in results[0]
        else:
            assert results[0] == results[1]
        if assembled:
            assert results[0]["version"] == VERSION
        else:
            assert (
                results[0]["classification"] == "tdx_stock_weekly_reader_not_assembled"
            )

        for path in paths:
            rejected = http.request("GET", path, content=b"body")
            assert rejected.status_code == 400
            assert rejected.headers["cache-control"] == "no-store"
            assert rejected.json()["classification"] == "get_body_not_supported"
        forbidden = http.post(WEEKLY + "/query", json={})
        assert forbidden.status_code == 405
        assert forbidden.json()["classification"] == "method_not_allowed"

    assert [method for method, _ in weekly.calls] == (
        ["query", "query"] if assembled else []
    )
