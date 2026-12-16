"""Offline compatibility checks for the native index HTTP read routes."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest
from starlette.requests import Request

from market_data_foundation.historical.index_kline import IndexKline, Selection
from market_data_foundation.historical.index_kline_store import Page, Store
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)
from market_data_foundation.web.tdx_index_kline_api import (
    DAILY,
    PREFIX,
    WEEKLY,
    kline_router,
)

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
MON = date(2026, 11, 23)
WED = date(2026, 11, 25)
THU = date(2026, 11, 26)
FRI = date(2026, 11, 27)
SH = "index:1:000001"
SZ = "index:0:399001"
BJ = "index:2:899050"
EX = "tdx-ex:62:5:950108"
SSE = "series:sse:000001"
CSI = "series:sse:950108"
UNITS = "TDX_STANDARD_INDEX_POINTS_LOTS_CNY"
EX_UNITS = "EXHQ_NATIVE_INDEX_PRICE_ACTIVITY_UNVERIFIED"


def invoke(router, path, params=""):
    endpoint = next(r.endpoint for r in router.routes if r.path == path)
    qs = params if isinstance(params, str) else urlencode(params)
    req = Request(dict(type="http", query_string=qs.encode(), headers=[]))
    response = endpoint(req) if not path.endswith("/help") else endpoint()
    assert response.headers["cache-control"] == "no-store"
    body = json.loads(response.body)
    assert body["provider_requests"] == 0
    return response.status_code, body


def row(
    day,
    *,
    period="1d",
    sid=SH,
    official=SSE,
    version="v-old",
    source_run="run-old",
    available=NOW - timedelta(hours=1),
):
    return dict(
        official_id=official,
        security_id=sid,
        open=Decimal("123.041"),
        high=Decimal("129.000"),
        low=Decimal("121.026"),
        close=Decimal("127.025"),
        volume=None if sid == EX else 101,
        amount=None if sid == EX else Decimal("789.123"),
        available_at=available,
        observed_at=available - timedelta(seconds=1),
        source_available_at=available,
        identity_snapshot="directory-held",
        identity_verified_at=available,
        units=EX_UNITS if sid == EX else UNITS,
        evidence_ref="synthetic-reference",
        evidence_sha256="a" * 64,
        source_version=version,
        source_run=source_run,
        period=period,
        slot=day,
        week_end=FRI if period == "1w" else None,
        source_date=THU if period == "1w" else day,
        is_complete=False if period == "1w" else None,
    )


def interval(rows):
    days = [r["week_end"] or r["slot"] for r in rows]
    return min(days, default=None), max(days, default=None)


class RetainedFixture:
    """Model the public store interface and record every selected filter."""

    def __init__(self):
        self.rows = [
            row(WED),
            row(THU, version="v-new", source_run="run-new"),
            row(FRI),
            row(WED, sid=EX, official=CSI),
            row(FRI, sid=SZ, official="series:szse:399001"),
            row(MON - timedelta(days=7), period="1w"),
            row(MON, period="1w"),
            row(MON, period="1w", sid=EX, official=CSI),
        ]
        self.last_read = None

    def visible(self, args):
        pairs = set(zip(args["official_ids"], args["security_ids"], strict=True))
        rows = [
            r
            for r in self.rows
            if (r["official_id"], r["security_id"]) in pairs
            and r["period"] == args["period"]
            and r["available_at"] <= args["cutoff"]
            and not (
                args.get("exclude_read_through")
                and r["source_version"].startswith("read-through:")
            )
            and (args["start"] is None or r["slot"] >= args["start"])
            and (args["end"] is None or r["slot"] <= args["end"])
            and args["source_version"] in (None, r["source_version"])
            and args["source_run"] in (None, r["source_run"])
        ]
        if args["latest"] and rows:
            last = max(r["slot"] for r in rows)
            rows = [r for r in rows if r["slot"] == last]
        return rows

    def read(self, conn, args, *, slots=False, order="desc"):
        self.last_read = args, slots, order
        rows = sorted(
            self.visible(args),
            key=lambda r: (r["slot"], r["official_id"]),
            reverse=order == "desc",
        )
        first, last = interval(rows)
        observed = {r["slot"] for r in rows}
        return Page(
            rows[args["offset"] : args["offset"] + args["limit"]],
            len(rows),
            first,
            last,
            {r["slot"] for r in rows if r["is_complete"] is not False},
            observed,
            set(),
            set(),
        )

    def instruments(self, conn, args):
        rows = {}
        for row in self.visible(args):
            sid = row["security_id"]
            family, market, *key = sid.split(":")
            item = rows.setdefault(
                sid,
                dict(
                    security_id=sid,
                    quote_channel="standard" if family == "index" else "exhq",
                    market=int(market),
                    instrument=key[-1],
                    start=row["slot"],
                    end=row["slot"],
                ),
            )
            item["start"] = min(item["start"], row["slot"])
            item["end"] = max(item["end"], row["slot"])
        return list(rows.values())

    def execute(self, conn, statement, args):
        assert "index_kline_ingest" in statement and "coverage" in statement
        assert "min(source_date)" in statement
        rows = {}
        for r in self.visible(args):
            key = (r["official_id"], r["security_id"])
            item = rows.setdefault(
                key,
                dict(
                    official_id=key[0],
                    security_id=key[1],
                    observed_start=r["source_date"],
                    observed_end=r["source_date"],
                ),
            )
            item["observed_start"] = min(item["observed_start"], r["source_date"])
            item["observed_end"] = max(item["observed_end"], r["source_date"])
        return list(rows.values())


class CatalogFixture:
    def fetch(self, statement, params):
        if "index_directory_row" in statement:
            assert params == {"snapshot": "directory-current"}
            return [dict(market=0, instrument="399001")]
        assert "index_resolved_routes" in statement
        assert params["upper"] == "coverage-current"
        return [dict(official_id=SSE, security_id=SH, name="合成标准指数")]


class Reader(IndexKline):
    def __init__(self):
        self.daily_derivation_enabled = True  # Simulated qualification, no live IO.
        self.conn = object()
        self.store = RetainedFixture()
        self.catalog = CatalogFixture()
        self.head = NOW
        self.calls = []
        self.routes = [
            dict(official_id=official, security_id=sid)
            for official, sid in (
                (SSE, SH),
                (CSI, EX),
                ("series:szse:399001", SZ),
                ("series:bse:899050", BJ),
            )
        ]

    def selection(self, period, identity, as_of, snapshot_id, upper):
        self.calls.append((period, identity, as_of, snapshot_id, upper))
        cutoff = as_of or self.head
        if cutoff.utcoffset() is None or cutoff > self.head:
            raise IndexRelationalUnavailable("fixture_cutoff_unavailable")
        snapshot_id = snapshot_id or "directory-current"
        selection = Selection(
            cutoff,
            snapshot_id,
            upper or "coverage-current",
            cutoff,
            self.routes,
            official_catalog=True,
        )
        if identity:
            return Selection(
                cutoff,
                snapshot_id,
                selection.coverage,
                cutoff,
                self.admitted_identity(self.routes, identity, snapshot_id),
                True,
            )
        return selection

    def calendar(self, *, as_of, start, end):
        return {
            start + timedelta(days=i): (start + timedelta(days=i)).weekday() < 5
            for i in range((end - start).days + 1)
        }


@pytest.fixture
def runtime():
    reader = Reader()
    return kline_router(read_session=lambda: nullcontext(reader)), reader


def test_standard_day_uses_legacy_units_on_the_same_public_row(runtime):
    router, reader = runtime
    status, standard = invoke(
        router,
        DAILY + "/query",
        dict(market=1, instrument="000001", day=FRI, local_only="false"),
    )
    assert status == 200 and standard["local_only"] is True
    status, current = invoke(
        router,
        PREFIX + "/query",
        dict(period="1d", official_id=SSE, start=FRI, end=FRI, local_only="true"),
    )
    assert status == 200 and len(standard["rows"]) == len(current["rows"]) == 1
    a, b = standard["rows"][0], current["rows"][0]
    assert a["close"] == 127025 and a["amount"] == 789123
    assert a["prices"]["close"] == "127.025" and a["amount_yuan"] == "789.123"
    assert a["volume_native"] == b["volume"] == 101
    assert Decimal(a["prices"]["close"]) == Decimal(str(b["close"]))
    assert a["trading_day"] == b["date"] == str(FRI)
    assert standard["snapshot_id"] == current["snapshot_id"]
    assert standard["coverage_snapshot_id"] == current["coverage_snapshot_id"]
    assert len(reader.calls) == 2


def test_ordinary_and_exact_version_pins_are_distinct(runtime):
    router, reader = runtime
    status, day = invoke(
        router,
        DAILY + "/query",
        dict(
            market="1",
            instrument="000001",
            start=WED,
            end=FRI,
            version="v-old",
            request_id="run-old",
            order="asc",
        ),
    )
    assert status == 200 and [r["date"] for r in day["rows"]] == [str(WED), str(FRI)]
    assert reader.calls[-1][3] is None
    args, slots, direction = reader.store.last_read
    assert args["source_version"] == "v-old" and args["source_run"] == "run-old"
    assert slots and direction == "asc"
    status, exact = invoke(
        router,
        DAILY + "/query",
        dict(security_id=SH, day=FRI, version="older-directory"),
    )
    assert status == 200 and reader.calls[-1][3] == "older-directory"
    args, _, _ = reader.store.last_read
    assert args["source_version"] is None and args["exact_sid"]
    assert exact["rows"][0]["Close"] == 127025 and exact["rows"][0]["close"] == 127.025
    assert exact["units"] == UNITS


def test_ordinary_route_can_use_other_admitted_route_owned_by_same_series(runtime):
    router, reader = runtime
    alt = "tdx-ex:62:5:000001"
    reader.routes.append(dict(official_id=SSE, security_id=alt))
    reader.store.rows.append(row(WED, sid=alt))
    assert (
        invoke(router, DAILY + "/query", dict(market=1, instrument="000001", day=WED))[
            0
        ]
        == 200
    )
    assert set(reader.store.last_read[0]["security_ids"]) == {SH, alt}
    assert invoke(router, DAILY + "/query", dict(security_id=SH, day=WED))[0] == 200
    assert reader.store.last_read[0]["security_ids"] == [SH]


def test_exact_exhq_never_invents_native_integer_aliases_or_activity(runtime):
    router, _ = runtime
    status, body = invoke(
        router,
        WEEKLY + "/query",
        dict(
            quote_channel="exhq",
            quote_market=62,
            quote_category=5,
            instrument="950108",
            day=WED,
        ),
    )
    assert status == 200 and body["security_id"] == EX and body["units"] == EX_UNITS
    (r,) = body["rows"]
    assert "Close" not in r and r["volume"] is r["amount"] is None
    assert r["source_trading_day"] == str(THU) and r["trading_day"] == str(FRI)
    assert r["is_final"] is False


def test_week_alias_and_latest_only_for_ordinary_no_date_query(runtime):
    router, reader = runtime
    standard = dict(market=1, instrument="000001")
    status, weekly = invoke(router, WEEKLY + "/query", standard)
    assert status == 200 and weekly["total"] == 2
    assert reader.store.last_read[0]["latest"] is False
    status, latest = invoke(router, WEEKLY + "/query", standard | dict(latest="true"))
    assert status == 200 and latest["total"] == 1
    assert reader.store.last_read[0]["latest"] is True
    status, exact = invoke(
        router, WEEKLY + "/query", dict(security_id=SH, latest="true")
    )
    assert status == 200 and exact["total"] == 2
    assert reader.store.last_read[0]["latest"] is False
    status, alias = invoke(router, DAILY + "/query", standard | dict(period="week"))
    assert status == 200 and weekly == alias
    status, wed = invoke(router, WEEKLY + "/query", dict(security_id=SH, day=WED))
    assert reader.store.last_read[0]["start"] == reader.store.last_read[0]["end"] == MON
    status2, fri = invoke(router, WEEKLY + "/query", dict(security_id=SH, day=FRI))
    assert status == status2 == 200 and wed["rows"] == fri["rows"]


def test_market_cross_section_and_pinned_page_do_not_switch_snapshot(runtime):
    router, reader = runtime
    params = dict(market=1, start=date(2026, 11, 24), end=FRI, order="desc", limit=1)
    status, page = invoke(router, DAILY + "/query", params)
    assert status == 200 and page["total"] == 3 and page["next_offset"] == 1
    assert reader.store.last_read[0]["security_ids"] == [SH]
    assert reader.store.last_read[1] is False
    reader.head += timedelta(days=1)
    reader.store.rows.append(row(date(2026, 11, 24), available=reader.head))
    fixed = {key: page[key] for key in ("as_of", "snapshot_id", "coverage_snapshot_id")}
    status, page2 = invoke(router, DAILY + "/query", params | fixed | {"offset": 1})
    assert status == 200 and page2["total"] == 3
    assert [r["date"] for r in page2["rows"]] == [str(THU)]
    assert tuple(reader.calls[-1][2:]) == (NOW, "directory-current", "coverage-current")
    status, day = invoke(router, DAILY + "/query", dict(day=FRI, market=0))
    assert status == 200 and [r["security_id"] for r in day["rows"]] == [SZ]


def test_modern_index_week_derives_visible_day_rows_and_preserves_native_pin(runtime):
    router, reader = runtime
    reader.store.rows += [
        dict(row(MON), open=Decimal("100.000"), low=Decimal("99.000")),
        row(MON + timedelta(days=1)),
    ]
    params = dict(
        period="1w", official_id=SSE, start=MON - timedelta(days=7), end=FRI, limit=1
    )
    status, first = invoke(router, PREFIX + "/query", params)
    assert status == 200 and first["total"] == 2 and first["next_offset"] == 1
    (bar,) = first["rows"]
    assert bar["source_mode"] == bar["source"] == "derived_daily"
    assert (bar["week_start"], bar["week_end"], bar["source_date"]) == (
        str(MON),
        str(FRI),
        str(FRI),
    )
    assert (bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]) == (
        100,
        129,
        99,
        127.025,
        505,
    )
    assert bar["is_complete"] is True
    assert bar["version"] is bar["raw_sha256"] is bar["evidence_ref"] is None
    assert bar["input_versions"] == ["v-new", "v-old"]

    reader.head += timedelta(days=1)
    reader.store.rows.append(dict(row(MON, available=reader.head), open=Decimal("90")))
    fixed = dict(
        as_of=first["as_of"],
        catalog_snapshot_id=first["snapshot_id"],
        coverage_snapshot_id=first["coverage_snapshot_id"],
    )
    status, replay = invoke(router, PREFIX + "/query", params | fixed)
    assert status == 200 and replay == first
    status, second = invoke(router, PREFIX + "/query", params | fixed | dict(offset=1))
    assert status == 200 and second["total"] == 2 and second["next_offset"] is None
    assert second["rows"][0]["source_mode"] == "native_retained"
    status, native = invoke(
        router, PREFIX + "/query", params | fixed | dict(weekly_source="native")
    )
    assert status == 200 and native["rows"][0]["raw_sha256"] == "a" * 64
    assert native["rows"][0]["open"] == 123.041


def test_latest_modern_single_index_keeps_unknown_activity_and_partial_week(runtime):
    router, _ = runtime
    params = dict(period="1w", mode="latest", official_id=CSI, as_of=NOW.isoformat())
    status, latest = invoke(router, PREFIX + "/query", params)
    assert status == 200 and latest["coverage_status"] == "partial"
    (bar,) = latest["rows"]
    assert bar["source_mode"] == "derived_daily" and bar["is_complete"] is False
    assert bar["volume"] is bar["amount"] is None
    assert bar["source_date"] == str(WED)
    status, rejected = invoke(
        router, PREFIX + "/query", params | dict(weekly_source="anything")
    )
    assert status == 400 and rejected["classification"] == "tdx_index_weekly_source"


def test_unqualified_daily_projection_preserves_the_existing_weekly_read(runtime):
    router, reader = runtime
    reader.daily_derivation_enabled = False
    params = dict(period="1w", official_id=SSE, start=MON, end=FRI)
    status, unbound = invoke(router, PREFIX + "/query", params)
    native_status, native = invoke(
        router, PREFIX + "/query", params | dict(weekly_source="native")
    )
    assert status == native_status == 200
    assert unbound == native
    assert all(call[0] == "1w" for call in reader.calls)


def test_modern_index_cross_section_reads_materialized_week_and_keeps_raw_opt_in(
    runtime,
):
    router, reader = runtime

    class Projection:
        ready = True

        def tracking_bound(self, family):
            return family == "index"

        def read_at(self, connection, family, week, cutoff, **pins):
            assert family == "index" and week.weekday() == 0 and cutoff == NOW
            assert pins["catalog_version"] == "directory-current"
            assert pins["coverage_version"] == "coverage-current"
            if not self.ready:
                return None
            return dict(
                rows=[dict(week_start=week, week_end=FRI, source_mode="derived_daily")],
                version="projected",
                published_at=NOW,
                source_cutoff=NOW - timedelta(microseconds=1),
                total=1,
                next_offset=None,
                scope={"state": "LOCAL_OBSERVATIONS_ONLY"},
            )

    marker = Projection()
    params = dict(period="1w", mode="cross-section", date=FRI, as_of=NOW.isoformat())
    status, unbound = invoke(router, PREFIX + "/query", params)
    assert status == 200 and unbound["projection_state"] == "unbound"
    reader.weekly_projection = marker
    status, result = invoke(router, PREFIX + "/query", params)
    assert status == 200 and result["projection_state"] == "ready"
    assert (
        result["projection_version"] == "projected" and result["provider_requests"] == 0
    )
    status, original = invoke(
        router, PREFIX + "/query", params | dict(weekly_source="native")
    )
    assert status == 200 and "projection_state" not in original
    marker.ready = False
    status, fallback = invoke(router, PREFIX + "/query", params)
    assert status == 200 and fallback["projection_state"] == "missing_or_stale"


@pytest.mark.parametrize(
    ("path", "parameters", "classification"),
    [
        (WEEKLY, "period=1d", "tdx_weekly_period"),
        (DAILY, "market=0&quote_market=0", "tdx_index_quote_market_conflict"),
        (
            DAILY,
            "security_id=index:1:000001&instrument=399001",
            "tdx_index_quote_identity_mismatch",
        ),
        (DAILY, "security_id=index:1:999999", "tdx_index_quote_identity_unverified"),
        (DAILY, "instrument=000001", "tdx_index_quote_identity_required"),
        (DAILY, "day=20261127", "tdx_index_range"),
        (WEEKLY, "start=2026-11-23&end=2026-11-25&day=2026-11-26", "tdx_index_range"),
        (DAILY, "period=1d&period=1w", "tdx_index_parameters"),
        (WEEKLY, "day=2026-11-27&unknown=1", "tdx_index_parameters"),
        (DAILY, "local_only=maybe", "tdx_index_local_only"),
        (DAILY, "order=anything", "tdx_index_order"),
        (DAILY, "limit=0", "tdx_index_page"),
    ],
)
def test_bad_legacy_requests(runtime, path, parameters, classification):
    router, _ = runtime
    status, body = invoke(router, path + "/query", parameters)
    assert status == 400 and body == {
        "classification": classification,
        "provider_requests": 0,
    }


def test_same_route_with_two_owners_cannot_be_used_as_an_exact_identity(runtime):
    router, reader = runtime
    reader.routes.append(dict(official_id=CSI, security_id=SH))
    status, body = invoke(router, DAILY + "/query", dict(security_id=SH, day=FRI))
    assert (
        status == 400
        and body["classification"] == "tdx_index_quote_identity_unverified"
    )

    status, inventory = invoke(router, DAILY + "/quote-routes")
    assert status == 200 and SH not in {r["security_id"] for r in inventory["rows"]}


def test_quote_routes_report_observed_date_bounds_and_both_periods(runtime):
    router, reader = runtime
    status, body = invoke(
        router,
        DAILY + "/quote-routes",
        dict(
            version="directory-current",
            as_of=NOW.isoformat(),
            coverage_snapshot_id="coverage-current",
        ),
    )
    assert status == 200 and body["coverage_snapshot_id"] == "coverage-current"
    by_id = {r["security_id"]: r for r in body["rows"]}
    assert by_id[SH]["periods"] == ["1d", "1w"]
    assert by_id[SH]["name"] == "合成标准指数"
    assert by_id[EX]["quote_category"] == 5 and by_id[EX]["observed_end"] == str(THU)
    assert all(
        call[3:] == ("directory-current", "coverage-current") for call in reader.calls
    )


def test_weekly_instruments_union_and_daily_status_query_defaults(runtime):
    router, _ = runtime
    status, week = invoke(router, WEEKLY + "/instruments", dict(as_of=NOW.isoformat()))
    assert status == 200
    assert [r["code"] for r in week["rows"]] == ["sh000001", "sz399001"]
    assert week["directory_versions"] == {"index-list": "directory-current"}
    assert week["query_defaults"]["end"] == str(FRI)
    status, daily = invoke(router, DAILY + "/status")
    assert status == 200 and daily["assembled"]
    assert daily["query_defaults"] == {"start": str(WED), "end": str(FRI)}
    assert not daily["collect"] and daily["strategy"] is None


def test_help_is_local_and_missing_assembly_stays_unavailable():
    router = kline_router()
    for path in (DAILY + "/help", WEEKLY + "/help"):
        status, help = invoke(router, path)
        assert status == 200
        assert "/api/r5/tdx/live-workbench" not in json.dumps(help)
    for path in (
        DAILY + "/query",
        DAILY + "/quote-routes",
        DAILY + "/status",
        WEEKLY + "/query",
        WEEKLY + "/instruments",
    ):
        status, body = invoke(router, path)
        assert (
            status == 503
            and body["classification"] == "tdx_index_runtime_not_assembled"
        )


def test_roster_pin_filters_read_through_before_count_and_pagination(monkeypatch):
    store = Store("mdf_p3_canonical_kernel_r1_fixture")
    statements = []

    def execute(_conn, statement, _args):
        statements.append(statement)
        if "count(*) total" in statement:
            return [dict(total=0, first=None, last=None)]
        return []

    monkeypatch.setattr(store, "execute", execute)
    filters = dict(period="1d", exact_sid=True)
    store.read(None, filters)
    store.read(None, dict(filters, exclude_read_through=True))
    exclusion = "AND r.source_version NOT LIKE 'read-through:%%'"
    assert all(exclusion not in statement for statement in statements[:2])
    assert all(
        statement.index(exclusion) < statement.index("), filtered")
        for statement in statements[2:]
    )


@pytest.mark.parametrize(
    ("period", "bound", "tracked"),
    [("1d", True, True), ("1d", False, False), ("1w", True, False)],
)
def test_publication_lookup_precedes_bar_join_for_bound_daily_pages(
    monkeypatch, period, bound, tracked
):
    store = Store("mdf_p3_canonical_kernel_r1_fixture")
    monkeypatch.setattr(store, "_tracking_bound", lambda _: bound)
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [[dict(total=0, first=None, last=None)], [], [], []]
    store.read(
        conn,
        dict(period=period, cutoff=NOW, exact_sid=True, exclude_read_through=True),
        slots=True,
    )
    queries = [call.args[0].as_string() for call in cursor.execute.call_args_list]
    assert len(queries) == 4  # summary, detail, slots, verified empty evidence
    for query in queries:
        if not tracked:
            assert "index_projection_change" not in query
            assert "i.source_version=r.source_version" in query
            continue
        before, after = query.split("), selected AS (")
        assert "SELECT DISTINCT source_version FROM eligible" in before
        assert "r.source_version=%(source_version)s" in before
        assert "r.available_at<=%(cutoff)s" in before
        assert "event_id='release:'||k.release_id" in before
        assert "event_id='publication:'||d.publication_id" in before
        assert before.count("index_kline_ingest") == 1
        assert "index_kline_ingest" not in after
        assert "index_projection_change" not in after
        assert "JOIN active_release r USING(release_id)" in after
        assert "AND r.source_version NOT LIKE 'read-through:%%'" in after
