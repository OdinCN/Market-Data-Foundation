"""Synthetic old directory facets alongside the public official-series contract."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.historical import index_roster_contract as contract
from market_data_foundation.historical.index_relational_reader import (
    RelationalIndexCatalogReader,
    legacy_directory_facets,
)
from market_data_foundation.web.tdx_index_catalog_api import catalog_router

PREFIX = "/api/r5/tdx/index/roster"
CUTOFF = datetime(2042, 3, 7, tzinfo=UTC)


def directory_row(sid, market, publisher, category, *, code="009991", name="样本甲"):
    return dict(
        security_id=sid,
        instrument=code,
        name=name,
        market=market,
        quote_channel="standard",
        quote_market=market,
        category_hints=[],
        official_identities=[
            dict(
                official_id="official:" + code,
                publisher=publisher,
                source_category=category,
            )
        ],
    )


def test_legacy_facets_keep_old_categories_global_options_and_order():
    rows = [
        directory_row("route-a", 7, "SSE", None),
        directory_row("route-b", 2, "CNI", "规模", code="009992", name="样本乙"),
        directory_row("route-c", 0, "BSE", "主题", code="009993", name="样本丙"),
    ]
    q = dict(search="009991", metadata_only=False, index_category="all")
    expected = dict(
        index_categories=[
            dict(value="all", label="全部指数", count=1),
            dict(value="unclassified", label="未分类", count=1),
        ],
        publishers=["BSE", "CNI", "SSE"],
        quote_markets=[0, 2, 7],
    )
    assert legacy_directory_facets(rows, q) == expected
    # Official filters do not rewrite old source_category or global options.
    assert (
        legacy_directory_facets(rows, dict(q, compiler="新官方机构", series="sse"))
        == expected
    )
    all_facets = legacy_directory_facets(rows, dict(q, search=""))
    assert [r["value"] for r in all_facets["index_categories"]] == [
        "all",
        "unclassified",
        "主题",
        "规模",
    ]
    empty = legacy_directory_facets([], q)
    assert empty == dict(
        index_categories=[
            dict(value="all", label="全部指数", count=0),
            dict(value="unclassified", label="未分类", count=0),
        ],
        publishers=[],
        quote_markets=[],
    )


def test_metadata_deduplicates_old_products_and_retains_zero_unclassified():
    rows = [directory_row("a", 1, "SSE", "规模"), directory_row("b", 7, "SSE", "规模")]
    local = directory_row("local", 1, "SSE", "其他", code="880991")
    rows.append(local)
    result = legacy_directory_facets(
        rows,
        dict(
            search="",
            metadata_only=True,
            index_category="all",
        ),
    )
    assert result["index_categories"] == [
        dict(value="all", label="全部指数", count=1),
        dict(value="unclassified", label="未分类", count=0),
        dict(value="规模", label="规模", count=1),
    ]


class Reader(RelationalIndexCatalogReader):
    def __init__(self):
        self.calls = []
        self.clock = lambda: CUTOFF
        self._picker = SimpleNamespace(roster_ids=lambda snapshot, search: None)

    def select(self, cutoff, snapshot_id, *, projection):
        self.calls.append(("select", cutoff, snapshot_id))
        return dict(
            version_identity="synthetic-old",
            has_official_series=True,
            header={},
            official_header={},
            definition_revision="r3",
            available_at=CUTOFF,
            has_source_only_returns=False,
        )

    def coverage_context(self, cutoff, upper):
        self.calls.append(("coverage", cutoff, upper))
        return dict(
            coverage_snapshot_id=upper or "synthetic-coverage",
            coverage_available_at=CUTOFF,
        )

    def official(self, q):
        self.calls.append(("official", deepcopy(q)))
        return dict(
            counts=dict(
                total=1,
                coverage_summary={},
                identity_counts={},
                compiler_options=[dict(value="官方编制机构", count=1)],
                category_options=[dict(value="官方分类", count=1)],
            ),
            daily_inventory_status="NOT_QUERIED",
            page_ids=[],
            catalog_coverage=[],
            filtered_coverage=[],
        )

    def fetch(self, statement, params):
        self.calls.append(("facets", deepcopy(params)))
        assert "index_effective_event_ids" in statement
        assert "d.version_identity=%(vid)s" in statement
        assert "%(vid)s,%(cutoff)s,%(upper)s" in statement
        return [directory_row("synthetic-route", 1, "SSE", None)]


@pytest.mark.parametrize("route", ["query", "metadata"])
def test_http_uses_one_pinned_directory_and_coverage_for_both_facet_contracts(route):
    reader = Reader()
    app = FastAPI()
    app.include_router(catalog_router(reader))
    with TestClient(app) as client:
        reply = client.get(
            PREFIX + "/" + route,
            params=dict(
                as_of=CUTOFF.isoformat(),
                snapshot_id="synthetic-old",
                coverage_snapshot_id="none",
                search="009991",
                compiler="官方编制机构",
                index_category="官方分类",
                view="official_series",
            ),
        )
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["publishers"] == ["SSE"] and body["quote_markets"] == [1]
    assert body["index_categories"][-1] == dict(
        value="unclassified", label="未分类", count=1
    )
    assert body["compiler_options"] == [dict(value="官方编制机构", count=1)]
    assert body["category_options"] == [dict(value="官方分类", count=1)]
    facts = [call[1] for call in reader.calls if call[0] in {"official", "facets"}]
    assert len(facts) == 2
    for q in facts:
        assert (q["vid"], q["cutoff"], q["upper"]) == ("synthetic-old", CUTOFF, "none")
        assert q["compiler"] == "官方编制机构" and q["index_category"] == "官方分类"
    assert ("rows" in body) is (route == "query")


@pytest.mark.parametrize(
    "params",
    [
        {"limit": "bad"},
        {"offset": "-1"},
        {"limit": "0"},
        {"as_of": "bad"},
        {"as_of": "2042-03-07T00:00:00"},
        [("series", "sse"), ("series", "csi")],
        {"unknown": "x"},
    ],
)
def test_index_hand_parsed_get_errors_are_400_not_422(params):
    reader = Reader()
    app = FastAPI()
    app.include_router(catalog_router(reader))
    with TestClient(app) as client:
        reply = client.get(PREFIX + "/query", params=params)
    assert reply.status_code == 400, reply.text
    assert "classification" in reply.json() and "detail" not in reply.json()
    assert reader.calls == []


class PageReader(Reader):
    official_id = "series:sse:009991"
    security_id = "index:1:009991"

    def __init__(self, category):
        super().__init__()
        self.directory = directory_row(
            self.security_id, 1, "SSE", category, name="原始行情简称"
        )
        self.directory.update(
            raw_sha256="a" * 64,
            row_locator="data[20]",
            tested_periods=["1d"],
            resolved_official_ids=[self.official_id],
        )
        self.directory_rows = [self.directory]
        self.daily_inventory = None

    def official(self, q):
        data = super().official(q)
        return dict(
            data,
            page_ids=[self.official_id],
            page_routes=[
                dict(
                    security_id=self.security_id,
                    official_id=self.official_id,
                    tested_periods=["1d"],
                    daily_available=True,
                )
            ],
            page_native_states=[],
        )

    def fetch(self, statement, params):
        assert (params["vid"], params["cutoff"], params["upper"]) == (
            "synthetic-old",
            CUTOFF,
            "none",
        )
        if "WITH events AS MATERIALIZED" in statement:
            return self.directory_rows
        if "FROM __SCHEMA__.index_primary " in statement:
            return [
                dict(
                    official_id=self.official_id,
                    official_code="009991",
                    official_name="新版官方全称",
                    index_category="新版官方分类",
                    series="sse",
                    base_date=None,
                    publish_date=None,
                    base_point=None,
                    base_point_type=None,
                    has_related_returns=False,
                    has_series_memberships=True,
                    extension=dict(compiler_name="官方编制机构"),
                )
            ]
        if "FROM __SCHEMA__.index_membership" in statement:
            return [dict(official_id=self.official_id, series="sse")]
        if "FROM __SCHEMA__.index_route" in statement:
            return [dict(official_id=self.official_id, security_id=self.security_id)]
        assert any(
            table in statement
            for table in (
                "index_source_record",
                "index_related_code",
                "index_organization",
            )
        )
        return []

    def prepare_routes(self, params, routes):
        directory = {row["security_id"]: row for row in self.directory_rows}
        params["route_cache"] = {
            route["security_id"]: contract.decorate(
                dict(directory[route["security_id"]], **route)
            )
            for route in routes
        }
        params["route_event_order"] = {}

    def native_page(self, q, states):
        return [
            dict(
                official_id=self.official_id,
                period=period,
                native=dict(
                    event_id=None, status="not_sampled", native_available=False
                ),
            )
            for period in contract.PERIODS
        ]


@pytest.mark.parametrize(
    ("source_category", "legacy_category"),
    [(None, "unclassified"), ("  历史来源分类  ", "历史来源分类")],
)
def test_omitted_view_preserves_retained_route_fields(source_category, legacy_category):
    reader = PageReader(source_category)
    app = FastAPI()
    app.include_router(catalog_router(reader))
    params = dict(
        as_of=CUTOFF.isoformat(),
        snapshot_id="synthetic-old",
        coverage_snapshot_id="none",
        search="009991",
    )
    with TestClient(app) as client:
        default = client.get(PREFIX + "/query", params=params)
        explicit = client.get(
            PREFIX + "/query", params=dict(params, view="official_series")
        )
    assert default.status_code == explicit.status_code == 200, (
        default.text,
        explicit.text,
    )
    legacy, official = default.json(), explicit.json()
    (old_row,), (official_row,) = legacy["rows"], official["rows"]
    assert set(legacy) == {
        "title",
        "snapshot_id",
        "available_at",
        "as_of",
        "qualification",
        "definition_revision",
        "provider_requests",
        "local_only",
        "publishers",
        "quote_markets",
        "index_categories",
        "offset",
        "limit",
        "next_offset",
        "total",
        "rows",
    }
    assert old_row["name"] == "原始行情简称"
    assert old_row["index_category"] == legacy_category
    assert "native_kline" not in old_row
    assert "official_id" not in old_row
    assert official_row["name"] == "新版官方全称"
    assert official_row["index_category"] == "新版官方分类"
    assert official_row["compiler_name"] == "官方编制机构"
    assert old_row["security_id"] == reader.security_id
    assert old_row["official_identities"] == reader.directory["official_identities"]
    assert official_row["official_id"] == reader.official_id
    assert old_row["raw_sha256"] == "a" * 64
    assert old_row["row_locator"] == "data[20]"


def test_bare_query_filters_and_pages_retained_routes_before_reading_evidence():
    reader = PageReader(None)
    reader.directory_rows += [
        directory_row("index:0:009992", 0, "SZSE", None, code="009992", name="Straße"),
        directory_row("index:2:009991", 2, "SSE", None, name="STRASSE"),
    ]
    for row in reader.directory_rows:
        row.setdefault("tested_periods", [])
    app = FastAPI()
    app.include_router(catalog_router(reader))
    params = dict(
        as_of=CUTOFF.isoformat(),
        snapshot_id="synthetic-old",
        coverage_snapshot_id="none",
        search="STRASSE",
        limit=1,
    )
    with TestClient(app) as client:
        responses = [
            client.get(PREFIX + "/query", params=dict(params, offset=offset))
            for offset in range(3)
        ]
    assert [r.status_code for r in responses] == [200, 200, 200]
    first, second, empty = map(lambda r: r.json(), responses)
    assert first["total"] == second["total"] == empty["total"] == 2
    assert first["next_offset"] == 1
    assert second["next_offset"] is empty["next_offset"] is None
    assert [r["security_id"] for r in first["rows"] + second["rows"]] == [
        "index:0:009992",
        "index:2:009991",
    ]
    assert empty["rows"] == []
    assert all(call[0] != "official" for call in reader.calls)


def test_bare_query_checks_daily_inventory_using_resolved_identity():
    reader = PageReader(None)
    reader.revoked_periods = lambda query: set()

    def inventory(routes, *, cutoff, upper, upper_at):
        assert (cutoff, upper, upper_at) == (CUTOFF, "none", CUTOFF)
        assert routes == [
            {"security_id": reader.security_id, "official_id": reader.official_id}
        ]
        return {(reader.official_id, reader.security_id)}

    reader.daily_inventory = inventory
    app = FastAPI()
    app.include_router(catalog_router(reader))
    with TestClient(app) as client:
        response = client.get(
            PREFIX + "/query",
            params=dict(
                as_of=CUTOFF.isoformat(),
                snapshot_id="synthetic-old",
                coverage_snapshot_id="none",
                search="009991",
            ),
        )
    assert response.status_code == 200, response.text
    (row,) = response.json()["rows"]
    assert row["daily_available"] is True
    assert row["official_identities"] == reader.directory["official_identities"]
