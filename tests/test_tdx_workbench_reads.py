"""Synthetic canonical publications and journal rows; no providers or services."""

import json
import re
import socket
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.kernel import CanonicalKernel
from market_data_foundation.canonical.model import (
    ContractError,
    DataRun,
    DatasetVersion,
    Decision,
    EvidenceMaterial,
    FiniteScope,
    Grade,
    PublicationRequest,
    RunKind,
    Scope,
    Transform,
    digest,
)
from market_data_foundation.canonical.repository import InMemoryLedger
from market_data_foundation.historical.etf_kline_contract import DEFINITION as ETF_DAILY
from market_data_foundation.historical.fund_roster_contract import (
    DEFINITION as ETF_LIST,
)
from market_data_foundation.historical.index_kline_contract import (
    DEFINITION as INDEX_DAILY,
)
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
    RelationalIndexCatalogReader,
)
from market_data_foundation.historical.tdx_execution_read import PublishedExecutions
from market_data_foundation.historical.tdx_workbench_read import (
    ArchivedWorkbench,
    WorkbenchReadBinding,
)
from market_data_foundation.web.ashare_calendar_read import CalendarReadHost
from market_data_foundation.web.tdx_workbench_reads import (
    HISTORY_PATHS,
    PREFIX,
    execution_read_session,
    register_workbench_reads,
    runtime_read_connector,
    workbench_read_session,
)

BASE = datetime(2042, 6, 9, 8, tzinfo=UTC)
TICK = timedelta(microseconds=1)
SCHEMA = "mdf_p3_canonical_kernel_r1_workbench_fixture"
IDENTITY = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
SECRET_ERROR = "synthetic_sensitive_driver_detail"
ASSETS = {"etf-list": ETF_LIST, "etf-daily": ETF_DAILY, "index-daily": INDEX_DAILY}


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("workbench read attempted external IO")

    for name in ("connect", "connect_ex", "bind", "listen"):
        monkeypatch.setattr(socket.socket, name, forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def publish(ledger, asset, name="first", *, mode=None, at=BASE, definition=None):
    """Use the real kernel's persistence and publication admission."""
    definition = definition or ASSETS[asset]
    data = dict(
        rows=[
            dict(market=1, instrument="009999", trading_day="2042-06-08"),
            dict(market=1, instrument="009999", trading_day="2042-06-09"),
        ],
        sdk="synthetic-sdk",
        raw_sha256="a" * 64,
        provenance={"mode": mode} if mode else {"coverage": "synthetic-bounded"},
    )
    content = json.dumps(data).encode()
    transform = Transform("synthetic-replay", "r1", ())
    kernel = CanonicalKernel(ledger, lambda: at)
    run = DataRun(
        name + "-run",
        RunKind.REPROCESS,
        Scope(),
        at - timedelta(seconds=2),
        at - timedelta(seconds=1),
        "success",
        transform=transform,
    )
    material = EvidenceMaterial(
        name + "-material",
        Grade.NORMALIZED,
        digest(content),
        Scope(),
        produced_by=run.key,
        named_class="synthetic-retained-replay",
    )
    version = DatasetVersion(
        name,
        definition.key,
        FiniteScope(("synthetic-member",)),
        Scope(),
        at,
        run.key,
        digest(content),
        materials=(material.key,),
        transform=transform,
    )
    for record in (definition, run, material):
        kernel.add(record)
    kernel.persist_version(version, content)
    publication = kernel.publish(
        PublicationRequest(
            name + "-publication",
            name + "-occurrence",
            version.key,
            "synthetic-r1",
            Decision.PUBLISH,
            Scope(),
            (material.key,),
            frozenset({Grade.NORMALIZED}),
            "synthetic-offline-replay",
        )
    )
    return version, publication, data


def transition(ledger, publication, decision, at, *, usable=None, effective=None):
    return CanonicalKernel(ledger, lambda: at).publish(
        replace(
            publication.request,
            identity=publication.request.identity + "-" + decision,
            occurrence=publication.request.occurrence + "-" + decision,
            decision=decision,
            predecessor=publication.key,
            usable_at=usable,
            effective_at=effective,
        )
    )


def http(*, executions=None, roster=None, workbench=None):
    app = FastAPI()
    register_workbench_reads(
        app,
        execution_session=partial(nullcontext, executions) if executions else None,
        index_roster_read_session=partial(nullcontext, roster) if roster else None,
        workbench_session=partial(nullcontext, workbench) if workbench else None,
    )
    return TestClient(app)


@pytest.mark.parametrize("asset", ASSETS)
def test_real_publication_segments_exact_asset_and_live_exclusion(asset):
    ledger = InMemoryLedger()
    version, _, data = publish(ledger, asset)
    publish(ledger, asset, "later", at=BASE + timedelta(seconds=1))
    publish(ledger, asset, "live", mode="live")
    publish(
        ledger,
        asset,
        "wrong-revision",
        definition=replace(ASSETS[asset], revision="r9"),
    )
    other = "index-daily" if asset != "index-daily" else "etf-daily"
    publish(ledger, other, "other-asset")
    service = PublishedExecutions(ledger, clock=lambda: BASE)
    before = ledger.snapshot()
    with http(executions=service) as client:
        response = client.get(HISTORY_PATHS[asset] + "/executions")
        assert response.status_code == 200
        assert response.json()["provider_requests"] == 0
        rows = response.json()["executions"]
        assert len(rows) == 1
        expected = dict(
            request_id=version.run.identity,
            version=version.identity,
            created_at=BASE.isoformat(),
            rows=2,
            sdk="synthetic-sdk",
            state="COMPLETE",
            origin="offline_retained_replay",
            provider_requests=0,
        )
        if asset == "index-daily":
            expected.update(
                market=1,
                instrument="009999",
                first="2042-06-08",
                last="2042-06-09",
                raw_sha256="a" * 64,
            )
        else:
            expected.update(
                available_at=BASE.isoformat(),
                market=1 if asset == "etf-daily" else None,
                instrument="009999" if asset == "etf-daily" else None,
                provenance=data["provenance"],
            )
        assert rows == [expected]
        assert (
            client.get(HISTORY_PATHS[asset] + "/executions/first-run").json()
            == expected
        )
        absent = client.get(HISTORY_PATHS[asset] + "/executions/live-run")
        assert absent.status_code == 404
        assert absent.json() == {
            "classification": "tdx_index_execution_not_found"
            if asset == "index-daily"
            else "tdx_etf_execution_not_found"
        }
        newer = client.get(
            HISTORY_PATHS[asset] + "/executions",
            params={"as_of": (BASE + timedelta(seconds=1)).isoformat()},
        ).json()["executions"]
        assert [r["version"] for r in newer] == ["first", "later"]
    assert ledger.snapshot() == before


@pytest.mark.parametrize("asset", ASSETS)
def test_pit_withdraw_restore_and_independent_decision_usable_effective_clocks(asset):
    ledger = InMemoryLedger()
    _, publication, _ = publish(ledger, asset)
    withdrawal = transition(
        ledger,
        publication,
        Decision.WITHDRAW,
        BASE + timedelta(seconds=1),
        usable=BASE + timedelta(seconds=2),
        effective=BASE + timedelta(seconds=3),
    )
    transition(ledger, withdrawal, Decision.RESTORE, BASE + timedelta(seconds=4))
    reader = PublishedExecutions(ledger, clock=lambda: BASE)
    for cutoff, count in (
        (BASE - TICK, 0),
        (BASE, 1),
        (BASE + timedelta(seconds=1), 1),
        (BASE + timedelta(seconds=2), 1),
        (BASE + timedelta(seconds=3) - TICK, 1),
        (BASE + timedelta(seconds=3), 0),
        (BASE + timedelta(seconds=4), 1),
    ):
        records = reader.executions(asset, as_of=cutoff)
        assert len(records) == count
        if records and asset.startswith("etf-"):
            assert records[0]["available_at"] == BASE


@pytest.mark.parametrize("asset", ASSETS)
def test_missing_corrupt_content_and_driver_error_never_echo_details(asset):
    ledger = InMemoryLedger()
    version, _, _ = publish(ledger, asset)
    ledger._contents.clear()
    with http(executions=PublishedExecutions(ledger, clock=lambda: BASE)) as client:
        response = client.get(HISTORY_PATHS[asset] + "/executions")
        assert response.status_code == 400
        assert response.json()["classification"].endswith("_content_missing")
    ledger._contents[version.identity] = (version.content_digest, b"corrupt-synthetic")
    with http(executions=PublishedExecutions(ledger, clock=lambda: BASE)) as client:
        response = client.get(HISTORY_PATHS[asset] + "/executions")
        assert response.status_code == 400
        assert response.json()["classification"] == "stored_content_mismatch"
    ledger.get_content = lambda key: (_ for _ in ()).throw(RuntimeError(SECRET_ERROR))
    with http(executions=PublishedExecutions(ledger, clock=lambda: BASE)) as client:
        response = client.get(HISTORY_PATHS[asset] + "/executions")
        assert response.status_code == 503 and SECRET_ERROR not in response.text


@pytest.mark.parametrize("asset", HISTORY_PATHS)
def test_missing_binding_is_not_empty_history_or_not_found(asset):
    with http() as client:
        response = client.get(HISTORY_PATHS[asset] + "/executions")
        assert response.status_code == (200 if asset.startswith("etf-") else 503)
        if response.status_code == 200:
            assert response.json()["assembled"] is False
        assert (
            client.get(HISTORY_PATHS[asset] + "/executions/absent").status_code == 503
        )


@pytest.mark.parametrize(
    "query", ["as_of=2042-06-09", "as_of=bad", "x=1", "as_of=x&as_of=y"]
)
def test_history_rejects_invalid_cutoff_before_opening_storage(query):
    class Never:
        def __bool__(self):
            return True

        def executions(self, *args, **kwargs):
            pytest.fail("invalid request reached history")

    with http(executions=Never()) as client:
        response = client.get(HISTORY_PATHS["etf-list"] + "/executions?" + query)
        assert response.status_code == 400
        if query == "as_of=2042-06-09":
            assert response.json()["classification"] == "naive_time"


class JournalConnection:
    def __init__(self):
        self.calls = []
        self.rows = [
            dict(
                request_id=IDENTITY,
                kind="etf-daily",
                state="COMPLETE",
                origin="periodic",
                strategy_id="tdx-live-etf-daily",
                created_at=BASE.isoformat(),
                finished_at=(BASE + timedelta(seconds=1)).isoformat(),
                provider_requests=7,
                versions=["stored-version"],
            ),
            dict(
                request_id=OTHER,
                kind="index-list",
                state="UNKNOWN",
                origin="manual",
                created_at=BASE.isoformat(),
            ),
        ]

    def execute(self, statement, params):
        text = statement if isinstance(statement, str) else statement.as_string()
        self.calls.append((text, params))
        assert text.startswith("SELECT ")
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|CREATE)\b", text.upper())
        if "live_jobs" in text:
            rows = [row for row in self.rows if row["kind"] == params[0]]
            if "request_id=%s" in text:
                rows = [row for row in rows if row["request_id"] == str(params[1])]
                return SimpleNamespace(fetchone=lambda: (rows[0],) if rows else None)
            return SimpleNamespace(
                fetchall=lambda: [(UUID(row["request_id"]), row) for row in rows]
            )
        if "live_strategies" in text:
            return SimpleNamespace(
                fetchone=lambda: (
                    ({"enabled": True},) if params[0] == "etf-daily" else None
                )
            )
        if "live_heads" in text:
            return SimpleNamespace(fetchone=lambda: ({"end": "2042-06-08"},))
        pytest.fail("unexpected journal query")


def test_live_jobs_use_only_archived_identity_kind_and_state():
    connection = JournalConnection()
    archive = ArchivedWorkbench(connection, SCHEMA)
    with http(workbench=archive) as client:
        row = client.get(PREFIX + "/etf-daily/jobs/" + IDENTITY)
        assert row.status_code == 200 and row.json() == connection.rows[0]
        assert row.json()["provider_requests"] == 7
        assert client.get(PREFIX + "/etf-daily/jobs").json() == {"jobs": [row.json()]}
        wrong_asset = client.get(PREFIX + "/index-list/jobs/" + IDENTITY)
        assert wrong_asset.status_code == 404
        assert wrong_asset.json() == {
            "status": "NOT_AVAILABLE",
            "classification": "job_not_found",
        }
        assert client.get(PREFIX + "/etf-daily/jobs/not-uuid").status_code == 400
        unknown = client.get(PREFIX + "/index-list/jobs/" + OTHER).json()
        assert unknown["state"] == "UNKNOWN" and unknown["request_id"] == OTHER
        assert unknown["asset_title"] == "指数列表"
        assert client.get(PREFIX + "/sector-list/jobs").json() == {"jobs": []}
    assert all("publications" not in query for query, _ in connection.calls)


def test_status_and_strategy_do_not_infer_liveness_or_binding_from_archive():
    archive = ArchivedWorkbench(JournalConnection(), SCHEMA)
    with http(workbench=archive) as client:
        status = client.get(PREFIX + "/etf-daily/status").json()
        assert status["worker_online"] is status["capability_enabled"] is None
        assert status["write_eligible"] is False and status["calendar"] is None
        strategy = client.get(PREFIX + "/etf-daily/strategy").json()
        assert strategy["exists"] is True and strategy["configured_enabled"] is True
        assert strategy["enabled"] is strategy["worker_online"] is None
        assert strategy["latest_execution"]["request_id"] == IDENTITY
        assert strategy["latest_periodic_execution"]["request_id"] == IDENTITY
        assert strategy["last_successful_execution"]["state"] == "COMPLETE"
        assert strategy["latest_data_period"] == "2042-06-08"
        assert strategy["next_scheduled_at"] is None
        assert client.get(PREFIX + "/index-list/strategy").status_code == 404
        assert (
            client.get(PREFIX + "/etf-weekly/strategy").json()["classification"]
            == "tdx_weekly_no_natural_strategy"
        )
        response = client.get(
            PREFIX + "/etf-daily/plan?start=2042-06-01&end=2042-06-09"
        )
        assert response.status_code == 503
        assert response.json()["classification"] == "tdx_live_plan_not_assembled"


def test_unknown_workbench_kind_preserves_read_status_without_opening_archive():
    def open_archive():
        pytest.fail("unknown family reached archive")

    app = FastAPI()
    register_workbench_reads(app, workbench_session=open_archive)
    with TestClient(app) as client:
        prefix = PREFIX + "/unknown-kind"
        status = client.get(prefix + "/status")
        assert status.status_code == 200
        assert status.json() == dict(
            acquisition_mode="live",
            adopted_scope=None,
            calendar=None,
            capability_enabled=False,
            coverage="bounded explicit identities/pages; "
            "completed sessions only; native units; no full-market claim",
            history_limits=None,
            write_eligible=False,
        )
        jobs = client.get(prefix + "/jobs")
        assert jobs.status_code == 200 and jobs.json() == {"jobs": []}
        detail = client.get(prefix + "/jobs/" + IDENTITY)
        assert detail.status_code == 404
        assert detail.json() == {
            "status": "NOT_AVAILABLE",
            "classification": "job_not_found",
        }
        for endpoint in ("strategy", "plan?start=2042-06-01&end=2042-06-09"):
            response = client.get(prefix + "/" + endpoint)
            assert response.status_code == 400
            assert response.json() == {
                "status": "NOT_AVAILABLE",
                "classification": "tdx_live_kind",
            }


def test_live_status_uses_independent_official_calendar_facts():
    dates = []

    class LocalCalendar:
        def published_calendar_years(self, *, as_of):
            assert as_of == BASE
            return (2042, 2043)

        def trading_calendar_publication(self, year, *, as_of):
            dates.append((year, as_of))
            if year == 2042:
                return dict(
                    year=year,
                    available_at=BASE - TICK,
                    holidays=[],
                    evidence={"source": "sse_annual_notice", "private_field": "hidden"},
                )
            return None

    def unrelated():
        pytest.fail("status read called calendar history or strategy")

    calendar = CalendarReadHost(
        calendar_scope=lambda: nullcontext(LocalCalendar()),
        history_scope=unrelated,
        strategy_reader=unrelated,
        clock=lambda: BASE,
    )
    connection = JournalConnection()
    app = FastAPI()
    register_workbench_reads(
        app,
        calendar_host=calendar,
        workbench_session=lambda: nullcontext(ArchivedWorkbench(connection, SCHEMA)),
    )
    assert dates == []
    expected = [
        dict(
            year=2042,
            available_at=(BASE - TICK).isoformat(),
            source="sse_annual_notice",
            schedulable=True,
            exchange_confirmed=True,
            trading_days=261,
        )
    ]
    with TestClient(app) as client:
        for kind in ("etf-list", "unknown-kind"):
            result = client.get(PREFIX + "/" + kind + "/status")
            assert result.status_code == 200
            assert result.json()["calendar"] == expected
            assert result.json()["write_eligible"] is False
            assert result.json()["adopted_scope"] is None
    assert dates == [(2042, BASE), (2043, BASE)] * 2
    assert connection.calls == []


def test_explicit_local_plan_and_current_binding_are_read_only():
    calls = []

    def plan(start, end):
        calls.append((start, end))
        return {"start": start, "end": end, "plan_id": "synthetic-retained-plan"}

    binding = WorkbenchReadBinding(
        True,
        plan=plan,
        worker_online=True,
        calendar={"status": "synthetic-verified"},
        adopted_scope={"codes": ["synthetic-code"]},
        history_limits={"pages": 2},
    )
    archive = ArchivedWorkbench(
        JournalConnection(), SCHEMA, bindings={"etf-daily": binding}
    )
    with http(workbench=archive) as client:
        status = client.get(PREFIX + "/etf-daily/status").json()
        assert status["capability_enabled"] is status["worker_online"] is True
        assert status["write_eligible"] is False
        assert status["adopted_scope"] == {"codes": ["synthetic-code"]}
        response = client.get(
            PREFIX + "/etf-daily/plan?start=2042-06-01&end=2042-06-09"
        )
        assert response.status_code == 200
        assert response.json()["plan_id"] == "synthetic-retained-plan"
        assert calls == [("2042-06-01", "2042-06-09")]
        assert (
            client.get(PREFIX + "/etf-daily/plan?start=bad&end=bad").status_code == 400
        )
        assert client.get(PREFIX + "/etf-daily/strategy").json()["enabled"] is True
        for endpoint in ("jobs", "strategy"):
            assert (
                client.post(PREFIX + "/etf-daily/" + endpoint, json={}).status_code
                == 405
            )


@pytest.mark.parametrize(
    "endpoint",
    [
        "jobs",
        "jobs/" + IDENTITY,
        "status",
        "strategy",
        "plan?start=2042-06-01&end=2042-06-09",
    ],
)
def test_live_missing_binding_and_storage_errors_are_classified(endpoint):
    with http() as client:
        response = client.get(PREFIX + "/etf-daily/" + endpoint)
        assert response.status_code == 503
        assert response.json()["classification"] == "tdx_live_read_not_assembled"

    class Broken:
        def __getattr__(self, name):
            raise RuntimeError(SECRET_ERROR)

    with http(workbench=Broken()) as client:
        response = client.get(PREFIX + "/etf-daily/" + endpoint)
        assert response.status_code == 503 and SECRET_ERROR not in response.text


def test_relational_roster_uses_eligible_snapshots_and_segment_summaries():
    reader = RelationalIndexCatalogReader.__new__(RelationalIndexCatalogReader)
    reader.clock = lambda: BASE
    calls = []
    expected = dict(
        request_id="stored-roster-run",
        version="stored-roster",
        created_at=BASE.isoformat(),
        rows=3,
        sdks=["synthetic-a", "synthetic-b"],
        state="COMPLETE",
        origin="offline_retained_replay",
        provider_requests=0,
    )

    def fetch(query, params=None):
        calls.append((query, params))
        if "index_relational_state" in query:
            return [{"revision": 1}]
        assert "index_eligible_snapshots(%s)" in query
        assert "s.definition_identity='mdf.market.tdx.index.roster'" in query
        assert "IS DISTINCT FROM 'live'" in query
        assert "array_agg(DISTINCT d.sdk ORDER BY d.sdk)" in query
        assert "ORDER BY s.definition_revision, s.version_identity" in query
        assert "contents" not in query and "record_lineage" not in query
        return [expected] if params[0] >= BASE else []

    reader.fetch = fetch
    with http(roster=reader) as client:
        path = HISTORY_PATHS["index-list"] + "/executions"
        assert client.get(path).json() == {
            "executions": [expected],
            "provider_requests": 0,
        }
        assert client.get(path + "/stored-roster-run").json() == expected
        assert client.get(path + "/absent").json() == {
            "classification": "tdx_index_directory_execution_not_found"
        }
        assert (
            client.get(path, params={"as_of": (BASE - TICK).isoformat()}).json()[
                "executions"
            ]
            == []
        )
    assert calls[-1][1] == (BASE - TICK,)
    reader.fetch = lambda *a: (_ for _ in ()).throw(
        IndexRelationalUnavailable("index_relational_not_ready")
    )
    with http(roster=reader) as client:
        response = client.get(path)
        assert response.status_code == 503
        assert response.json()["classification"] == "index_relational_not_ready"


def test_session_factories_are_lazy_read_only_and_never_initialize(monkeypatch):
    from threading import Thread

    calls = []

    class Connection:
        def __enter__(self):
            calls.append("open")
            return self

        def __exit__(self, *args):
            calls.append("close")

        def transaction(self):
            return nullcontext()

        def execute(self, statement):
            calls.append(statement)

    def connect():
        calls.append("connect")
        return Connection()

    def forbidden(*args, **kwargs):
        pytest.fail("read assembly started a worker or created a directory")

    monkeypatch.setattr(Thread, "start", forbidden)
    monkeypatch.setattr(Path, "mkdir", forbidden)
    history = execution_read_session(SCHEMA, connector=connect)
    workbench = workbench_read_session(SCHEMA, connector=connect)
    assert calls == []
    for session, expected in (
        (history, PublishedExecutions),
        (workbench, ArchivedWorkbench),
    ):
        with session() as reader:
            assert isinstance(reader, expected)
    assert calls == [
        "connect",
        "open",
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "close",
        "connect",
        "open",
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "close",
    ]
    with pytest.raises(ContractError, match="unsafe_postgres_namespace"):
        workbench_read_session("invalid;namespace", connector=connect)


def test_connector_reuses_host_profile_and_credential_admission():
    calls = []
    options = {"host": "postgres.example.invalid", "sslmode": "verify-full"}
    runtime = SimpleNamespace(
        profile=SimpleNamespace(connection_kwargs=lambda: dict(options)),
        connect=lambda **kwargs: calls.append(kwargs),
    )
    connector = runtime_read_connector(runtime)
    assert calls == []
    connector()
    assert calls == [
        dict(
            options,
            autocommit=True,
            connect_timeout=5,
            options="-c statement_timeout=3000",
        )
    ]


def test_actual_fastapi_host_admission_precedes_every_new_read(tmp_path, monkeypatch):
    # Reuse the repository's existing offline host wiring and its real gate.
    # This fixture's old configuration values are never copied into this lane.
    from market_data_foundation.web.pce_dev_host import CANDIDATE_ORIGIN
    from tests.test_cpi_timeseries_web_host import setup

    ledger = InMemoryLedger()
    publish(ledger, "etf-list")
    archive = ArchivedWorkbench(JournalConnection(), SCHEMA)
    opened = []

    def history():
        opened.append("history")
        return nullcontext(PublishedExecutions(ledger, clock=lambda: BASE))

    def workbench():
        opened.append("workbench")
        return nullcontext(archive)

    app, *_ = setup(
        tmp_path,
        monkeypatch,
        tdx_execution_read_session=history,
        tdx_workbench_read_session=workbench,
    )
    assert opened == []
    paths = [path + "/executions" for path in HISTORY_PATHS.values()] + [
        PREFIX + "/etf-daily/" + endpoint
        for endpoint in (
            "jobs",
            "jobs/" + IDENTITY,
            "status",
            "strategy",
            "plan?start=2042-06-01&end=2042-06-09",
        )
    ]
    with TestClient(
        app, base_url=CANDIDATE_ORIGIN, client=("127.0.0.1", 1234)
    ) as client:
        for path in paths:
            for headers in (
                {"host": "untrusted.example.invalid"},
                {"origin": "https://untrusted.example.invalid"},
                {"x-forwarded-for": "127.0.0.1"},
                {"authorization": "synthetic-untrusted"},
            ):
                response = client.get(path, headers=headers)
                assert response.status_code == 403
            response = client.request("GET", path, content=b"x")
            assert response.status_code == 400
        assert opened == []
        accepted = client.get(HISTORY_PATHS["etf-list"] + "/executions")
        assert accepted.status_code == 200
        assert accepted.headers["cache-control"] == "no-store"
        assert (
            client.get(PREFIX + "/etf-daily/jobs/" + IDENTITY).json()["request_id"]
            == IDENTITY
        )
        for endpoint in ("jobs", "strategy"):
            assert (
                client.post(PREFIX + "/etf-daily/" + endpoint, json={}).status_code
                == 405
            )
        paths = app.openapi()["paths"]
        for path in HISTORY_PATHS.values():
            assert set(paths[path + "/executions"]) == {"get"}
            assert set(paths[path + "/executions/{identity}"]) == {"get"}
        for endpoint in ("jobs", "jobs/{identity}", "status", "strategy", "plan"):
            assert set(paths[PREFIX + "/{kind}/" + endpoint]) == {"get"}
    assert opened == ["history", "workbench"]
