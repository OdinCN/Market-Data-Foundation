"""HTTP contract tests for the read-only TDX board roster."""

from contextlib import contextmanager
from datetime import date, datetime
from unittest.mock import MagicMock, call

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_board_roster_postgres import (
    board_roster_session,
)
from market_data_foundation.web.tdx_board_roster_api import board_roster_router

PREFIX = "/api/r5/tdx/sector"
AS_OF = "2026-12-04T14:00:00+08:00"
DAY = "2026-12-04"
SNAPSHOT = "board-roster-test-a"
BOARD_IDS = ("concept:880001", "concept:880002")


class Reader:
    def __init__(self):
        self.calls = []

    @contextmanager
    def session(self):
        yield self

    def query(self, **filters):
        self.calls.append(("query", filters))
        self.check_snapshot(filters.get("snapshot_id"))
        offset = filters.get("offset", 0)
        limit = filters.get("limit", len(BOARD_IDS))
        end = offset + limit
        return {
            "rows": [{"sector_id": board} for board in BOARD_IDS[offset:end]],
            "next_offset": end if end < len(BOARD_IDS) else None,
            "snapshot_id": SNAPSHOT,
            "search_as_of": AS_OF,
            "provider_requests": 0,
        }

    def detail(self, **filters):
        self.calls.append(("detail", filters))
        self.check_snapshot(filters.get("snapshot_id"))
        return {
            "snapshot_id": SNAPSHOT,
            "row": {
                "sector_id": filters["sector_id"],
                "originals": [{"sha256": "a" * 64}],
            },
            "provider_requests": 0,
        }

    def status(self):
        self.calls.append(("status", {}))
        return {"snapshot_id": SNAPSHOT, "provider_requests": 0}

    @staticmethod
    def check_snapshot(identity):
        if identity is not None and identity != SNAPSHOT:
            raise ContractError("sector_snapshot_not_visible")


def client_for(read_session=None):
    app = FastAPI()
    app.include_router(board_roster_router(read_session=read_session))
    return TestClient(app)


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("board roster route attempted external IO")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)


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


def test_query_defaults_to_concept_and_pins_followup_page(read_client):
    client, reader = read_client
    first = checked_json(
        client.get(
            PREFIX + "/query",
            params={
                "search": "样本",
                "summary": "false",
                "day": DAY,
                "as_of": AS_OF,
                "limit": 1,
            },
        )
    )
    assert first["rows"] == [{"sector_id": BOARD_IDS[0]}]
    assert first["next_offset"] == 1
    method, filters = reader.calls[0]
    assert method == "query"
    assert filters["category"] == "concept"
    assert filters["search"] == "样本"
    assert "summary" not in filters
    assert filters["day"] == date.fromisoformat(DAY)
    assert filters["as_of"] == datetime.fromisoformat(AS_OF)
    assert filters["limit"] == 1

    second = checked_json(
        client.get(
            PREFIX + "/query",
            params={
                "category": "concept",
                "search": "样本",
                "summary": "true",
                "day": DAY,
                "as_of": first["search_as_of"],
                "snapshot_id": first["snapshot_id"],
                "offset": first["next_offset"],
                "limit": 1,
            },
        )
    )
    assert second["rows"] == [{"sector_id": BOARD_IDS[1]}]
    assert second["next_offset"] is None
    assert second["snapshot_id"] == first["snapshot_id"]
    assert second["search_as_of"] == first["search_as_of"]
    method, filters = reader.calls[1]
    assert method == "query"
    assert "summary" not in filters
    assert filters["snapshot_id"] == SNAPSHOT
    assert filters["as_of"] == datetime.fromisoformat(AS_OF)
    assert filters["offset"] == 1


def test_detail_and_status_forward_read_identity(read_client):
    client, reader = read_client
    detail = checked_json(
        client.get(
            PREFIX + "/detail",
            params={
                "sector_id": BOARD_IDS[0],
                "snapshot_id": SNAPSHOT,
                "as_of": AS_OF,
                "day": DAY,
            },
        )
    )
    assert detail["snapshot_id"] == SNAPSHOT
    assert detail["row"]["sector_id"] == BOARD_IDS[0]
    assert detail["row"]["originals"] == [{"sha256": "a" * 64}]
    assert checked_json(client.get(PREFIX + "/status"))["snapshot_id"] == SNAPSHOT
    help_body = checked_json(client.get(PREFIX + "/help"))
    assert set(help_body["endpoints"]) == {"query", "detail", "help", "status"}
    assert reader.calls == [
        (
            "detail",
            {
                "sector_id": BOARD_IDS[0],
                "snapshot_id": SNAPSHOT,
                "as_of": datetime.fromisoformat(AS_OF),
                "day": date.fromisoformat(DAY),
            },
        ),
        ("status", {}),
    ]


def test_industry_scope_is_passed_to_reader(read_client):
    client, reader = read_client
    checked_json(
        client.get(
            PREFIX + "/query",
            params={"category": "all", "industry_scope": "research_l2"},
        )
    )
    assert reader.calls == [
        ("query", {"category": "all", "industry_scope": "research_l2"})
    ]


@pytest.mark.parametrize(
    ("route", "parameters"),
    [
        ("query", [("category", "concept"), ("category", "industry")]),
        ("query", {"unrecognized": "concept"}),
        ("query", {"category": "unknown"}),
        ("query", {"industry_scope": "unknown"}),
        ("query", {"snapshot_id": "invalid id"}),
        ("query", {"offset": "1.5"}),
        ("query", {"offset": "-1"}),
        ("query", {"limit": "0"}),
        ("query", {"limit": "101"}),
        ("query", {"summary": "yes"}),
        ("query", {"day": "2026-02-30"}),
        ("query", {"day": "20261204"}),
        ("query", {"as_of": "2026-12-04T14:00:00"}),
        ("detail", {"snapshot_id": SNAPSHOT}),
        ("detail", {"sector_id": BOARD_IDS[0], "as_of": "2026-12-04T14:00:00"}),
    ],
)
def test_malformed_requests_do_not_reach_reader(read_client, route, parameters):
    client, reader = read_client
    checked_json(client.get(f"{PREFIX}/{route}", params=parameters), 400)
    assert not reader.calls


@pytest.mark.parametrize("route", ["query", "detail"])
def test_snapshot_rejection_is_not_an_empty_success(read_client, route):
    client, _ = read_client
    parameters = {"snapshot_id": "missing", "as_of": AS_OF, "day": DAY}
    if route == "detail":
        parameters["sector_id"] = BOARD_IDS[0]
    body = checked_json(client.get(f"{PREFIX}/{route}", params=parameters), 400)
    assert body["classification"] == "sector_snapshot_not_visible"


def test_read_surface_has_no_write_and_help_needs_no_reader():
    with client_for() as client:
        checked_json(client.get(PREFIX + "/help"))
        routes = {
            "query": {},
            "detail": {"sector_id": BOARD_IDS[0], "snapshot_id": SNAPSHOT},
            "status": {},
        }
        for route, parameters in routes.items():
            checked_json(client.get(f"{PREFIX}/{route}", params=parameters), 503)
        for route in (*routes, "help"):
            response = client.post(f"{PREFIX}/{route}", json={})
            assert response.status_code == 405


def test_read_session_uses_admitted_schema_and_read_only_transaction():
    connector = MagicMock()
    connection = connector.return_value.__enter__.return_value
    now = datetime.fromisoformat(AS_OF)
    connection.execute.return_value.fetchone.return_value = (now,)
    schema = "mdf_p3_canonical_kernel_r1_tdx_board_fixture"
    with board_roster_session(schema, connector=connector)() as reader:
        assert reader.now == now
        assert reader.schema == schema
    assert connection.execute.call_args_list == [
        call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"),
        call("SET LOCAL statement_timeout = '15s'"),
        call("SELECT transaction_timestamp()"),
    ]
    connection.transaction.assert_called_once_with()
    with pytest.raises(ContractError, match="unsafe_postgres_namespace"):
        board_roster_session("arbitrary schema", connector=connector)
    connector.assert_called_once_with()
