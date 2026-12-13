"""HTTP contract tests for read-only native TDX board K lines."""

import socket
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from unittest.mock import Mock

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_board_kline import BoardKline, public_bar
from market_data_foundation.historical.tdx_board_kline_postgres import (
    board_kline_session,
)
from market_data_foundation.web.tdx_board_kline_api import board_kline_router

PREFIX = "/api/r5/tdx/sector/daily"
AS_OF = "2026-12-04T14:00:00+08:00"
DAY = "2026-12-03"
BOARD = "tdx:board:sh:880302"
BOARD_VERSION = "test-board-publication"
WEEK_VERSION = "test-week-publication"


class Reader:
    def __init__(self):
        self.calls = []

    @contextmanager
    def session(self):
        yield self

    def query(self, **parameters):
        self.calls.append(("query", parameters))
        if parameters.get("snapshot_id") == "unknown":
            raise ContractError("tdx_board_kline_version_unavailable")
        offset = parameters.get("offset", 0)
        period = parameters.get("period", "1d")
        version = WEEK_VERSION if period == "1w" else None
        return {
            "period": period,
            "as_of": AS_OF,
            "search_as_of": AS_OF,
            "board_version": BOARD_VERSION,
            "snapshot_id": version,
            "version": version,
            "rows": [{"sector_id": BOARD, "release_row": offset}],
            "next_offset": 1 if offset == 0 else None,
            "provider_requests": 0,
        }

    def instruments(self, **parameters):
        self.calls.append(("instruments", parameters))
        return {"rows": [{"sector_id": BOARD}], "provider_requests": 0}


def client_for(read_session=None):
    app = FastAPI()
    app.include_router(board_kline_router(read_session=read_session))
    return TestClient(app)


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("board K line route attempted external IO")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def read_client():
    reader = Reader()
    with client_for(reader.session) as client:
        yield client, reader


def checked_json(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["provider_requests"] == 0
    return body


@pytest.mark.parametrize("period", ["1d", "1w"])
def test_query_admits_each_period_and_passes_typed_boundaries(read_client, period):
    client, reader = read_client
    result = checked_json(
        client.get(
            PREFIX + "/query",
            params={
                "period": period,
                "category": "industry",
                "sector_id": BOARD,
                "start": "2026-11-30",
                "end": DAY,
                "day": DAY,
                "as_of": AS_OF,
                "limit": 1,
            },
        )
    )
    assert result["period"] == period
    method, parameters = reader.calls[0]
    assert method == "query"
    assert parameters["period"] == period
    assert parameters["sector_id"] == BOARD
    assert parameters["category"] == "industry"
    assert parameters["as_of"] == datetime.fromisoformat(AS_OF)
    assert parameters["start"] == date(2026, 11, 30)
    assert parameters["end"] == date.fromisoformat(DAY)
    assert parameters["day"] == date.fromisoformat(DAY)
    assert parameters["limit"] == 1


def test_week_pages_and_instrument_picker_obey_publication_pins(read_client):
    client, reader = read_client
    selection = {"period": "1w", "category": "all"}
    first = checked_json(
        client.get(
            PREFIX + "/query",
            params={**selection, "sector_id": BOARD, "limit": 1},
        )
    )
    pins = {
        "as_of": first["search_as_of"],
        "board_version": first["board_version"],
        "snapshot_id": first["snapshot_id"],
    }
    second = checked_json(
        client.get(
            PREFIX + "/query",
            params={
                **selection,
                **pins,
                "sector_id": BOARD,
                "offset": first["next_offset"],
                "limit": 1,
            },
        )
    )
    assert second["rows"] != first["rows"]
    assert second["next_offset"] is None
    assert second["search_as_of"] == first["search_as_of"]
    for key in ("board_version", "snapshot_id", "version"):
        assert second[key] == first[key]

    picker = checked_json(
        client.get(
            PREFIX + "/instruments",
            params={**selection, **pins, "search": "880302", "offset": 0, "limit": 1},
        )
    )
    assert picker["rows"] == [{"sector_id": BOARD}]
    assert [method for method, _ in reader.calls] == [
        "query",
        "query",
        "instruments",
    ]
    for _, parameters in reader.calls[1:]:
        assert parameters["as_of"] == datetime.fromisoformat(AS_OF)
        assert parameters["board_version"] == BOARD_VERSION
        assert parameters["snapshot_id"] == WEEK_VERSION
    assert reader.calls[1][1]["offset"] == 1
    assert reader.calls[2][1]["search"] == "880302"


@pytest.mark.parametrize(
    ("route", "parameters"),
    [
        ("query", [("period", "1d"), ("period", "1w")]),
        ("query", {"unknown": "value"}),
        ("query", {"period": "month"}),
        ("query", {"category": "statistics"}),
        ("query", {"as_of": "2026-12-04T14:00:00"}),
        ("query", {"start": "2026-02-30", "end": DAY}),
        ("query", {"offset": "1.5"}),
        ("instruments", {"unrelated": "value"}),
        ("instruments", {"category": "statistics"}),
    ],
)
def test_invalid_parameters_do_not_reach_reader(read_client, route, parameters):
    client, reader = read_client
    checked_json(client.get(f"{PREFIX}/{route}", params=parameters), 400)
    assert not reader.calls


def test_missing_pinned_publication_is_not_an_empty_success(read_client):
    client, _ = read_client
    response = client.get(
        PREFIX + "/query",
        params={"period": "1w", "snapshot_id": "unknown", "as_of": AS_OF},
    )
    body = checked_json(response, 400)
    assert body["classification"] == "tdx_board_kline_version_unavailable"


def test_unmounted_reads_and_get_only_routes():
    with client_for() as client:
        checked_json(client.get(PREFIX + "/help"))
        for route in ("query", "instruments"):
            body = checked_json(client.get(f"{PREFIX}/{route}"), 503)
            assert body["classification"] == "tdx_board_kline_reader_not_assembled"
        for route in ("query", "instruments", "help"):
            assert client.post(f"{PREFIX}/{route}", json={}).status_code == 405


def test_unavailable_reader_does_not_expose_exception_text():
    @contextmanager
    def failed_read():
        raise RuntimeError("private fixture diagnostic")
        yield

    with client_for(failed_read) as client:
        body = checked_json(client.get(PREFIX + "/query"), 503)
    assert body["classification"] == "tdx_board_kline_read_unavailable"
    assert "private fixture diagnostic" not in str(body)


def test_verified_statistics_identity_is_excluded_before_bar_lookup():
    cutoff = datetime.fromisoformat(AS_OF)
    statistics_id = "tdx:board:sh:899997"

    class Catalog:
        def catalog(self, cutoff_arg, day, fixed):
            assert (cutoff_arg, day, fixed) == (cutoff, None, BOARD_VERSION)
            return BOARD_VERSION

        def is_statistics(self, parameters):
            assert parameters["catalog"] == BOARD_VERSION
            return parameters["sector_id"] == statistics_id

    service = BoardKline(Catalog(), lambda: cutoff)
    with pytest.raises(ContractError, match="tdx_board_kline_identity"):
        service.query(sector_id="sh899997", board_version=BOARD_VERSION)
    with pytest.raises(ContractError, match="tdx_board_kline_identity"):
        service.instruments(selection=statistics_id, board_version=BOARD_VERSION)


def test_native_week_retains_unfinished_publication_and_verified_units():
    source_day = date.fromisoformat(DAY)
    first_seen = datetime.fromisoformat(AS_OF)
    week = {
        "sector_id": BOARD,
        "version_identity": WEEK_VERSION,
        "categories": ["industry"],
        "week_start": date(2026, 11, 30),
        "week_end": date(2026, 12, 4),
        "source_native_day": source_day,
        "first_available_at": first_seen,
        "is_final": False,
        "open_native": 100005,
        "high_native": 101010,
        "low_native": 99000,
        "close_native": 100500,
        "volume_native": 20,
        "amount_native": 1234000,
        "native_price_unit": "0.001 index point",
        "native_volume_unit": "lot",
        "native_amount_unit": "0.001 CNY",
    }
    row = public_bar(week, "1w", None)
    assert row["version"] == row["snapshot_id"] == WEEK_VERSION
    assert row["category"] == "industry"
    assert row["week_start"] == week["week_start"]
    assert row["week_end"] == week["week_end"]
    assert row["source_trading_day"] == row["source_native_day"] == source_day
    assert row["first_available_at"] == row["available_at"] == first_seen
    assert row["is_final"] is False and row["is_complete"] is False
    assert row["bar_state"] == "partial"
    assert row["open"] == week["open_native"]
    assert row["prices"]["open"] == "100.005"
    assert row["volume_lots"] == week["volume_native"]
    assert row["amount_yuan"] == "1234"

    assert row["economic_units"] == "go-v1.0.0-native-board-r1"


@pytest.mark.parametrize(
    ("unit_evidence", "converted", "status"),
    [
        (
            {"native_price_unit": "0.001 index point"},
            {
                "price_unit": "点",
                "prices": {"open": "100.005", "high": None, "low": None, "close": None},
            },
            "PARTIAL",
        ),
        ({"native_volume_unit": "lot"}, {"volume_lots": 20}, "PARTIAL"),
        ({"native_amount_unit": "0.001 CNY"}, {"amount_yuan": "1234"}, "PARTIAL"),
        (
            {"native_volume_unit": "shares", "native_amount_unit": "CNY"},
            {},
            "UNVERIFIED",
        ),
    ],
    ids=["points-only", "lots-only", "yuan-only", "no-evidence"],
)
def test_each_native_unit_is_verified_and_converted_independently(
    unit_evidence, converted, status
):
    item = {
        "sector_id": BOARD,
        "snapshot_id": "test-day-publication",
        "open_native": 100005,
        "volume_native": 20,
        "amount_native": 1234000,
        **unit_evidence,
    }
    row = public_bar(item, "1d", None)
    assert row["economic_units"] == status
    assert (row["open"], row["volume"], row["amount"]) == (100005, 20, 1234000)
    converted_fields = ("price_unit", "prices", "volume_lots", "amount_yuan")
    assert {key: row[key] for key in converted_fields if key in row} == converted


def test_connection_sets_read_only_repeatable_snapshot_before_any_read():
    cutoff = datetime.fromisoformat(AS_OF)
    commands = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def transaction(self):
            return nullcontext()

        def execute(self, statement):
            commands.append(statement)
            return self

        def fetchone(self):
            return (cutoff,)

    with board_kline_session("mdf_sector_fixture", connector=Connection)() as service:
        assert service.clock() == cutoff
    assert commands == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SET LOCAL statement_timeout = '15s'",
        "SELECT transaction_timestamp()",
    ]
    with pytest.raises(ContractError, match="unsafe_board_kline_public_namespace"):
        board_kline_session("public", connector=Connection)


@pytest.mark.parametrize("period", ("1w", "week"))
def test_week_query_accepts_day_as_single_date_without_changing_catalog_cutoff(period):
    day = date.fromisoformat(DAY)
    cutoff = datetime.fromisoformat(AS_OF)
    store = Mock()
    store.catalog.return_value = BOARD_VERSION
    store.selected_version.return_value = WEEK_VERSION
    store.projected_week.return_value = None
    store.bars.return_value = {"rows": [], "total": 0}
    service = BoardKline(store, lambda: cutoff)

    result = service.query(period=period, day=day, start=day, as_of=cutoff)
    assert result["snapshot_id"] == WEEK_VERSION
    assert result["projection_state"] == "missing_or_stale"
    store.catalog.assert_called_once_with(cutoff, None, None)
    assert store.bars.call_args.kwargs["start"] == day
    assert store.bars.call_args.kwargs["end"] == day
    with pytest.raises(ContractError, match="tdx_board_kline_range"):
        service.query(period=period, day=day, end=date(2026, 12, 4))
    assert store.bars.call_count == 1
