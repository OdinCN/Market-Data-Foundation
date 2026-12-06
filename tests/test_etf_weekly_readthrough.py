"""Offline contracts for bounded native ETF weekly read-through."""

import base64
import socket
import struct
import zlib
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.etf_kline import EtfKline
from market_data_foundation.historical.etf_weekly_readthrough import (
    EtfWeeklyReadthrough,
    SourceResult,
)
from market_data_foundation.historical.tdx_etf_weekly_source import (
    decode_etf_weekly_capture,
)
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from market_data_foundation.web.tdx_etf_kline_api import etf_kline_router

DAILY = "/api/r5/tdx/etf/daily/query"
WEEKLY = "/api/r5/tdx/etf/weekly/query"
NOW = datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
EARLIER = date(2026, 11, 23)
CURRENT = date(2026, 11, 30)
MARKET = 0
CODE = "159998"
CATALOG = "synthetic-etf-catalog"
VERSION = "synthetic-retained-weeks"
SOURCE_RECEIVED = "2026-12-02T16:31:00+08:00"
FILTERS = dict(
    period="1w",
    market=MARKET,
    instrument=CODE,
    start="2026-11-23",
    end="2026-12-02",
)


def bar(week, *, day=None, **fields):
    day = day or week + timedelta(days=2)
    return {
        "market": MARKET,
        "instrument": CODE,
        "security_id": f"etf:sz{CODE}",
        "version_identity": VERSION,
        "week_start": week,
        "week_end": week + timedelta(days=4),
        "source_native_day": day,
        "trading_day": day,
        "source": "synthetic-native-provider",
        "sdk": "synthetic-go",
        "available_at": NOW,
        "first_available_at": NOW,
        "publication_id": "synthetic-publication",
        "received_at": NOW,
        "received_at_raw": "2026-12-02T16:00:00+08:00",
        "is_final": False,
        "open_native": 1020,
        "high_native": 1050,
        "low_native": 1000,
        "close_native": 1030,
        "volume_native": 44,
        "amount_native": 123450,
        "native_price_unit": "0.001 CNY",
        "native_volume_unit": "lot",
        "native_amount_unit": "0.001 CNY",
        "raw_sha256": "a" * 64,
        **fields,
    }


def source_bar(week, **fields):
    return bar(week, received_at_raw=SOURCE_RECEIVED, **fields)


class Store:
    def __init__(self, rows=(None,), *, member=True):
        self.rows = [bar(EARLIER) if row is None else row for row in rows]
        self.context_calls = []
        self.page_calls = []
        self.in_session = False
        self.member = member
        self.calendar = {
            EARLIER + timedelta(days=index): index % 7 < 5 for index in range(14)
        }

    def catalog(self, cutoff, fixed):
        return fixed or CATALOG

    def page(self, **parameters):
        self.page_calls.append(parameters)
        offset, limit = parameters["offset"], parameters["limit"]
        return {
            "rows": self.rows[offset : offset + limit],
            "total": len(self.rows),
            "version": VERSION if parameters["period"] == "1w" else None,
        }

    def schedule(self, start, end, cutoff, period):
        return dict(open_sessions=0, unknown_days=0, unclosed_sessions=0)

    def weekly_evidence(self, rows):
        # This source-access fixture has no supplemental retained metadata.
        return rows

    def weekly_readthrough_context(
        self, cutoff, catalog_version, market, instrument, start, end
    ):
        assert self.in_session
        self.context_calls.append(
            (cutoff, catalog_version, market, instrument, start, end)
        )
        return self.calendar if self.member else None

    @contextmanager
    def session(self):
        self.in_session = True
        try:
            yield EtfKline(self, lambda: NOW)
        finally:
            self.in_session = False


class Provider:
    def __init__(self, store, rows=(), *, failure=None):
        self.store = store
        self.rows = rows
        self.failure = failure
        self.calls = []

    def fetch(self, plan):
        assert not self.store.in_session
        self.calls.append(plan)
        if self.failure is not None:
            raise self.failure
        return SourceResult(rows=list(self.rows), provider_requests=1)


def client_for(store, provider=None):
    app = FastAPI()
    reader = EtfWeeklyReadthrough(provider) if provider is not None else None
    app.include_router(
        etf_kline_router(read_session=store.session, weekly_readthrough=reader)
    )
    return TestClient(app)


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("ETF weekly read-through test attempted external IO")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def checked_query(client, filters, path=DAILY):
    response = client.get(path, params=filters)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


@pytest.mark.parametrize(
    "changes",
    [
        {"local_only": "true"},
        {"local_only": "1"},
        {"period": "1d"},
        {"as_of": NOW.isoformat()},
        {"version": VERSION},
        {"catalog_version": CATALOG},
        {"catalog_version": "none"},
        {"offset": 1},
        {"limit": 1},
        {"instrument": None},
        {"start": None},
        {"start": "2026-10-25"},
        {"end": "2026-12-03"},
    ],
)
def test_only_first_recent_bounded_single_etf_query_may_reach_provider(changes):
    store = Store()
    provider = Provider(store, [source_bar(CURRENT)])
    filters = {
        key: value
        for key, value in (FILTERS | {"local_only": "false"} | changes).items()
        if value is not None
    }
    with client_for(store, provider) as client:
        local = checked_query(client, filters)
    assert local["provider_requests"] == 0
    assert not provider.calls


def test_default_query_and_unassembled_readthrough_stay_local():
    store = Store()
    provider = Provider(store, [source_bar(CURRENT)])
    with client_for(store, provider) as client:
        default = checked_query(client, FILTERS)
    assert not provider.calls and default["provider_requests"] == 0
    with client_for(store) as client:
        disabled = checked_query(client, FILTERS | {"local_only": "false"})
    assert disabled["provider_requests"] == 0
    assert disabled["rows"] == default["rows"]


def test_unknown_calendar_or_unverified_etf_identity_cannot_admit_upstream():
    for store in (Store(member=False), Store()):
        store.calendar[CURRENT] = None
        provider = Provider(store, [source_bar(CURRENT)])
        with client_for(store, provider) as client:
            local = checked_query(client, FILTERS | {"local_only": "false"})
        assert local["provider_requests"] == 0
        assert not provider.calls


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_week_compatibility_fills_only_missing_week_and_keeps_partial_live_row(order):
    store = Store()
    provider = Provider(store, [source_bar(CURRENT)])
    with client_for(store, provider) as client:
        filled = checked_query(
            client, FILTERS | {"local_only": "0", "order": order}, WEEKLY
        )
    assert len(provider.calls) == 1
    plan = provider.calls[0]
    assert (plan.market, plan.instrument, plan.cutoff) == (MARKET, CODE, NOW)
    assert plan.weeks == {
        CURRENT: tuple(CURRENT + timedelta(days=index) for index in range(5))
    }
    assert len(store.page_calls) == len(store.context_calls) == 1
    assert filled["provider_requests"] == 1
    assert filled["version"] == VERSION
    assert "catalog_version" not in filled
    assert filled["next_offset"] is None
    assert filled["total"] == 2
    assert filled["readthrough"]["state"] == "FILLED"
    assert filled["readthrough"]["requested_weeks"] == [CURRENT.isoformat()]
    assert filled["readthrough"]["filled_weeks"] == [CURRENT.isoformat()]
    earlier_first = [EARLIER.isoformat(), CURRENT.isoformat()]
    assert [row["week_start"] for row in filled["rows"]] == (
        earlier_first if order == "asc" else earlier_first[::-1]
    )
    held = {row["storage"]: row for row in filled["rows"]}
    transient, retained = held["temporary"], held["persisted"]
    assert retained["storage"] == "persisted" and retained["version"] == VERSION
    assert retained["week_start"] == EARLIER.isoformat()
    assert retained["is_final"] is False
    assert transient["storage"] == "temporary"
    assert transient["week_start"] == CURRENT.isoformat()
    assert transient["source_trading_day"] == "2026-12-02"
    assert transient["is_final"] is False and transient["is_complete"] is False
    assert transient["bar_state"] == "partial"
    assert transient["open"] == 1020
    assert transient["received_at"] == SOURCE_RECEIVED
    assert "received_at_raw" not in transient and "publication_id" not in transient
    for key in (
        "version",
        "available_at",
        "first_available_at",
        "snapshot_available_at",
    ):
        assert transient[key] is None


def test_held_weeks_do_not_requery_and_pagination_remains_frozen():
    store = Store((bar(CURRENT), bar(EARLIER)))
    provider = Provider(store, [source_bar(CURRENT)])
    filters = FILTERS | {"local_only": "false"}
    with client_for(store, provider) as client:
        full = checked_query(client, filters)
        first = checked_query(client, filters | {"limit": 1})
        second = checked_query(
            client,
            filters
            | {
                "limit": 1,
                "offset": first["next_offset"],
                "as_of": first["as_of"],
                "version": first["version"],
                "catalog_version": first["catalog_version"],
            },
        )
    assert not provider.calls
    assert full["rows"] == first["rows"] + second["rows"]
    for result in (full, first, second):
        assert result["provider_requests"] == 0
    assert second["next_offset"] is None
    assert (second["as_of"], second["version"], second["catalog_version"]) == (
        first["as_of"],
        first["version"],
        first["catalog_version"],
    )


def test_full_host_admits_operator_before_starting_weekly_readthrough(
    tmp_path, monkeypatch
):
    from tests.test_cpi_timeseries_web_host import client, setup

    store = Store()
    provider = Provider(store, [source_bar(CURRENT)])
    app, *_ = setup(
        tmp_path,
        monkeypatch,
        etf_kline_read_session=store.session,
        etf_weekly_readthrough=EtfWeeklyReadthrough(provider),
    )
    filters = FILTERS | {"local_only": "false"}
    with TestClient(app) as untrusted:
        denied = untrusted.get(DAILY, params=filters)
    assert denied.status_code == 403
    assert denied.json()["classification"] == "operator_not_authorized"
    assert not store.page_calls and not provider.calls

    with client(app) as admitted:
        result = checked_query(admitted, filters)
    assert result["provider_requests"] == 1
    assert len(provider.calls) == 1


def test_full_holiday_never_uses_provider():
    store = Store()
    for step in range(7):
        store.calendar[CURRENT + timedelta(days=step)] = False
    provider = Provider(store, [source_bar(CURRENT)])
    with client_for(store, provider) as client:
        result = checked_query(client, FILTERS | {"local_only": "false"})
    assert result["provider_requests"] == 0
    assert not provider.calls


def test_provider_failure_is_classified_and_only_local_rows_are_returned():
    store = Store()
    provider = Provider(store, failure=RuntimeError("private fixture locator"))
    with client_for(store, provider) as client:
        retained = checked_query(client, FILTERS)
        failed = checked_query(client, FILTERS | {"local_only": "false"})
    assert len(provider.calls) == 1
    assert failed["readthrough"]["state"] == "SOURCE_FAILED"
    assert failed["readthrough"]["attempted"] is True
    assert failed["provider_requests_complete"] is False
    assert failed["provider_requests"] == 0
    assert failed["rows"] == retained["rows"]
    assert failed["total"] == retained["total"]
    assert "private fixture locator" not in str(failed)


@pytest.mark.parametrize(
    ("source_rows", "state"),
    [
        ([], "NO_QUOTE"),
        ([bar(CURRENT)], "SOURCE_FAILED"),
        ([source_bar(CURRENT, market=1)], "SOURCE_FAILED"),
        ([source_bar(CURRENT, instrument="159997")], "SOURCE_FAILED"),
    ],
    ids=["no-quote", "pre-request-capture", "wrong-market", "wrong-instrument"],
)
def test_empty_and_invalid_source_evidence_are_distinct(source_rows, state):
    store = Store()
    provider = Provider(store, source_rows)
    with client_for(store, provider) as client:
        result = checked_query(client, FILTERS | {"local_only": "false"})
    assert len(provider.calls) == 1
    assert result["provider_requests"] == 1
    assert result["provider_requests_complete"] is True
    assert result["readthrough"]["state"] == state
    assert result["readthrough"]["filled_weeks"] == []
    assert [row["storage"] for row in result["rows"]] == ["persisted"]


def test_partial_source_result_does_not_claim_unfilled_week():
    store = Store(())
    provider = Provider(store, [source_bar(CURRENT)])
    with client_for(store, provider) as client:
        result = checked_query(client, FILTERS | {"local_only": "false"})
    assert result["total"] == 1
    assert result["provider_requests"] == 1
    assert result["next_offset"] is None
    assert result["readthrough"] == {
        "state": "PARTIAL",
        "attempted": True,
        "requested_weeks": [EARLIER.isoformat(), CURRENT.isoformat()],
        "filled_weeks": [CURRENT.isoformat()],
        "remaining_weeks": [EARLIER.isoformat()],
        "local_total": 0,
    }


@pytest.mark.parametrize(("compressed", "with_setup"), [(False, False), (True, True)])
def test_native_type5_decoder_matches_wire_and_rejects_projection_drift(
    compressed, with_setup
):
    request = request_wire(
        SimpleNamespace(
            operation="GetKline", market=MARKET, code=CODE, start=0, count=8
        ),
        0,
    )
    request = request[:20] + struct.pack("<H", 5) + request[22:]
    body = struct.pack("<HIBBBBff", 1, 20261123, 10, 1, 3, 0x41, 12.0, 25.5)

    def response_frame(raw, wire, request_id, opcode):
        header = bytearray(16)
        header[:4] = bytes.fromhex("b1cb7400")
        header[5:9] = request_id
        header[10:12] = opcode
        struct.pack_into("<HH", header, 12, len(wire), len(raw))
        return bytes(header) + wire

    quote = response_frame(
        body, zlib.compress(body) if compressed else body, request[1:5], request[10:12]
    )
    setup = response_frame(b"\x01", b"\x01", bytes(4), bytes.fromhex("0d00"))
    received = "2026-12-02T16:31:00.123456789+08:00"
    projected = {
        "Time": "2026-11-23T15:00:00+08:00",
        "Last": 0,
        "Open": 10,
        "High": 13,
        "Low": 9,
        "Close": 11,
        "Volume": 12,
        "Amount": 25500,
    }
    capture = {
        "success": True,
        "operation": "GetKline",
        "period": 5,
        "market": MARKET,
        "code": f"sz{CODE}",
        "start": 0,
        "count": 8,
        "requested_at": "2026-12-02T16:31:00.123456788+08:00",
        "received_at": received,
        "request_wire": base64.b64encode(request).decode(),
        "response_wire": base64.b64encode(
            (setup if with_setup else b"") + quote
        ).decode(),
        "source_projection": {"Count": 1, "List": [projected]},
    }
    assert decode_etf_weekly_capture(capture, MARKET, CODE) == (
        {
            "market": MARKET,
            "instrument": CODE,
            "source_native_day": EARLIER,
            "received_at_raw": received,
            "raw_sha256": sha256(quote).hexdigest(),
            "open_native": 10,
            "high_native": 13,
            "low_native": 9,
            "close_native": 11,
            "volume_native": 12,
            "amount_native": 25500,
        },
    )

    wrong_period = request[:20] + struct.pack("<H", 4) + request[22:]
    with pytest.raises(ContractError, match="etf_weekly_request_wire"):
        decode_etf_weekly_capture(
            capture | {"request_wire": base64.b64encode(wrong_period).decode()},
            MARKET,
            CODE,
        )

    wrong_projection = {"Count": 1, "List": [projected | {"Volume": 13}]}
    with pytest.raises(ContractError, match="etf_weekly_native_projection"):
        decode_etf_weekly_capture(
            capture | {"source_projection": wrong_projection}, MARKET, CODE
        )
