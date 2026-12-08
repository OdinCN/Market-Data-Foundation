"""Deterministic public ETF list write contract, with no provider or PG traffic."""

import json
from datetime import timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.canonical.repository import InMemoryLedger
from market_data_foundation.historical.fund_roster_contract import DEFINITION, PREFIX
from market_data_foundation.web.tdx_etf_list_write import EtfListWriter, periodic_slot
from market_data_foundation.web.tdx_workbench_reads import PREFIX as WORKBENCH
from tests.tdx_etf_list_fixture import (
    JOBS,
    KIND,
    NAMESPACE,
    NOW,
    ORIGIN,
    SCOPE,
    STRATEGY,
    STRATEGY_PATH,
    Fixture,
)
from tests.test_readonly_host import no_external_io  # noqa: F401

pytestmark = pytest.mark.usefixtures("no_external_io")


def client(app, *, origin=ORIGIN, peer="127.0.0.1"):
    return TestClient(app, base_url=origin, client=(peer, 1234))


def post(http, path, command, status=202, *, origin=ORIGIN):
    response = http.post(path, json=command, headers={"Origin": origin})
    assert response.status_code == status, response.text
    return response.json()


def test_opt_in_and_only_exact_post_routes(tmp_path):
    with pytest.raises(ContractError, match="opt_in_required"):
        EtfListWriter(
            tmp_path / "absent",
            namespace=NAMESPACE,
            ledger_scope=None,
            source=None,
            calendar=None,
            capability_enabled=None,
        )
    assert not (tmp_path / "absent").exists()
    fixture = Fixture(tmp_path)
    identity = str(uuid4())
    command = {"request_id": identity}
    app = fixture.app()
    with client(app) as http:
        assert http.get(JOBS).json() == {"jobs": []}
        assert http.get(JOBS + "/" + identity).status_code == 404
        assert http.get(JOBS[:-4] + "status").json()["write_eligible"] is True
        spec = http.get("/openapi.json").json()["paths"]
        assert {path for path, methods in spec.items() if "post" in methods} == {
            JOBS,
            STRATEGY_PATH,
        }
        assert spec[JOBS]["post"]["requestBody"]["required"]
        assert spec[STRATEGY_PATH]["post"]["requestBody"]["required"]
        for kind in ("etf-daily", "etf-weekly", "sector-list", "index-list"):
            for operation in ("jobs", "strategy"):
                path = f"{WORKBENCH}/{kind}/{operation}"
                assert "post" not in spec.get(path, {})
                post(http, path, command, 405)
        assert http.get(WORKBENCH + "/index-list/jobs").status_code == 503
        post(http, JOBS, command, 405, origin="http://fixture.invalid")
        assert http.post(JOBS, json=command).status_code == 405
        assert (
            http.post(
                JOBS + "?a=b", json=command, headers={"Origin": ORIGIN}
            ).status_code
            == 405
        )
        assert (
            http.post(
                JOBS, json=command, headers={"Origin": ORIGIN, "X-Forwarded-Port": "1"}
            ).status_code
            == 405
        )
        assert (
            http.put(JOBS, json=command, headers={"Origin": ORIGIN}).status_code == 405
        )
        assert (
            post(http, JOBS, {"request_id": identity.upper()}, 400)["classification"]
            == "tdx_live_request_identity"
        )
        assert (
            post(http, JOBS, {"request_id": identity, "history": {}}, 400)[
                "classification"
            ]
            == "tdx_live_history_fields"
        )
        assert (
            post(http, STRATEGY_PATH, {"enabled": 1}, 400)["classification"]
            == "tdx_live_strategy_intent"
        )
        assert http.get(JOBS).json() == {"jobs": []}
    with client(app, peer="192.168.10.25") as http:
        post(http, JOBS, command, 405)
    for ordinary in (True, False):
        readonly = fixture.app(read_only=True, ordinary=ordinary)
        origin = "http://192.168.10.20:18761" if ordinary else ORIGIN
        with client(readonly, origin=origin) as http:
            assert (
                http.get(JOBS).json()["classification"] == "tdx_live_read_not_assembled"
            )
            assert http.get(JOBS[:-4] + "status").status_code == 503
            spec = http.get("/openapi.json").json()["paths"]
            assert JOBS not in spec and STRATEGY_PATH not in spec
            post(http, JOBS, command, 405, origin=origin)
            post(http, STRATEGY_PATH, {"enabled": True}, 405, origin=origin)
            assert http.get(PREFIX + "/query").json()["rows"] == []
    assert fixture.source.scopes == fixture.source.acquisitions == 0


def test_same_id_scope_restart_and_canonical_readback(tmp_path):
    fixture = Fixture(tmp_path)
    fixture.writer = fixture.rebuild(observe=False)
    first, second, third = (str(uuid4()) for _ in range(3))
    request = {"request_id": first}
    with client(fixture.app()) as http:
        accepted = post(http, JOBS, request)
        assert accepted["state"] == "QUEUED" and accepted["adopted_scope"] == SCOPE
        assert not http.get(JOBS[:-4] + "status").json()["write_eligible"]
        assert post(http, JOBS, request) == accepted
        assert http.get(JOBS + "/" + first).json() == accepted
        assert fixture.source.scopes == 1 and fixture.source.acquisitions == 0
    fresh = fixture.rebuild(observe=False)
    fixture.writer = fresh
    fresh.start()
    try:
        with client(fixture.app()) as http:
            terminal = wait_complete(http, first)
            assert terminal["state"] == "COMPLETE"
            assert terminal["rows"] == 7 and terminal["provider_requests"] == 0
            assert terminal["publication_request_id"] == first
            assert terminal["new_versions"] == 1
            assert post(http, JOBS, request) == terminal
            post(http, JOBS, {"request_id": second})
            unchanged = wait_complete(http, second)
            assert unchanged["unchanged"] and unchanged["new_versions"] == 0
            assert unchanged["versions"] == terminal["versions"]
            assert unchanged["publication_request_id"] == first
            versions = fixture.ledger.versions_for_definition(DEFINITION.key)
            assert (
                len(versions)
                == len(fixture.ledger.publications_for_version(versions[0].key))
                == 1
            )
            data = http.get(PREFIX + "/query?security_type=fund&limit=2").json()
            assert data["total"] == 7 and len(data["rows"]) == 2
            assert data["version"] == terminal["versions"][0]
            assert data["next_offset"] == 2
            assert data["rows"][0]["name"].startswith("样本基金")
            fixture.source.revision = "修订"
            post(http, JOBS, {"request_id": third})
            changed = wait_complete(http, third)
            assert not changed["unchanged"] and changed["new_versions"] == 1
            assert (
                http.get(PREFIX + "/query", params={"version": changed["versions"][0]})
                .json()["rows"][0]["name"]
                .endswith("修订")
            )
            assert (
                http.get(
                    PREFIX + "/query", params={"version": terminal["versions"][0]}
                ).json()["rows"][0]["name"]
                == data["rows"][0]["name"]
            )
    finally:
        fresh.close()
    # Storage and process-side objects can both be reloaded after completion.
    fixture.ledger = InMemoryLedger.from_snapshot(fixture.ledger.snapshot())
    fixture.writer = fixture.rebuild(observe=False)
    with client(fixture.app()) as http:
        assert http.get(JOBS + "/" + first).json() == terminal
        assert post(http, JOBS, request) == terminal
        assert not http.get(JOBS[:-4] + "status").json()["write_eligible"]
    assert fixture.source.scopes == fixture.source.acquisitions == 3


def test_socket_admission_mirrors_isolated_routes(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from mdf_cpi_timeseries_web import TimeSeriesHandler

    fixture = Fixture(tmp_path)
    handler = TimeSeriesHandler.__new__(TimeSeriesHandler)
    handler.origin = ORIGIN
    handler.server = SimpleNamespace(app=fixture.app())

    def request(path, *, method="POST", origin=ORIGIN, host=None):
        return Request(
            dict(
                type="http",
                method=method,
                path=path,
                query_string=b"",
                headers=[
                    (b"host", (host or ORIGIN.removeprefix("http://")).encode()),
                    (b"origin", origin.encode()),
                    (b"content-type", b"application/json"),
                ],
                client=("127.0.0.1", 1234),
                server=("127.0.0.1", 28865),
            )
        )

    assert handler.request_admitted(request(JOBS))
    assert handler.request_admitted(request(STRATEGY_PATH))
    assert not handler.request_admitted(request(JOBS, origin="http://fixture.invalid"))
    assert not handler.request_admitted(request(JOBS, host="fixture.invalid"))
    assert not handler.request_admitted(request(WORKBENCH + "/index-list/jobs"))

    identity = str(uuid4())
    raw = json.dumps({"request_id": identity}).encode()
    handler.path, handler.command = JOBS, "POST"
    handler.client_address = ("127.0.0.1", 1234)
    handler.listener = ("127.0.0.1", 28865)
    handler.headers = Message()
    handler.headers["Host"] = ORIGIN.removeprefix("http://")
    handler.headers["Origin"] = ORIGIN
    handler.headers["Content-Type"] = "application/json"
    handler.headers["Content-Length"] = str(len(raw))
    handler.rfile = BytesIO(raw)
    responses = []
    handler.respond = lambda status, body=b"", *_: responses.append((status, body))
    handler.dispatch()
    assert responses[0][0] == 202
    assert json.loads(responses[0][1])["request_id"] == identity
    assert fixture.writer.run_next()["request_id"] == identity

    handler.server.app = fixture.app(read_only=True)
    assert handler.request_admitted(request(JOBS, method="GET"))
    assert not handler.request_admitted(request(JOBS))
    assert not handler.request_admitted(request(STRATEGY_PATH))
    handler.rfile = BytesIO(raw)
    handler.dispatch()
    assert responses[-1] == (403, b"")


def wait_complete(http, identity):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        job = http.get(JOBS + "/" + identity).json()
        if job["state"] not in {"QUEUED", "RUNNING"}:
            assert job["state"] == "COMPLETE", job
            return job
        sleep(0.02)
    pytest.fail("original ETF list job did not finish")


def test_unknown_commit_recovers_original_stage_without_reacquisition(
    tmp_path, monkeypatch
):
    fixture = Fixture(tmp_path)
    identity = str(uuid4())
    fixture.writer.submit(identity)
    publish = fixture.ledger.publish

    def lost_receipt(*args):
        publish(*args)
        raise RuntimeError("private transport detail")

    with monkeypatch.context() as patch:
        patch.setattr(fixture.ledger, "publish", lost_receipt)
        uncertain = fixture.writer.run_next()
    assert uncertain["state"] == "UNKNOWN"
    assert uncertain["classification"] == "RuntimeError"
    assert "private transport detail" not in json.dumps(uncertain)
    with client(fixture.app()) as http:
        assert http.get(JOBS + "/" + identity).json()["state"] == "UNKNOWN"
        assert not http.get(JOBS[:-4] + "status").json()["write_eligible"]
        post(http, JOBS, {"request_id": str(uuid4())}, 409)
    fixture.ledger = InMemoryLedger.from_snapshot(fixture.ledger.snapshot())
    executor = fixture.rebuild(observe=False)
    assert executor.run_next() is None
    done = executor.run_next(recover_unknown=True)
    assert done["state"] == "COMPLETE" and done["publication_request_id"] == identity
    versions = fixture.ledger.versions_for_definition(DEFINITION.key)
    assert (
        len(versions)
        == len(fixture.ledger.publications_for_version(versions[0].key))
        == 1
    )
    assert fixture.source.acquisitions == 1


def test_strategy_audit_restart_and_same_slot_rule(tmp_path):
    fixture = Fixture(tmp_path)
    fixture.writer = fixture.rebuild(observe=False)
    assert periodic_slot(NOW - timedelta(minutes=1), True) == (None, "BEFORE_SLOT")
    assert periodic_slot(NOW, False) == (None, "CLOSED")
    assert periodic_slot(NOW, None) == (None, "UNKNOWN")
    assert periodic_slot(NOW, True) == ("2026-12-04", "TRADING_DAY")
    periodic_id = str(uuid5(NAMESPACE_URL, f"mdf:{NAMESPACE}:{KIND}:2026-12-04"))
    with client(fixture.app()) as http:
        off = http.get(STRATEGY_PATH).json()
        assert off["id"] == STRATEGY and not off["configured_enabled"]
        assert post(http, STRATEGY_PATH, {"enabled": True}, 200)["enabled"]
        assert http.get(STRATEGY_PATH).json()["configured_enabled"] is True
        executor = fixture.rebuild()
        assert executor.tick() is None  # Unknown day
        fixture.calendar.state = True
        assert executor.tick(NOW - timedelta(minutes=1), clock_controlled=True) is None
        queued = executor.tick()
        assert queued["origin"] == "periodic" and queued["strategy_id"] == STRATEGY
        assert (
            queued["scheduled_for"] == "2026-12-04"
            and queued["request_id"] == periodic_id
        )
        assert executor.tick() == queued
        post(http, JOBS, {"request_id": periodic_id}, 409)
        assert not post(http, STRATEGY_PATH, {"enabled": False}, 200)["enabled"]
        assert fixture.rebuild().tick() is None
        # Pausing preserves an already accepted job.
        assert executor.run_next()["state"] == "COMPLETE"
        assert post(http, STRATEGY_PATH, {"enabled": True}, 200)["enabled"]
        assert executor.tick()["request_id"] == periodic_id
        assert len(http.get(JOBS).json()["jobs"]) == 1
        assert not post(http, STRATEGY_PATH, {"enabled": False}, 200)["enabled"]
    fixture.writer = fixture.rebuild()
    assert fixture.writer.tick() is None
    with client(fixture.app()) as http:
        state = http.get(STRATEGY_PATH).json()
        assert state["configured_enabled"] is False
        assert state["latest_periodic_execution"]["request_id"] == periodic_id
        assert state["latest_data_period"] == "2026-12-04"
    audit = json.loads((fixture.writer.directory / "strategy.json").read_bytes())[
        "audit"
    ]
    assert [(r["action"], r["enabled"]) for r in audit] == [
        ("strategy_intent", x) for x in (True, False, True, False)
    ]
    assert fixture.source.acquisitions == 1


def test_directory_job_resumes_before_stage(tmp_path):
    fixture = Fixture(tmp_path)
    identity = str(uuid4())
    queued = fixture.writer.submit(identity)
    assert queued["adopted_scope"]["scope_mode"] == "directory"
    fixture.writer.path(identity).write_text(json.dumps(dict(queued, state="RUNNING")))

    executor = fixture.rebuild()
    done = executor.run_next()
    assert done["state"] == "COMPLETE"
    assert done["request_id"] == done["publication_request_id"] == identity
    assert executor.submit(identity)["state"] == "COMPLETE"
    assert fixture.source.acquisitions == 1


@pytest.mark.parametrize(
    ("source_loss", "classification"),
    [
        ("exchange", "tdx_fund_source_incomplete"),
        ("tdx", "tdx_fund_native_group_source_lost_requires_review"),
    ],
)
def test_missing_source_evidence_keeps_publication(
    tmp_path, monkeypatch, source_loss, classification
):
    fixture = Fixture(tmp_path)
    original_collect = fixture.source.collect
    lose_evidence = False

    def collect(*args):
        value, provenance, requests = original_collect(*args)
        sources = value["classification_sources"]
        sources["tdx"]["groups"] = {
            "ETF group": {"verification": "VERIFIED_EMPTY", "members": 0}
        }
        if lose_evidence and source_loss == "tdx":
            sources["tdx"]["groups"].clear()
        if lose_evidence and source_loss == "exchange":
            del sources["exchange"]["complete"]
        return value, provenance, requests

    monkeypatch.setattr(fixture.source, "collect", collect)
    fixture.writer.submit(str(uuid4()))
    original = fixture.writer.run_next()
    assert original["state"] == "COMPLETE"

    lose_evidence = True
    fixture.writer.submit(str(uuid4()))
    failed = fixture.writer.run_next()
    assert failed["state"] == "FAILED"
    assert failed["classification"] == classification
    with client(fixture.app()) as http:
        result = http.get(PREFIX + "/query").json()
    assert result["version"] == original["versions"][0]
    assert len(fixture.ledger.versions_for_definition(DEFINITION.key)) == 1


def test_publication_marks_offline_replay_and_does_not_invent_raw_body_hash(
    tmp_path, monkeypatch
):
    fixture = Fixture(tmp_path)
    scope = dict(SCOPE, acquisition_mode="offline_replay")
    monkeypatch.setattr(fixture.source, "scope", lambda kind: scope)
    monkeypatch.setattr(
        fixture.source, "for_scope", lambda kind, adopted: fixture.source
    )
    collect = fixture.source.collect
    receipts = [{"source": "fixture", "body_sha256": "f" * 64}]

    def retained(*args):
        value, provenance, requests = collect(*args)
        return (
            value,
            dict(provenance, raw_responses=receipts, response_manifest_sha256="a" * 64),
            requests,
        )

    monkeypatch.setattr(fixture.source, "collect", retained)
    identity = str(uuid4())
    assert fixture.writer.submit(identity)["acquisition_mode"] == "offline_replay"
    terminal = fixture.writer.run_next()
    assert terminal["state"] == "COMPLETE"
    (version,) = fixture.ledger.versions_for_definition(DEFINITION.key)
    acquisition = fixture.ledger.get(version.acquisitions[0])
    source = fixture.ledger.get(acquisition.source)
    assert source.freshness_contract.startswith("fund-directory")
    assert acquisition.freshness == "retained_original_response"
    assert acquisition.provider_data_attempts == 0
    (publication,) = fixture.ledger.publications_for_version(version.key)
    assert publication.request.reason == "bounded retained replay"
    payload = json.loads(fixture.ledger.get_content(version.key))
    assert payload["raw_sha256"] is None
    assert payload["provenance"]["raw_responses"] == receipts
    assert payload["qualification"]["live"] == "NOT_ATTEMPTED"
