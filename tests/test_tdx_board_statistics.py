"""Offline HTTP and projection contracts for native TDX board statistics."""

import json
import socket
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_board_statistics import (
    BoardStatistics,
    public_statistic,
)
from market_data_foundation.historical.tdx_board_statistics_postgres import (
    board_statistics_session,
)
from market_data_foundation.web.tdx_board_statistics_api import (
    board_statistics_router,
    response,
)

PREFIX = "/api/r5/tdx/sector/statistics"
AS_OF = "2026-12-05T09:30:00+08:00"
DAY = "2026-12-03"
CODE = "899998"
ORDINARY_CODE = "899997"


class Store:
    def __init__(self):
        self.calls = []
        self.now = datetime.fromisoformat(AS_OF)

    def page(self, cutoff, code, period, start, end, offset, limit):
        self.calls.append(
            dict(
                cutoff=cutoff,
                code=code,
                period=period,
                start=start,
                end=end,
                offset=offset,
                limit=limit,
            )
        )
        rows = (
            []
            if code == ORDINARY_CODE
            else [{"code": CODE, "line_number": index} for index in (1, 2)]
        )
        return rows[offset : offset + limit], len(rows)


def client_for(read_session=None):
    app = FastAPI()
    app.include_router(board_statistics_router(read_session=read_session))
    return TestClient(app)


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("board statistics route attempted external IO")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def read_client():
    store = Store()
    reader = BoardStatistics(store, lambda: store.now)
    with client_for(lambda: nullcontext(reader)) as client:
        yield client, store


def checked_json(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["provider_requests"] == 0
    return body


def test_queries_use_only_statistics_reader_and_pin_source_cutoff(read_client):
    client, store = read_client
    filters = {"code": CODE, "period": "1w", "start": DAY, "limit": 1}
    first = checked_json(client.get(PREFIX + "/query", params=filters))
    assert first["period"] == "1w"
    assert first["local_only"] is True
    assert first["rows"] == [{"code": CODE, "line_number": 1}]
    store.now += timedelta(minutes=10)
    second = checked_json(
        client.get(
            PREFIX + "/query",
            params={**filters, "as_of": first["as_of"], "offset": first["next_offset"]},
        )
    )
    assert first["as_of"] == second["as_of"] == AS_OF
    assert first["total"] == second["total"] == 2
    assert second["rows"] == [{"code": CODE, "line_number": 2}]
    assert second["next_offset"] is None
    assert store.calls[0]["start"] == date.fromisoformat(DAY)
    assert store.calls[0].get("end") is None
    assert store.calls[1]["start"] == date.fromisoformat(DAY)
    assert store.calls[1]["cutoff"] == datetime.fromisoformat(AS_OF)
    assert store.calls[1]["offset"] == 1
    assert store.calls[1]["limit"] == 1


def test_default_day_and_well_formed_code_without_statistic(read_client):
    client, store = read_client
    result = checked_json(
        client.get(PREFIX + "/query", params={"code": ORDINARY_CODE, "end": DAY})
    )
    assert result["period"] == "1d"
    assert result["rows"] == []
    assert store.calls[0]["code"] == ORDINARY_CODE
    assert store.calls[0]["end"] == date.fromisoformat(DAY)
    assert store.calls[0].get("start") is None


@pytest.mark.parametrize(
    "parameters",
    [
        [("period", "1d"), ("period", "1w")],
        {"period": "1m"},
        {"start": "2026-02-30"},
        {"end": "20261203"},
        {"start": "2026-12-05", "end": DAY},
        {"as_of": "2026-12-05T09:30:00"},
        {"code": "89999"},
        {"offset": "-1"},
        {"offset": "1.5"},
        {"offset": "9223372036854775808"},
        {"limit": "0"},
        {"limit": "101"},
        {"category": "industry"},
        {"basis": "adjusted"},
        {"sector_id": "tdx:board:sh:899997"},
    ],
)
def test_nonstatistical_inputs_and_bad_filters_are_rejected(read_client, parameters):
    client, store = read_client
    body = checked_json(client.get(PREFIX + "/query", params=parameters), 400)
    assert body["classification"] == "tdx_statistics_parameters"
    assert not store.calls


def test_get_only_and_unmounted_read_are_classified():
    with client_for() as client:
        checked_json(client.get(PREFIX + "/help"))
        body = checked_json(client.get(PREFIX + "/query"), 503)
        assert body["classification"] == "tdx_statistics_reader_not_assembled"
        for path in ("/query", "/help"):
            assert client.post(PREFIX + path, json={}).status_code == 405


def test_backend_unavailable_does_not_expose_private_diagnostic():
    @contextmanager
    def failed_read():
        raise RuntimeError("private fixture locator")
        yield

    with client_for(failed_read) as client:
        body = checked_json(client.get(PREFIX + "/query"), 503)
    assert body == {
        "classification": "tdx_statistics_read_unavailable",
        "provider_requests": 0,
    }


def test_daily_published_counts_exact_and_overloaded_slots_remain_raw():
    payload = {
        "code": CODE,
        "period": "1d",
        "native_open": 31000,
        "native_high": 1000,
        "native_low": 910000,
        "native_close": 4000,
        "advancing_count": 54,
        "declining_count": 23,
        "unchanged_count": 1,
        "stock_count": 78,
        "upper_limit_count": 4,
        "lower_limit_count": 15,
        "metric_value": Decimal("0.0100"),
        "original_ref": {"path": "private fixture locator"},
        "secret_fixture_field": "not part of the row contract",
    }
    row = public_statistic(payload)
    assert {
        key: row[key]
        for key in ("native_open", "native_high", "native_low", "native_close")
    } == {
        "native_open": 31000,
        "native_high": 1000,
        "native_low": 910000,
        "native_close": 4000,
    }
    for field in (
        "advancing_count",
        "declining_count",
        "unchanged_count",
        "stock_count",
        "upper_limit_count",
        "lower_limit_count",
    ):
        assert type(row[field]) is int and row[field] == payload[field]
    wire = json.loads(response(row).body, parse_float=Decimal)
    assert type(wire["metric_value"]) is Decimal
    assert wire["metric_value"] == payload["metric_value"]
    assert not row.keys() & {"original_ref", "secret_fixture_field", "prices"}


def test_json_integer_tokens_remain_exact_beyond_browser_safe_range():
    last_safe = 2**53 - 1
    row = public_statistic(
        {
            "native_open": last_safe,
            "native_high": last_safe + 2,
            "native_low": -last_safe - 2,
            "upper_limit_count": 0,
            "metric_value": Decimal("1E-20"),
        }
    )
    wire = json.loads(response(row).body, parse_float=Decimal)
    assert type(wire["native_open"]) is int and wire["native_open"] == last_safe
    assert type(wire["native_high"]) is int and wire["native_high"] == last_safe + 2
    assert type(wire["native_low"]) is int and wire["native_low"] == -last_safe - 2
    assert type(wire["upper_limit_count"]) is int and wire["upper_limit_count"] == 0
    assert type(wire["metric_value"]) is Decimal
    assert wire["metric_value"] == Decimal("1E-20")


def test_week_retains_identified_statistics_without_deriving_daily_counts():
    source_day = date.fromisoformat(DAY)
    row = public_statistic(
        {
            "code": CODE,
            "period": "1w",
            "source_day": source_day,
            "week_start": date(2026, 11, 30),
            "week_end": date(2026, 12, 4),
            "native_open": 11000,
            "native_close": 99000,
            "metric_value": Decimal("0.0125"),
            "upper_limit_count": None,
            "lower_limit_count": None,
            "advancing_count": None,
        }
    )
    assert row["period"] == "1w"
    assert row["source_day"] == source_day
    assert row["week_start"] == date(2026, 11, 30)
    assert row["week_end"] == date(2026, 12, 4)
    wire = json.loads(response(row).body, parse_float=Decimal)
    assert type(wire["metric_value"]) is Decimal
    assert wire["metric_value"] == Decimal("0.0125")
    assert (row["native_open"], row["native_close"]) == (11000, 99000)
    assert row["upper_limit_count"] is None
    assert row["lower_limit_count"] is None
    assert row["advancing_count"] is None


def test_postgres_session_is_read_only_and_an_empty_page_keeps_its_total():
    cutoff = datetime.fromisoformat(AS_OF)
    commands = []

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
            commands.append(
                (
                    str(statement) if parameters is None else statement.as_string(),
                    parameters,
                )
            )
            return self

        def fetchone(self):
            return (cutoff,)

        def fetchall(self):
            return [{"code": None, "total": 2}]

    with board_statistics_session(
        "mdf_sector_fixture", connector=Connection
    )() as service:
        result = service.query(period="1w", offset=3, limit=1)
    assert result["as_of"] == cutoff
    assert result["rows"] == []
    assert result["total"] == 2
    assert result["next_offset"] is None
    assert commands[:3] == [
        ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY", None),
        ("SET LOCAL statement_timeout = '15s'", None),
        ("SELECT transaction_timestamp()", None),
    ]
    statement, parameters = commands[3]
    assert len(commands) == 4
    assert '"mdf_sector_fixture".statistics_at' in statement
    assert '"original_ref"' not in statement
    assert parameters == (cutoff, None, "1w", None, None, 1, 3)
    with pytest.raises(ContractError, match="unsafe_board_statistics_public_namespace"):
        board_statistics_session("public", connector=Connection)
