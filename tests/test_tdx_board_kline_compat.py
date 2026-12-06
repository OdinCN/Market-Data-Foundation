"""Legacy URLs exercise the public reader with synthetic retained relations only."""

import copy
import socket
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

import jsonschema
import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.historical.tdx_board_kline import BoardKline
from market_data_foundation.historical.tdx_board_kline_postgres import (
    PostgresBoardKlineStore,
)
from market_data_foundation.web.tdx_board_kline_api import board_kline_router

DAILY = "/api/r5/tdx/sector/daily"
WEEKLY = "/api/r5/tdx/sector/weekly"
FIRST = datetime(2024, 1, 6, 12, tzinfo=UTC)
SECOND = FIRST + timedelta(days=7)
OLD, NEW = "synthetic-week-a", "synthetic-week-b"
CAT_OLD, CAT_NEW = "synthetic-directory-a", "synthetic-directory-b"
BOARD, ORPHAN, STATS = (
    "tdx:board:sh:" + code for code in ("889901", "889902", "889999")
)


def native_row(
    identity, monday, available, *, close=101005, final=True, evidence=False
):
    source_day = monday + timedelta(days=4 if final else 2)
    row = dict(
        sector_id=identity,
        quote_code="sh" + identity[-6:],
        categories=["industry"],
        trading_day=source_day,
        week_start=monday,
        week_end=monday + timedelta(days=4),
        source_native_day=source_day,
        received_at=available - timedelta(hours=1),
        received_at_raw=(available - timedelta(hours=1)).isoformat(),
        first_available_at=available,
        is_final=final,
        open_native=100005,
        high_native=102010,
        low_native=99000,
        close_native=close,
        volume_native=27,
        amount_native=7654000,
        native_price_unit="0.001 index point",
        native_volume_unit="lot",
        native_amount_unit="0.001 CNY",
        raw_sha256="a" * 64,
        content_digest="b" * 64,
    )
    if evidence:
        row["extra"] = dict(
            observed_at=(available - timedelta(hours=1)).isoformat(),
            daily_reconciliation={"status": "VERIFIED", "missing_sessions": []},
            native_context_summary=[{"classification": "synthetic_context_verified"}],
            is_complete=False,
            bar_state="synthetic_retained_state",
            artifact="opaque-fixture-locator-must-not-be-copied",
        )
    return row


class Relations(PostgresBoardKlineStore):
    """Model function results, not PostgreSQL execution or a provider fallback.

    Exercise the real SQL builder and BoardKline policy; the fixture interprets
    public function parameters so publication and row changes affect HTTP reads.
    """

    def __init__(self):
        super().__init__(None, "mdf_sector_fixture")
        self.calls = []
        self.now = SECOND
        self.catalogs = [(CAT_OLD, FIRST - timedelta(days=1)), (CAT_NEW, SECOND)]
        monday = date(2024, 1, 1)
        original = native_row(BOARD, monday, FIRST, evidence=True)
        orphan = native_row(ORPHAN, monday, FIRST)
        statistics = native_row(STATS, monday, FIRST)
        statistics["categories"] = ["statistics"]
        self.releases = {
            OLD: (FIRST, [original, orphan, statistics]),
            NEW: (
                SECOND,
                [
                    original,
                    orphan,
                    statistics,
                    native_row(BOARD, monday + timedelta(days=7), SECOND, final=False),
                ],
            ),
        }

    @contextmanager
    def session(self):
        yield BoardKline(self, lambda: self.now)

    def fetch(self, statement, params):
        query = statement.as_string()
        self.calls.append((query, copy.deepcopy(params)))
        # Only the three existing public functions, never private tables/content.
        assert '"mdf_sector_fixture".' in query
        assert all(
            token not in query
            for token in (
                "weekly_bar",
                "weekly_release",
                "publications",
                "contents",
                "daily_at",
            )
        )
        if query.startswith("SELECT version_id FROM"):
            cutoff, _, fixed = params
            visible = [
                (version, at)
                for version, at in self.catalogs
                if at <= cutoff and fixed in (None, version)
            ]
            return [{"version_id": visible[-1][0]}] if visible else []
        if "WHERE sector_id=" in query and "WITH RECURSIVE" not in query:
            return [{"present": 1}] if params["sector_id"] == STATS else []
        if query.startswith("SELECT version_identity"):
            visible = [
                (version, at)
                for version, (at, _) in self.releases.items()
                if at <= params["cutoff"] and params["fixed"] in (None, version)
            ]
            visible.sort(key=lambda item: (item[1], item[0]))
            return [{"version_identity": visible[-1][0]}] if visible else []
        assert "WITH RECURSIVE" in query
        assert (
            "weekly_at" in query
            and "c.position+1000" in query
            and "c.size=1000" in query
        )
        assert "NOT EXISTS" in query and "'statistics'" in query
        selected = self.releases.get(params["version"])
        rows = copy.deepcopy(selected[1]) if selected else []
        start, end = params["start"], params["end"]
        rows = [
            row
            for row in rows
            if row["sector_id"] != STATS
            and (params["sector_id"] is None or row["sector_id"] == params["sector_id"])
            and (params["category"] is None or params["category"] in row["categories"])
            and (
                start is None
                or row["week_start"] >= start - timedelta(days=start.weekday())
            )
            and (
                end is None or row["week_start"] <= end - timedelta(days=end.weekday())
            )
        ]
        for row in rows:
            row.update(
                version_identity=params["version"], snapshot_available_at=selected[0]
            )
        if "candidates AS" in query:
            assert "jsonb_build_array(jsonb_build_object(" in query
            choices = {}
            for row in rows:
                identity = row["sector_id"]
                known = identity != ORPHAN and params["catalog"] != "none"
                membership = dict(
                    sector_id=identity, category="industry", name="Synthetic board"
                )
                choice = choices.setdefault(
                    identity,
                    dict(
                        sector_id=identity,
                        code=row["quote_code"],
                        quote_code=row["quote_code"],
                        name="Synthetic board" if known else None,
                        category="industry",
                        start=row["trading_day"],
                        end=row["trading_day"],
                        identity_evidence="published_directory"
                        if known
                        else "retained_identity",
                        memberships=[membership] if known else [],
                    ),
                )
                choice["start"] = min(choice["start"], row["trading_day"])
                choice["end"] = max(choice["end"], row["trading_day"])
            rows = [
                row
                for row in choices.values()
                if params["search"].lower()
                in (row["sector_id"] + " " + (row["name"] or "")).lower()
            ]
            rows.sort(key=lambda row: row["sector_id"])
        else:
            if start is None:
                latest = max((row["week_start"] for row in rows), default=None)
                rows = [row for row in rows if row["week_start"] == latest]
            rows.sort(key=lambda row: row["sector_id"])
            rows.sort(
                key=lambda row: row["trading_day"], reverse="trading_day DESC" in query
            )
            for row in rows:
                known = row["sector_id"] != ORPHAN and params["catalog"] != "none"
                row.update(
                    name="Synthetic board" if known else None,
                    identity_evidence="published_directory"
                    if known
                    else "retained_identity",
                )
        return [
            dict(
                total=len(rows),
                rows=rows[params["offset"] : params["offset"] + params["limit"]],
            )
        ]


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("compatibility reads must not connect to databases or providers")

    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


def make_client(session=None):
    app = FastAPI()
    app.include_router(board_kline_router(read_session=session))
    return TestClient(app)


@pytest.fixture
def retained():
    relations = Relations()
    with make_client(relations.session) as client:
        yield client, relations


def checked(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["provider_requests"] == 0
    if status != 200:
        assert body["status"] == "NOT_AVAILABLE"
    return body


def test_old_fixed_query_and_main_week_have_identical_business_facts(retained):
    client, store = retained
    params = dict(
        start="2024-01-02",
        end="2024-01-04",
        as_of=SECOND.isoformat(),
        local_only="true",
        limit=1,
        offset=0,
        order="desc",
        category="industry",
        sector_id=BOARD,
        board_version=CAT_OLD,
        version=OLD,
    )
    old = checked(client.get(WEEKLY + "/query", params=params))
    current = checked(client.get(DAILY + "/query", params={**params, "period": "1w"}))
    assert old["total"] == current["total"] == 1
    row = old["rows"][0]
    assert row["instrument"] == current["rows"][0]["instrument"] == "889901"
    assert "sector_id" not in row and "quote_code" not in row
    assert current["rows"][0]["sector_id"] == BOARD
    assert current["rows"][0]["quote_code"] == "sh889901"
    assert (
        row["open"],
        row["high"],
        row["low"],
        row["close"],
        row["volume"],
        row["amount"],
    ) == (
        100005,
        102010,
        99000,
        101005,
        27,
        7654000,
    )
    assert row["prices"]["close"] == "101.005" and row["amount_yuan"] == "7654"
    assert row["economic_units"] == "go-v1.0.0-native-weekly-r1"
    modern_row = current["rows"][0]
    for field in (
        "instrument",
        "trading_day",
        "week_start",
        "week_end",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "available_at",
        "version",
        "raw_sha256",
    ):
        assert row[field] == modern_row[field]
    assert modern_row["economic_units"] == "go-v1.0.0-native-board-r1"
    assert old["read_mode"] == "restricted_local" and old["next_offset"] is None
    assert old["version"] == OLD and "board_version" not in old
    assert current["board_version"] == CAT_OLD
    assert (
        old["coverage"] is old["execution_scope"] is old["execution_request_id"] is None
    )
    assert old["missing"] == dict(
        assessed=False, rows=[], total=0, offset=0, limit=100, next_offset=None
    )
    assert len([query for query, _ in store.calls if "WITH RECURSIVE" in query]) == 2


def test_cutoff_fixed_versions_and_repeated_row_first_availability(retained):
    client, store = retained
    before = (FIRST - timedelta(microseconds=1)).isoformat()
    empty = checked(client.get(WEEKLY + "/query", params={"as_of": before}))
    assert empty["rows"] == [] and empty["version"] is None and empty["total"] == 0
    first = checked(client.get(WEEKLY + "/query", params={"as_of": FIRST.isoformat()}))
    assert first["version"] == OLD and first["total"] == 2
    hidden = checked(
        client.get(
            WEEKLY + "/query", params={"as_of": FIRST.isoformat(), "version": NEW}
        ),
        400,
    )
    assert hidden["classification"] == "tdx_board_kline_version_unavailable"
    result = checked(
        client.get(
            WEEKLY + "/query", params={"as_of": SECOND.isoformat(), "sector_id": BOARD}
        )
    )
    assert result["version"] == NEW and result["total"] == 2
    partial, repeated = result["rows"]
    assert partial["is_final"] is False and partial["bar_state"] == "partial"
    assert partial["source_trading_day"] == "2024-01-10"
    assert partial["received_at"] == (SECOND - timedelta(hours=1)).isoformat()
    assert "received_at_raw" not in partial
    assert (
        repeated["available_at"] == repeated["first_available_at"] == FIRST.isoformat()
    )
    assert repeated["snapshot_available_at"] == SECOND.isoformat()
    assert repeated["raw_sha256"] == "a" * 64 and "content_digest" not in repeated
    assert repeated["daily_reconciliation"]["status"] == "VERIFIED"
    assert repeated["native_context_checks"] == [
        {"classification": "synthetic_context_verified"}
    ]
    assert (
        repeated["is_complete"] is False
        and repeated["bar_state"] == "synthetic_retained_state"
    )
    assert "opaque-fixture-locator" not in str(result)
    assert (
        "daily_reconciliation" not in partial
        and partial["native_context_checks"] is None
    )
    # An absent week in a pinned publication stays absent; no older-row fallback.
    assert (
        checked(
            client.get(WEEKLY + "/query", params={"version": OLD, "day": "2024-01-10"})
        )["rows"]
        == []
    )
    store.now = SECOND + timedelta(days=20)
    again = checked(
        client.get(
            WEEKLY + "/query", params={"as_of": FIRST.isoformat(), "version": OLD}
        )
    )
    assert again == first


@pytest.mark.parametrize(
    "day", ["2024-01-01", "2024-01-03", "2024-01-05", "2024-01-07"]
)
@pytest.mark.parametrize("period", [None, "1w", "week"])
def test_old_week_day_aliases_and_original_six_digit_identity(retained, day, period):
    client, _ = retained
    params = dict(
        market="1",
        instrument="889901",
        day=day,
        basis="native",
        security_type="sector",
        latest="false",
    )
    if period:
        params["period"] = period
    result = checked(client.get(WEEKLY + "/query", params=params))
    assert result["period"] == "1w" and result["total"] == 1
    assert result["rows"][0]["week_start"] == "2024-01-01"


@pytest.mark.parametrize(
    ("bounds", "total"),
    [
        ({}, 3),
        ({"start": "2024-01-09"}, 1),
        ({"end": "2024-01-04"}, 2),
        ({"start": "2024-01-02", "end": "2024-01-11"}, 3),
    ],
)
def test_legacy_open_ranges_do_not_change_main_newest_week_default(
    retained, bounds, total
):
    client, _ = retained
    result = checked(client.get(WEEKLY + "/query", params=bounds))
    assert result["total"] == total
    current = checked(client.get(DAILY + "/query", params={"period": "1w"}))
    assert current["total"] == 1 and current["rows"][0]["week_start"] == "2024-01-08"


@pytest.mark.parametrize("local_only", [None, "true", "1", "false", "0"])
def test_explicit_local_and_historical_queries_have_zero_provider_paths(
    retained, local_only
):
    client, _ = retained
    params = {"local_only": local_only} if local_only is not None else {}
    local = checked(client.get(WEEKLY + "/query", params=params))
    assert local["local_only"] is True and local["read_mode"] == "local_only"
    historical = checked(
        client.get(WEEKLY + "/query", params={**params, "as_of": FIRST.isoformat()})
    )
    assert historical["read_mode"] == "restricted_local"


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_pages_pin_cutoff_directory_and_weekly_version_despite_new_releases(
    retained, order
):
    client, store = retained
    params = {"limit": 1, "order": order, "board_version": CAT_NEW}
    pages = [checked(client.get(WEEKLY + "/query", params=params))]
    first = pages[0]
    store.now += timedelta(days=10)
    store.releases["synthetic-future"] = (store.now, [])
    pins = {key: first[key] for key in ("as_of", "version")}
    while pages[-1]["next_offset"] is not None:
        pages.append(
            checked(
                client.get(
                    WEEKLY + "/query",
                    params={**params, **pins, "offset": pages[-1]["next_offset"]},
                )
            )
        )
    assert len(pages) == 3 and all(page["total"] == 3 for page in pages)
    keys = [
        (page["rows"][0]["trading_day"], page["rows"][0]["instrument"])
        for page in pages
    ]
    assert len(set(keys)) == 3
    expected = [
        ("2024-01-05", "889901"),
        ("2024-01-05", "889902"),
        ("2024-01-10", "889901"),
    ]
    assert keys == (expected if order == "asc" else [expected[2], *expected[:2]])
    assert all(all(page[key] == value for key, value in pins.items()) for page in pages)
    beyond = checked(
        client.get(WEEKLY + "/query", params={**params, **pins, "offset": 99})
    )
    assert (
        beyond["rows"] == [] and beyond["total"] == 3 and beyond["next_offset"] is None
    )


def test_selector_preserves_old_code_memberships_and_honest_local_defaults(retained):
    client, _ = retained
    result = checked(
        client.get(WEEKLY + "/instruments", params={"as_of": FIRST.isoformat()})
    )
    assert [row["instrument"] for row in result["rows"]] == ["889901", "889902"]
    assert [row["code"] for row in result["rows"]] == ["sh889901", "sh889902"]
    assert all(row["market"] == 1 for row in result["rows"])
    assert result["directory_versions"] == {"sector-list": CAT_OLD}
    assert result["query_defaults"] == {"end": "2024-01-05"}
    assert result["rows"][0]["memberships"][0]["sector_id"] == BOARD
    orphan = result["rows"][1]
    assert orphan["memberships"] == [] and orphan["name"] is None
    assert orphan["identity_evidence"] == "retained_identity"
    selected = checked(
        client.get(
            WEEKLY + "/instruments", params={"selection": ORPHAN, "search": "889902"}
        )
    )
    assert [row["instrument"] for row in selected["rows"]] == ["889902"]
    missing = checked(client.get(WEEKLY + "/instruments", params={"search": "absent"}))
    assert missing["rows"] == [] and missing["query_defaults"] == {"end": None}


@pytest.mark.parametrize("method", ["query", "instruments"])
def test_statistics_identity_cannot_enter_ordinary_board_routes(retained, method):
    client, store = retained
    body = checked(client.get(WEEKLY + "/" + method, params={"sector_id": STATS}), 400)
    assert body["classification"] == "tdx_weekly_sector_identity"
    assert not any("WITH RECURSIVE" in query for query, _ in store.calls)


@pytest.mark.parametrize(
    ("params", "classification"),
    [
        ({"period": "1d"}, "tdx_weekly_period"),
        ({"security_type": "stock"}, "tdx_weekly_security_type"),
        ({"basis": "adjusted"}, "tdx_weekly_native_basis"),
        ({"latest": "true"}, "tdx_weekly_latest"),
        ({"market": "3"}, "tdx_weekly_market"),
        ({"market": "1", "instrument": "１２３４５６"}, "tdx_weekly_instrument"),
        ({"instrument": "889901"}, "tdx_weekly_exchange_required"),
        ({"market": "0", "instrument": "889901"}, "tdx_weekly_identity_outside_family"),
        (
            {"market": "1", "instrument": "889902", "sector_id": BOARD},
            "tdx_weekly_sector_identity",
        ),
        ({"local_only": "yes"}, "tdx_weekly_local_only"),
        ({"category": "statistics"}, "tdx_weekly_category"),
        ({"order": "random"}, "tdx_weekly_query"),
        ({"as_of": ""}, "tdx_weekly_empty_cutoff_or_identity"),
        ({"as_of": "2024-01-06T12:00:00"}, "tdx_weekly_as_of_zone"),
        ({"as_of": "invalid"}, "tdx_invalid_parameter"),
        ({"start": "2024-02-30"}, "tdx_invalid_parameter"),
        ({"start": "2024-01-12", "end": "2024-01-01"}, "tdx_weekly_query_range"),
        ({"day": "2024-01-03", "start": "2024-01-02"}, "tdx_weekly_range"),
        ({"offset": "-1"}, "tdx_weekly_pagination"),
        ({"offset": "2147483648"}, "tdx_weekly_pagination"),
        ({"limit": "1001"}, "tdx_weekly_pagination"),
        ({"missing_offset": "-1"}, "tdx_weekly_missing_pagination"),
        ({"missing_limit": "1001"}, "tdx_weekly_missing_pagination"),
        ({"request_id": "synthetic-execution"}, "tdx_weekly_execution_not_assembled"),
        ({"directory_versions": "{}"}, "tdx_weekly_execution_not_assembled"),
        ({"unknown": "true"}, "tdx_weekly_parameters"),
        ([("period", "1w"), ("period", "week")], "tdx_weekly_parameters"),
    ],
)
def test_legacy_parameter_errors_are_exact_and_precede_any_read(
    retained, params, classification
):
    client, store = retained
    body = checked(client.get(WEEKLY + "/query", params=params), 400)
    assert body["classification"] == classification
    assert not store.calls


def test_pin_conflicts_and_unknown_catalog_are_errors_not_empty_success(retained):
    client, _ = retained
    for params, classification in [
        ({"version": OLD, "snapshot_id": NEW}, "tdx_board_kline_version_unavailable"),
        ({"version": "synthetic-missing"}, "tdx_board_kline_version_unavailable"),
        ({"board_version": "synthetic-missing"}, "tdx_board_kline_catalog_unavailable"),
    ]:
        assert (
            checked(client.get(WEEKLY + "/query", params=params), 400)["classification"]
            == classification
        )
    missing = checked(
        client.get(WEEKLY + "/query", params={"missing_offset": 7, "missing_limit": 3})
    )
    assert missing["missing"] == dict(
        assessed=False, rows=[], total=0, offset=7, limit=3, next_offset=None
    )
    for market in ("0", "2"):
        assert (
            checked(client.get(WEEKLY + "/query", params={"market": market}))["total"]
            == 0
        )


def test_openapi_help_actual_errors_and_get_only_contract(retained):
    client, _ = retained
    schema = client.get("/openapi.json").json()
    for method in ("query", "instruments", "help"):
        path = WEEKLY + "/" + method
        assert set(schema["paths"][path]) == {"get"}
        assert "422" in schema["paths"][path]["get"]["responses"]
        assert client.post(path, json={}).status_code == 405
    for method in ("query", "instruments"):
        operation = schema["paths"][WEEKLY + "/" + method]["get"]
        assert set(operation["responses"]) == {"200", "400", "422", "503"}
        parameter_names = {p["name"] for p in operation["parameters"]}
        assert {
            "period",
            "as_of",
            "version",
            "board_version",
            "offset",
            "limit",
        } <= parameter_names
        assert all(not p["required"] for p in operation["parameters"])
        good = checked(client.get(WEEKLY + "/" + method))
        jsonschema.validate(
            good,
            operation["responses"]["200"]["content"]["application/json"]["schema"],
            format_checker=jsonschema.FormatChecker(),
        )
        bad = checked(client.get(WEEKLY + "/" + method, params={"period": "1d"}), 400)
        jsonschema.validate(
            bad, operation["responses"]["400"]["content"]["application/json"]["schema"]
        )
    help_body = checked(client.get(WEEKLY + "/help"))
    assert help_body["period"] == "1w" and help_body["wire_period"] == 5
    assert help_body["query"] == WEEKLY + "/query"
    assert help_body["jobs"] is help_body["plan"] is help_body["strategy"] is None
    with make_client() as unmounted:
        for method in ("query", "instruments"):
            body = checked(unmounted.get(WEEKLY + "/" + method), 503)
            assert body["classification"] == "tdx_board_kline_reader_not_assembled"
            error_schema = schema["paths"][WEEKLY + "/" + method]["get"]["responses"][
                "503"
            ]["content"]["application/json"]["schema"]
            jsonschema.validate(body, error_schema)
        checked(unmounted.get(WEEKLY + "/help"))


def test_read_failure_is_classified_without_exposing_exception_or_falling_back():
    @contextmanager
    def failed():
        raise RuntimeError("opaque synthetic backend detail")
        yield

    with make_client(failed) as client:
        for method in ("query", "instruments"):
            body = checked(client.get(WEEKLY + "/" + method), 503)
            assert body["classification"] == "tdx_board_kline_read_unavailable"
            assert "opaque" not in str(body)


def test_old_route_keeps_unverified_units_and_unknown_completion_unknown(retained):
    client, store = retained
    row = store.releases[NEW][1][-1]
    row.pop("is_final")
    for kind in ("price", "volume", "amount"):
        row.pop("native_" + kind + "_unit")
    result = checked(client.get(WEEKLY + "/query", params={"day": "2024-01-10"}))
    observed = result["rows"][0]
    assert observed["economic_units"] == "UNVERIFIED"
    assert observed["close"] == 101005 and observed["volume"] == 27
    assert (
        observed["is_final"] is observed["is_complete"] is observed["bar_state"] is None
    )
    assert all(
        key not in observed
        for key in ("prices", "price_unit", "volume_lots", "amount_yuan")
    )


def test_legacy_thousand_row_boundary_preserves_exact_total_and_outer_page(retained):
    client, store = retained
    rows = [
        native_row("tdx:board:sh:" + str(770000 + index), date(2024, 1, 1), FIRST)
        for index in range(1002)
    ]
    store.releases[NEW] = (SECOND, rows)
    params = dict(
        start="2024-01-02", end="2024-01-04", limit=1000, board_version=CAT_NEW
    )
    first = checked(client.get(WEEKLY + "/query", params=params))
    pins = {key: first[key] for key in ("as_of", "version")}
    second = checked(
        client.get(
            WEEKLY + "/query",
            params={
                **params,
                **pins,
                "offset": first["next_offset"],
            },
        )
    )
    assert first["total"] == second["total"] == 1002
    assert len(first["rows"]) == first["next_offset"] == 1000
    assert len(second["rows"]) == 2 and second["next_offset"] is None
    codes = [row["instrument"] for row in first["rows"] + second["rows"]]
    assert codes == [str(770000 + index) for index in range(1002)]


def test_legacy_evidence_uses_selected_canonical_row_and_release(retained, monkeypatch):
    client, store = retained
    monkeypatch.setattr(
        store, "canonical", psycopg.sql.Identifier("mdf_canonical_fixture")
    )
    fetch_native = store.fetch
    canonical_calls = []
    old_time = "2024-01-06T10:59:59.999999567Z"
    memberships = [
        {
            "category": "industry",
            "sector_id": "tdx:industry:tdxhy.tdx:889901",
            "name": "Retained classification",
        }
    ]
    expected_context = [{"classification": "published-release-evidence"}]

    def fetch(statement, params):
        query = statement.as_string()
        if '"mdf_canonical_fixture".' not in query:
            response = fetch_native(statement, params)
            for record in response:
                for ordinal, row in enumerate(record.get("rows", []), 1):
                    row["ordinal"] = ordinal
            return response
        canonical_calls.append(query)
        if ".weekly_release" in query:
            assert params == ([OLD],)
            return [
                {
                    "version_identity": OLD,
                    "context": {
                        "sh889901": expected_context,
                        "sh889902": ["other board"],
                    },
                }
            ]
        [key] = params[0].obj
        assert key["version_identity"] == OLD
        assert key["ordinal"] == 1
        assert key["trading_day"] == date(2024, 1, 5)
        assert key["quote_code"] == "sh889901" and key["raw_sha256"] == "a" * 64
        assert "weekly_bar" in query and "weekly_publication" in query
        return [
            {
                "version_identity": OLD,
                "ordinal": 1,
                "quote_code": "sh889901",
                "first_available_at": FIRST.isoformat(),
                "snapshot_available_at": FIRST.isoformat(),
                "extra": {
                    "received_at": old_time,
                    "security_id": "sector:sh889901",
                    "security_type": "sector",
                    "source_request_offset": 0,
                    "source_count": 91,
                    "memberships": memberships,
                    "daily_reconciliation": {"state": "COMPLETE_DAILY_EVIDENCE"},
                    "artifact": "internal-only",
                },
            }
        ]

    monkeypatch.setattr(store, "fetch", fetch)
    params = dict(
        as_of=SECOND.isoformat(),
        version=OLD,
        board_version=CAT_OLD,
        sector_id=BOARD,
        start="2024-01-02",
        end="2024-01-04",
    )
    old = checked(client.get(WEEKLY + "/query", params=params))
    [observed] = old["rows"]
    assert observed["received_at"] == old_time
    assert observed["security_id"] == "sector:sh889901"
    assert observed["security_type"] == "sector"
    assert observed["source_request_offset"] == 0 and observed["source_count"] == 91
    assert observed["memberships"] == memberships
    assert observed["daily_reconciliation"] == {"state": "COMPLETE_DAILY_EVIDENCE"}
    assert observed["native_context_checks"] == expected_context
    assert observed["raw_sha256"] == "a" * 64
    assert "artifact" not in observed
    assert {"board_version", "search_as_of", "snapshot_id"}.isdisjoint(old)
    assert len(canonical_calls) == 2

    current = checked(client.get(DAILY + "/query", params={**params, "period": "1w"}))
    [modern] = current["rows"]
    assert modern["instrument"] == observed["instrument"]
    assert modern["sector_id"] == BOARD and modern["quote_code"] == "sh889901"
    assert modern["received_at"] != old_time
    assert modern["received_at_raw"] == (FIRST - timedelta(hours=1)).isoformat()
    assert current["board_version"] == CAT_OLD and len(canonical_calls) == 2
