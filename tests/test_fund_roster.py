"""Deterministic read-side qualification, with sources and database IO forbidden."""

from contextlib import nullcontext
from copy import deepcopy
from functools import partial

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.fund_roster import project, resolve_index
from market_data_foundation.historical.fund_roster_contract import DEFINITION, PREFIX
from market_data_foundation.historical.fund_roster_postgres import public_namespace
from market_data_foundation.web.fund_roster_api import fund_roster_router
from market_data_foundation.web.package_catalog import PackageCatalog
from tests.fund_roster_fixture import (
    FIRST,
    ID,
    REVISED,
    SOURCE,
    TICK,
    Store,
    member,
    reader,
    target,
)


@pytest.fixture(autouse=True)
def no_io(monkeypatch):
    import socket

    import requests

    def forbidden(*args, **kwargs):
        pytest.fail("fund reader attempted external IO")

    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def test_history_boundary_and_missing_old_fields():
    service = reader()
    before = service.query(as_of=REVISED - TICK, security_type="all", order="asc")
    at = service.query(as_of=REVISED, security_type="all", order="asc")
    assert before["index_snapshot_id"] == "none"
    assert before["rows"][0]["management_style"] == []
    assert before["rows"][0]["tracking_target"] is None
    assert at["rows"][0]["index_link"]["official_id"] == ID
    assert before["rows"][4]["product_group"] is None
    assert before["rows"][4]["limit_20pct_status"] == "unknown"
    assert at["product_group_counts"] == dict(etf=2, lof=1, closed=1, reits=1)
    assert at["provider_requests"] == before["provider_requests"] == 0
    assert service.query(as_of=FIRST - TICK)["status"] == "NO_PUBLICATION"
    with pytest.raises(ContractError, match="version_unavailable"):
        service.query(as_of=REVISED - TICK, version="fund-b")


def test_active_enhanced_and_legacy_default():
    result = reader().query(security_type="all", order="asc")
    active, enhanced = result["rows"][1:3]
    assert active["tracking_target"] is None
    assert active["source_tracking_target"] == {}
    assert active["performance_benchmark"] == "样本指数收益率 × 80%"
    assert active["index_link"]["status"] == "active_not_applicable"
    assert enhanced["product_group"] == "lof"
    assert enhanced["index_link"]["official_id"] == ID
    assert reader().query()["total"] == 2
    assert (
        reader().query(security_type="all", management_style="指数增强")["total"] == 1
    )


def test_page_pins_both_publications_and_full_options():
    store = Store()
    service = reader(store)
    first = service.query(security_type="all", limit=2)
    second = service.query(
        security_type="all",
        limit=2,
        offset=2,
        as_of=first["as_of"],
        version=first["version"],
        index_snapshot_id=first["index_snapshot_id"],
    )
    assert second["version"] == first["version"]
    assert second["index_snapshot_id"] == first["index_snapshot_id"]
    assert second["options"] == first["options"]
    assert not {r["fund_id"] for r in first["rows"]} & {
        r["fund_id"] for r in second["rows"]
    }
    assert store.calls[-2:] == [
        ("funds", REVISED, "fund-b"),
        ("indices", REVISED, "index-b"),
    ]
    assert (
        service.query(as_of=REVISED - TICK, index_snapshot_id="none")[
            "index_snapshot_id"
        ]
        == "none"
    )


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"management_style": []}, "insufficient_evidence"),
        ({"subtype_evidence": []}, "insufficient_evidence"),
        ({"tracking_method": "via_etf"}, "indirect_or_non_index"),
        (
            {"tracking_target": target(identity=None) | {"resolution": "family_only"}},
            "external_index_namespace",
        ),
        (
            {"tracking_target": target(identity="index:1:009999")},
            "unverified_source_identity",
        ),
        (
            {"tracking_target": target(code="0099", identity=None)},
            "unverified_source_identity",
        ),
        (
            {"tracking_target": dict(target_type="非指数", name="样本非指数目标")},
            "no_index_target",
        ),
        (
            {"tracking_target": target(code="external-family", identity=None)},
            "unverified_source_identity",
        ),
    ],
)
def test_insufficient_identity_never_promotes(change, expected):
    store = Store()
    row = store.rows[0] | change
    result = resolve_index(project(row, REVISED), store.members)
    assert result["official_id"] is None
    assert result["status"] == expected


def test_exact_alias_collision_and_multiple_quote_routes():
    store = Store()
    row = store.rows[0]
    row["tracking_target"] = target(code="999999", identity="series:sse:009999")
    store.members[0]["quote_routes"] = ["route-a", "route-b"]
    assert resolve_index(project(row, REVISED), store.members)["official_id"] == ID
    other = dict(
        store.members[0],
        official_id="series:cni:009999",
        source_official_ids=["series:sse:009999"],
    )
    row["tracking_target"] = target(identity="series:sse:009999")
    assert (
        resolve_index(project(row, REVISED), [*store.members, other])["status"]
        == "ambiguous"
    )
    # No quote route is needed to establish official identity.
    store.members[0].pop("quote_routes")
    assert resolve_index(project(row, REVISED), store.members)["official_id"] == ID


def test_future_fact_rejected_and_private_material_excluded():
    row = member("519990", subtype_available_at=REVISED + TICK)
    with pytest.raises(ContractError, match="future_classification"):
        project(row, REVISED)
    row = member(
        "519990",
        provenance={"private_path": "/private/original"},
        member_evidence=[
            SOURCE | dict(original="private", directory_material="/private/path")
        ],
    )
    result = project(row, REVISED)
    assert "private" not in str(result)
    assert result["member_evidence"][0]["source_url"] == SOURCE["source_url"]


def test_search_and_attributes_keep_unknown_distinct():
    store = Store()
    store.rows[0].update(
        turnaround_status="eligible",
        limit_20pct_status="applies",
        investment_direction=["股票型"],
        investment_scope=["跨市场"],
        tags=["样本标签"],
        trading_rules=["T+0基金"],
    )
    service = reader(store)
    assert (
        service.query(
            search="SH519990",
            turnaround_status="yes",
            limit_20pct=True,
            investment_direction="股票型",
            investment_scope="跨市场",
            tag="样本标签",
            trading_rule="T+0基金",
        )["total"]
        == 1
    )
    assert service.query(search="SZ519990")["total"] == 0
    assert (
        service.query(
            security_type="all", product_group="reits", turnaround_status="unknown"
        )["total"]
        == 1
    )
    assert service.query(search="yangbenjijin519990")["total"] == 1


def test_api_filters_errors_counts_and_no_writes():
    app = FastAPI()
    app.include_router(fund_roster_router(read_session=partial(nullcontext, reader())))
    with TestClient(app) as client:
        result = client.get(PREFIX + "/query?security_type=all").json()
        filters = client.get(PREFIX + "/filters").json()
        assert "rows" not in filters
        assert filters["options"] == result["options"]
        assert filters["product_group_counts"] == result["product_group_counts"]
        assert client.post(PREFIX + "/query").status_code == 405
        assert client.get(PREFIX + "/help").json()["provider_requests"] == 0
        for query in (
            "as_of=2026-05-11T12:00:00",
            "limit=101",
            "market=2",
            "projection=madeup",
            "search=a&search=b",
            "x=1",
            "limit=-1",
            "product_group=madeup",
        ):
            response = client.get(PREFIX + "/query?" + query)
            assert response.status_code == 400, query
            assert response.json()["provider_requests"] == 0
    broken = FastAPI()

    def failed():
        raise RuntimeError("private connection detail")

    broken.include_router(fund_roster_router(read_session=failed))
    with TestClient(broken) as client:
        response = client.get(PREFIX + "/query")
        assert response.status_code == 503
        assert "private" not in response.text


def test_catalog_is_read_only_and_namespace_is_constrained():
    catalog = PackageCatalog()
    cap = next(
        c for c in catalog.package("tdx").capabilities if c.capability_id == "etf_list"
    )
    assert cap.definition_ref.identity == DEFINITION.identity
    assert "etf_list" in catalog.read_only_capability_ids("tdx")
    assert all(e.binding_contract is None for e in catalog.entries["tdx", "etf_list"])
    assert public_namespace("mdf_fund") == "mdf_fund"
    with pytest.raises(ContractError):
        public_namespace("mdf_fund; DROP SCHEMA anything")


def test_duplicate_fund_identity_fails_closed():
    store = Store()
    store.rows.append(deepcopy(store.rows[0]))
    with pytest.raises(ContractError, match="duplicate_member"):
        reader(store).query()


def test_joint_official_id_is_catalog_defined_not_inferred_from_a_prefix():
    store = Store()
    store.members[0]["official_id"] = "index:joint:009999"
    store.rows[0]["tracking_target"]["index_id"] = "index:joint:009999"
    result = reader(store).query(order="asc")
    assert result["rows"][0]["index_link"]["official_id"] == "index:joint:009999"


def test_existing_subtype_filters_and_bounded_detail():
    store = Store()
    store.rows[0].update(
        fund_subtypes=[dict(value="broad", label="宽基")],
        fund_classification_tags=[
            dict(value="smart_beta", label="Smart Beta"),
            dict(value="stock_connect", label="港股通"),
        ],
    )
    result = reader(store).query(
        security_type="fund",
        fund_subtype="broad",
        fund_classification_tags="smart_beta,stock_connect",
    )
    assert result["total"] == 1
    assert result["filters"] == result["options"]
    assert result["options"]["fund_subtype"] == [dict(value="broad", label="宽基")]
    detail = reader(store).query(
        projection="detail",
        market=1,
        instrument="519990",
        limit=1,
        version="fund-b",
        as_of=REVISED,
    )
    assert (
        detail["rows"][0]["subtype_evidence"][0]["source_url"] == SOURCE["source_url"]
    )
    with pytest.raises(ContractError, match="detail_identity"):
        reader(store).query(projection="detail")


@pytest.mark.parametrize(
    "source",
    [
        {"note": "unqualified"},
        {"source_url": "file:///private/source"},
        {"source_url": "https://user:password@fixture.invalid/source"},
    ],
)
def test_non_public_or_empty_source_does_not_qualify_a_link(source):
    store = Store()
    store.rows[0]["subtype_evidence"] = [source]
    result = reader(store).query(order="asc")
    assert result["rows"][0]["index_link"]["status"] == "insufficient_evidence"
    assert "password" not in str(result)


def test_host_composition_exposes_retained_asset_with_only_local_read(
    tmp_path, monkeypatch
):
    from tests.test_cpi_timeseries_web_host import client, setup

    app, *_ = setup(
        tmp_path, monkeypatch, fund_roster_read_session=partial(nullcontext, reader())
    )
    with client(app) as http:
        response = http.get(PREFIX + "/query?security_type=fund")
        assert response.status_code == 200
        assert response.json()["provider_requests"] == 0
        package = http.get("/api/r5/packages/tdx").json()
        asset = next(
            a for a in package["assets"] if a["identity"] == DEFINITION.identity
        )
        revision = asset["revisions"][0]
        assert revision["local_read"]["allowed"] is True
        for action in ("collect", "plan", "upstream_read"):
            assert revision[action]["allowed"] is False
        assert "etf_list" in package["configuration_readonly_capability_ids"]
        assert (
            http.request("GET", PREFIX + "/query", content=b"body").status_code == 400
        )


def test_readonly_transaction_is_established_before_either_store_reads():
    from market_data_foundation.historical.fund_roster_postgres import (
        fund_roster_session,
    )

    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def transaction(self):
            return nullcontext()

        def execute(self, statement):
            calls.append(statement)
            return self

        def fetchone(self):
            return (REVISED,)

    with fund_roster_session("mdf_fund_fixture", connector=Connection)() as service:
        assert service.clock() == REVISED
        assert service.store.connection is not None
    assert calls == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SELECT transaction_timestamp()",
    ]
