"""Same-path HTTP regressions for the controller's fund compatibility review."""

from contextlib import nullcontext
from copy import deepcopy
from functools import partial
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import RaiseException

from market_data_foundation.historical.fund_roster import FundRosterReader
from market_data_foundation.historical.fund_roster_contract import PREFIX
from market_data_foundation.historical.fund_roster_postgres import PostgresFundStore
from market_data_foundation.web.fund_roster_api import fund_roster_router
from tests.fund_roster_fixture import (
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
def forbid_external_io(monkeypatch):
    import socket

    import requests

    def forbidden(*args, **kwargs):
        pytest.fail("compatibility regression attempted external IO")

    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)


def client(service):
    app = FastAPI()
    app.include_router(fund_roster_router(read_session=partial(nullcontext, service)))
    return TestClient(app)


def test_legacy_defaults_full_group_scope_and_explicit_strict_etf():
    with client(reader()) as http:
        default = http.get(PREFIX + "/query").json()
        assert default["projection"] == "full"
        assert default["security_type"] == "etf"
        assert default["limit"] == 100
        assert [r["instrument"] for r in default["rows"]] == ["519991", "519990"]
        assert "classification_groups" in default["rows"][0]
        group = http.get(PREFIX + "/query", params={"product_group": "lof"}).json()
        assert group["security_type"] == "fund" and group["total"] == 1
        strict = http.get(
            PREFIX + "/query", params={"product_group": "lof", "security_type": "etf"}
        ).json()
        assert strict["total"] == 0
        assert http.get(PREFIX + "/query?security_type=fund").json()["total"] == 6
        assert default["provider_requests"] == group["provider_requests"] == 0


def test_nullable_limit_column_is_independent_from_not_applicable_status_and_counts():
    store = Store()
    store.rows += [
        dict(
            member(code, "挂牌开放式基金（仅申赎）"),
            access_scope="subscription",
            limit_20pct=value,
            limit_20pct_status="not_applicable",
            turnaround_status="not_applicable",
        )
        for code, value in [("519996", None), ("519997", False)]
    ]
    with client(reader(store)) as http:
        params = dict(
            security_type="fund",
            access_scope="subscription",
            limit_20pct_status="not_applicable",
        )
        for value, expected in (("unknown", "519996"), ("false", "519997")):
            body = http.get(
                PREFIX + "/query", params=params | dict(limit_20pct=value)
            ).json()
            assert body["total"] == 1
            assert body["rows"][0]["instrument"] == expected
        assert (
            http.get(
                PREFIX + "/query", params=params | dict(limit_20pct="true")
            ).json()["total"]
            == 0
        )
        filters = http.get(
            PREFIX + "/filters?access_scope=subscription&market=1"
        ).json()
        assert filters["total"] == filters["stats"]["all"] == 8
        assert filters["filters"]["limit_20pct"] == [True, False, "unknown"]
        assert filters["options"]["limit_20pct_status"] == [
            "applies",
            "not_applies",
            "unknown",
            "not_applicable",
        ]
        assert filters["trading_rule_counts"] == {
            dimension: dict(yes=0, no=0, unknown=0, not_applicable=2)
            for dimension in ("turnaround", "limit_20pct")
        }
        assert filters["provider_requests"] == 0


@pytest.mark.parametrize(
    "extra",
    [
        "security_type=fund",
        "search=sample",
        "limit=1",
        "instrument=519990",
        "limit_20pct=unknown",
        "projection=detail",
    ],
)
def test_filters_retains_its_distinct_parameter_contract(extra):
    with client(reader()) as http:
        response = http.get(PREFIX + "/filters?" + extra)
        assert response.status_code == 400
        assert response.json()["provider_requests"] == 0


def test_pinned_detail_preserves_identity_and_all_three_publication_pins():
    store = Store()
    store.rows[3].update(
        classification_groups=[
            dict(
                phase="first_issue",
                value="energy",
                label="样本能源",
                project_id="synthetic-project",
            )
        ],
        subtype_evidence=[SOURCE],
        subtype_available_at=REVISED,
    )
    with client(reader(store)) as http:
        pins = dict(
            version="fund-b", as_of=REVISED.isoformat(), index_snapshot_id="index-b"
        )
        params = dict(
            security_type="fund",
            projection="detail",
            market=1,
            instrument="519993",
            limit=1,
        )
        response = http.get(PREFIX + "/query", params=params | pins)
        assert response.status_code == 200
        body = response.json()
        assert (
            body["version"] == pins["version"]
            and body["index_snapshot_id"] == pins["index_snapshot_id"]
        )
        assert body["as_of"] == pins["as_of"]
        (row,) = body["rows"]
        assert row["fund_id"] == "fund:SH:519993"
        assert row["security_id"] == "synthetic-quote:519993"
        assert row["classification_groups"][0]["project_id"] == "synthetic-project"
        assert row["subtype_evidence"][0]["source_url"] == SOURCE["source_url"]
        assert row["tdx_reference_evidence"] and row["turnaround_evidence"]
        assert store.calls[-3:] == [
            ("funds", REVISED, "fund-b"),
            ("indices", REVISED, "index-b"),
            ("detail", REVISED, "fund-b", "fund:SH:519993"),
        ]
        for missing in ("version", "as_of"):
            incomplete = params | pins
            incomplete.pop(missing)
            assert http.get(PREFIX + "/query", params=incomplete).status_code == 400


def test_old_tracking_target_is_unchanged_while_exact_source_id_resolves_canonical():
    store = Store()
    original = target(identity="series:sse:009999")
    store.rows[0]["tracking_target"] = deepcopy(original)
    with client(reader(store)) as http:
        body = http.get(PREFIX + "/query?instrument=519990").json()
        (row,) = body["rows"]
        assert row["tracking_target"] == original
        assert row["index_link"]["official_id"] == ID
        assert row["index_link"]["snapshot_id"] == body["index_snapshot_id"]


@pytest.mark.parametrize(
    "method,identity,code,expected",
    [
        ("direct", None, "009999", None),
        (None, ID, "009999", None),
        ("via_etf", ID, "009999", None),
        ("direct", "index:joint:009999", None, "index:joint:009999"),
    ],
)
def test_no_naked_code_or_indirect_join_but_exact_joint_id_is_accepted(
    method, identity, code, expected
):
    store = Store()
    if identity and identity.startswith("index:joint:"):
        store.members[0]["official_id"] = identity
    original = target(code=code, identity=identity)
    store.rows[0].update(tracking_target=deepcopy(original), tracking_method=method)
    with client(reader(store)) as http:
        row = http.get(PREFIX + "/query?instrument=519990").json()["rows"][0]
        assert row["tracking_target"] == original
        assert row["index_link"]["official_id"] == expected


def test_cutoff_boundary_full_summary_and_detail_do_not_use_future_classification():
    with client(reader()) as http:
        for cutoff, version, index in (
            (REVISED - TICK, "fund-a", "none"),
            (REVISED, "fund-b", "index-b"),
        ):
            pins = dict(
                version=version, as_of=cutoff.isoformat(), index_snapshot_id=index
            )
            for projection in ("full", "summary", "detail"):
                body = http.get(
                    PREFIX + "/query",
                    params=pins
                    | dict(
                        projection=projection, market=1, instrument="519990", limit=1
                    ),
                ).json()
                (row,) = body["rows"]
                assert row["index_link"]["official_id"] == (
                    ID if cutoff == REVISED else None
                )
                assert body["version"] == version and body["index_snapshot_id"] == index
                assert body["provider_requests"] == 0
            first = http.get(
                PREFIX + "/query", params=pins | dict(security_type="fund", limit=2)
            ).json()
            second = http.get(
                PREFIX + "/query",
                params=pins | dict(security_type="fund", limit=2, offset=2),
            ).json()
            assert not {r["fund_id"] for r in first["rows"]} & {
                r["fund_id"] for r in second["rows"]
            }


class ServerRaise(RaiseException):
    def __init__(self, classification):
        super().__init__("private raw server response")
        self.classification = classification

    @property
    def diag(self):
        return SimpleNamespace(message_primary=self.classification)


@pytest.mark.parametrize(
    "error,status,classification",
    [
        (
            ServerRaise("tdx_etf_version_unavailable"),
            400,
            "tdx_etf_version_unavailable",
        ),
        (
            ServerRaise("private raw server response"),
            503,
            "fund_roster_read_unavailable",
        ),
        (
            psycopg.OperationalError("private connection response"),
            503,
            "fund_roster_read_unavailable",
        ),
    ],
)
def test_real_pg_error_boundary_maps_only_whitelisted_future_version(
    error, status, classification
):
    class Connection:
        def cursor(self, **kwargs):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement, params):
            assert ".release_at(" in statement.as_string()
            raise error

    service = FundRosterReader(
        PostgresFundStore(Connection(), "mdf_fund_fixture"), clock=lambda: REVISED
    )
    with client(service) as http:
        response = http.get(PREFIX + "/query?version=future")
        assert response.status_code == status
        assert response.json() == dict(
            classification=classification, provider_requests=0
        )
        assert "private" not in response.text


def test_detail_uses_existing_public_functions_with_same_cutoff_and_version():
    calls = []

    class Connection:
        def cursor(self, **kwargs):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement, params):
            if isinstance(statement, str):
                assert "to_regprocedure" in statement
                self.rows = [("available",)]
            else:
                query = statement.as_string()
                calls.append((query, params))
                if ".source_materials" in query:
                    self.rows = [
                        dict(
                            provider="tdx",
                            kind="groups",
                            label="sample",
                            source_url=SOURCE["source_url"],
                        )
                    ]
                else:
                    assert ".turnaround_evidence_at(" in query
                    self.rows = [dict(status="yes", available_at=REVISED)]
            return self

        def fetchone(self):
            return self.rows[0]

        def fetchall(self):
            return self.rows

    store = PostgresFundStore(Connection(), "mdf_fund_fixture")
    result = store.detail(
        REVISED, "fund-b", dict(market=1, instrument="519993", tdx_groups=["sample"])
    )
    assert result["tdx_reference_evidence"][0]["provider"] == "tdx"
    assert result["turnaround_evidence"]["status"] == "yes"
    assert calls[0][1] == ("fund-b", ["sample"], [])
    assert calls[1][1] == (REVISED, "fund-b", 1, "519993")


@pytest.mark.parametrize(
    "params",
    [
        {"fund_classification_tags": "smart_beta,smart_beta"},
        {"fund_classification_tags": ""},
        {"fund_classification_tags": "bad!"},
        {"fund_classification_tags": ",".join("a" + str(i) for i in range(17))},
        {"fund_subtype": "INVALID"},
    ],
)
def test_subtype_keys_and_classification_tag_sets_keep_legacy_validation(params):
    with client(reader()) as http:
        response = http.get(PREFIX + "/query", params=params)
        assert response.status_code == 400
