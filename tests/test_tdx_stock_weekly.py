"""Offline contracts for native weekly stock reads and daily route dispatch."""

import socket
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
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


def client_for(
    read_session=None,
    runtime=None,
    *,
    materialized_read=None,
    projection_active_from=None,
):
    app = FastAPI()
    app.include_router(
        tdx_router(
            runtime,
            stock_weekly_read_session=read_session,
            stock_weekly_materialized=materialized_read,
            stock_weekly_projection_active_from=projection_active_from,
        )
    )
    app.include_router(
        stock_weekly_router(read_session=read_session, daily_runtime=runtime)
    )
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


STOCK_WEEK = date(2026, 11, 16)
STOCK_WEEK_END = date(2026, 11, 20)
STOCK_AS_OF = "2026-11-21T10:00:00+08:00"
STOCK_SCOPE = {
    "period": "1w",
    "market": "1",
    "instrument": "605255",
    "day": "2026-11-19",
    "as_of": STOCK_AS_OF,
}
STOCK_BARS = (
    (16, 73820, 73820, 73820, 73820, 0, 0),
    (17, 73820, 73820, 73820, 73820, 0, 0),
    (18, 73820, 73820, 73820, 73820, 0, 0),
    (19, 66440, 69980, 66440, 66440, 11950, 79793368000),
    (20, 59800, 59800, 59800, 59800, 1412, 8443760000),
)


class DailyInputStore:
    def __init__(self):
        self.calls = []
        self.rows = [
            dict(
                zip(
                    ("trading_day", "open", "high", "low", "close", "volume", "amount"),
                    (date(2026, 11, row[0]), *row[1:]),
                    strict=True,
                )
            )
            for row in STOCK_BARS
        ]
        self.suspensions = []

    def weekly_daily_inputs(self, **scope):
        self.calls.append(scope)
        return dict(
            rows=self.rows,
            calendar={
                STOCK_WEEK + timedelta(days=index): index < 5 for index in range(7)
            },
            suspensions=self.suspensions,
        )

    def weekly_daily_instruments(self, **scope):
        self.calls.append(scope)
        return dict(
            rows=[
                dict(
                    market=1,
                    instrument="605255",
                    name="测试身份",
                    start=STOCK_WEEK,
                    end=STOCK_WEEK_END,
                )
            ],
            total=1,
        )


def local_runtime(store):
    return SimpleNamespace(store=store, options=SimpleNamespace(allow_read=True))


def test_default_stock_week_uses_only_traded_days_in_605255_regression():
    store = DailyInputStore()
    native = WeeklyReader()
    with client_for(native.session, local_runtime(store)) as client:
        document = checked_json(client.get(DAILY, params=STOCK_SCOPE))
    assert not native.calls
    assert store.calls == [
        dict(
            market=1,
            instrument="605255",
            start=STOCK_WEEK,
            end=date(2026, 11, 22),
            as_of=datetime.fromisoformat(STOCK_AS_OF),
        )
    ]
    result = document["rows"][0]
    assert document["source"] == result["source"] == "derived_daily"
    assert result["prices"] == dict(
        open="66.44", high="69.98", low="59.8", close="59.8"
    )
    assert result["trading_day"] == result["source_trading_day"] == "2026-11-20"
    assert result["volume_lots"] == 13362 and result["amount_yuan"] == "88237128"
    assert result["is_complete"] is True and result["version"] is None
    assert result["daily_reconciliation"]["no_trade_sessions"] == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
    ]


def test_visible_suspension_is_distinct_from_missing_and_pending_days():
    store = DailyInputStore()
    store.rows = [store.rows[3]]
    store.suspensions = [
        dict(
            start="2026-11-16",
            end="2026-11-17",
            available_at="2026-11-16T18:00:00+08:00",
        ),
        dict(
            start="2026-11-18",
            end="2026-11-18",
            available_at="2026-11-21T18:00:00+08:00",
        ),
    ]
    with client_for(runtime=local_runtime(store)) as client:
        result = checked_json(
            client.get(
                DAILY, params=dict(STOCK_SCOPE, as_of="2026-11-19T18:00:00+08:00")
            )
        )
    row = result["rows"][0]
    assert row["is_complete"] is False
    reconciliation = row["daily_reconciliation"]
    assert reconciliation["no_trade_sessions"] == ["2026-11-16", "2026-11-17"]
    assert reconciliation["missing_sessions"] == ["2026-11-18"]
    assert reconciliation["pending_sessions"] == ["2026-11-20"]
    assert result["missing"]["rows"][0]["classification"] == "daily_inputs_incomplete"


def test_ipo_clips_expected_sessions_only_after_lifecycle_publication():
    publication = datetime.fromisoformat("2026-11-24T20:00:00+08:00")

    class IpoStore(DailyInputStore):
        def weekly_daily_inputs(self, **scope):
            data = super().weekly_daily_inputs(**scope)
            data["rows"] = data["rows"][3:]
            data["lifecycle"] = (
                dict(listing_date="2026-11-19", valid_through="2026-11-24")
                if scope["as_of"] >= publication
                else None
            )
            return data

    with client_for(runtime=local_runtime(IpoStore())) as client:
        old = checked_json(client.get(DAILY, params=STOCK_SCOPE))
        new = checked_json(
            client.get(DAILY, params=dict(STOCK_SCOPE, as_of=publication.isoformat()))
        )
        replayed = checked_json(client.get(DAILY, params=STOCK_SCOPE))
    assert old == replayed
    assert old["rows"][0]["is_final"] is False
    assert old["missing"]["rows"][0]["missing_sessions"] == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
    ]
    ipo = new["rows"][0]
    assert ipo["is_final"] is True
    assert ipo["expected_sessions"] == ["2026-11-19", "2026-11-20"]
    assert ipo["daily_reconciliation"]["excluded_lifecycle_sessions"] == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
    ]
    assert new["missing"]["total"] == 0


def test_visible_last_day_bar_is_kept_before_the_1505_close():
    with client_for(runtime=local_runtime(DailyInputStore())) as client:
        before, at_close = [
            checked_json(
                client.get(
                    DAILY,
                    params=dict(STOCK_SCOPE, as_of="2026-11-20T" + boundary + "+08:00"),
                )
            )["rows"][0]
            for boundary in ("15:04:59", "15:05:00")
        ]
    assert (
        before["source_trading_day"] == at_close["source_trading_day"] == "2026-11-20"
    )
    assert before["close"] == at_close["close"] == 59800
    assert before["is_final"] is False and at_close["is_final"] is True


def test_pending_no_trade_placeholder_stays_out_of_weekly_high():
    store = DailyInputStore()
    store.rows[-1] = dict(
        trading_day=STOCK_WEEK_END,
        open=73820,
        high=73820,
        low=73820,
        close=73820,
        volume=0,
        amount=0,
    )
    with client_for(runtime=local_runtime(store)) as client:
        row = checked_json(
            client.get(
                DAILY, params=dict(STOCK_SCOPE, as_of="2026-11-20T15:04:59+08:00")
            )
        )["rows"][0]
    assert row["high"] == 69980 and row["close"] == 66440
    assert row["source_trading_day"] == "2026-11-19"
    assert row["coverage_state"] == "WEEK_NOT_CLOSED"
    assert "2026-11-20" in row["daily_reconciliation"]["no_trade_sessions"]


def test_latest_without_daily_rows_asks_for_one_native_row_at_the_cutoff():
    store = DailyInputStore()
    store.rows = []
    requested = []

    class Retained:
        def query(self, **scope):
            requested.append(scope)
            return dict(
                rows=[
                    dict(
                        week_start=STOCK_WEEK,
                        version=VERSION,
                        storage="persisted",
                        is_final=True,
                    )
                ]
            )

    with client_for(lambda: nullcontext(Retained()), local_runtime(store)) as client:
        result = checked_json(
            client.get(
                DAILY,
                params=dict(
                    period="1w",
                    market=1,
                    instrument="605255",
                    latest="true",
                    as_of=STOCK_AS_OF,
                ),
            )
        )
    assert requested == [
        dict(
            market=1,
            instrument="605255",
            as_of=datetime.fromisoformat(STOCK_AS_OF),
            local_only="true",
            order="desc",
            limit=1,
        )
    ]
    assert result["rows"][0]["source"] == "native_weekly_retained"
    assert result["rows"][0]["version"] == VERSION


def test_daily_picker_is_opt_in_and_legacy_native_queries_are_preserved():
    store = DailyInputStore()
    native = WeeklyReader()
    pin = dict(as_of=STOCK_AS_OF, version=VERSION)
    with client_for(native.session, local_runtime(store)) as client:
        daily_picker = checked_json(
            client.get(
                WEEKLY + "/instruments", params=dict(source="daily", search="sh605255")
            )
        )
        checked_json(
            client.get(WEEKLY + "/instruments", params=dict(pin, source="daily"))
        )
        checked_json(
            client.get(DAILY, params=dict(STOCK_SCOPE, weekly_source="native"))
        )
        checked_json(
            client.get(DAILY, params=dict(STOCK_SCOPE, **{"version": VERSION}))
        )
        checked_json(client.get(WEEKLY + "/query", params=STOCK_SCOPE))
    assert daily_picker["source"] == "daily" and daily_picker["version"] is None
    assert daily_picker["rows"][0]["end"] == "2026-11-20"
    assert len(store.calls) == 1 and store.calls[0]["search"] == "sh605255"
    assert [method for method, _ in native.calls] == [
        "instruments",
        "query",
        "query",
        "query",
    ]
    assert native.calls[0][1]["version"] == native.calls[2][1]["version"] == VERSION


def test_daily_gap_only_falls_back_to_retained_visible_native_week():
    store = DailyInputStore()
    store.rows = store.rows[:-1]
    roster_pin = []

    class Retained:
        def query(self, **scope):
            roster_pin.append(scope["as_of"])
            return dict(
                rows=[
                    dict(
                        week_start=STOCK_WEEK,
                        trading_day=STOCK_WEEK_END,
                        is_final=True,
                        version=VERSION,
                        storage="persisted",
                        open=66440,
                    )
                ]
                if scope["as_of"].date() > STOCK_WEEK_END
                else [],
                next_offset=None,
            )

    with client_for(lambda: nullcontext(Retained()), local_runtime(store)) as client:
        original = checked_json(client.get(DAILY, params=STOCK_SCOPE))
        historical = checked_json(
            client.get(
                DAILY, params=dict(STOCK_SCOPE, as_of="2026-11-20T18:00:00+08:00")
            )
        )
    assert roster_pin == [
        datetime.fromisoformat(value)
        for value in (STOCK_AS_OF, "2026-11-20T18:00:00+08:00")
    ]
    row = original["rows"][0]
    assert row["source"] == "native_weekly_retained"
    assert row["version"] == VERSION and row["storage"] == "persisted"
    assert historical["rows"][0]["source"] == "derived_daily"
    assert historical["missing"]["total"] == 1


def test_cross_section_uses_projection_and_reports_an_unbuilt_week():
    native = WeeklyReader()
    observed = []

    def projection(week, cutoff, **page):
        observed.append((week, cutoff, page))
        if week != STOCK_WEEK:
            return None
        return dict(
            rows=[
                dict(
                    market=1,
                    instrument="605255",
                    state="COMPLETE_DAILY_EVIDENCE",
                    is_complete=True,
                    week_end="2026-11-20",
                    open=66440,
                    high=69980,
                    low=59800,
                    close=59800,
                    volume=13362,
                    amount=88237128000,
                )
            ],
            total=1,
            scope={},
            version="weekly-projection",
            next_offset=None,
            source_cutoff=cutoff,
            published_at=cutoff,
        )

    active_from = datetime.fromisoformat(STOCK_AS_OF)
    query = {
        "period": "1w",
        "day": "2026-11-19",
        "market": "1",
        "as_of": STOCK_AS_OF,
        "local_only": "true",
    }
    historical = dict(query, as_of=(active_from - timedelta(seconds=1)).isoformat())
    with client_for(native.session, materialized_read=projection) as client:
        before_switch = checked_json(client.get(DAILY, params=historical))
        unbound = checked_json(client.get(DAILY, params=query))
    with client_for(
        native.session, materialized_read=projection, projection_active_from=active_from
    ) as client:
        old_read = checked_json(client.get(DAILY, params=historical))
        ready = checked_json(client.get(DAILY, params=query))
        absent = checked_json(client.get(DAILY, params=dict(query, day="2026-11-12")))
        pinned = checked_json(client.get(DAILY, params=dict(query, version=VERSION)))
    assert old_read == before_switch
    assert unbound["version"] == pinned["version"] == VERSION
    assert ready["rows"][0]["source"] == "derived_weekly_projection"
    assert (
        ready["version"] is None and ready["projection_version"] == "weekly-projection"
    )
    assert ready["missing"]["assessed"] is False
    assert (
        absent["rows"] == [] and absent["coverage"]["state"] == "PROJECTION_UNAVAILABLE"
    )
    assert len(native.calls) == 4
    assert native.calls[-1][1]["version"] == VERSION
    assert len(observed) == 2
    assert observed[0] == (
        STOCK_WEEK,
        active_from,
        dict(market=1, offset=0, limit=100),
    )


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
                native_row(market, instrument),
                trading_day=week_ends[offset],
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


def test_star_cdr_week_uses_the_shanghai_daily_identity():
    store = DailyInputStore()
    with client_for(runtime=local_runtime(store)) as client:
        doc = checked_json(
            client.get(DAILY, params=dict(STOCK_SCOPE, market=1, instrument="689009"))
        )
    assert (store.calls[0]["market"], store.calls[0]["instrument"]) == (1, "689009")
    assert doc["rows"][0]["code"] == "sh689009"
    assert doc["source"] == "derived_daily" and doc["provider_requests"] == 0
