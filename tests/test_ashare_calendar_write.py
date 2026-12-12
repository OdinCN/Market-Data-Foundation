"""Test the actual ASGI composition with disposable calendar bindings."""

import json
import shlex
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.ashare_calendar import ASSET, PREFIX, STRATEGY
from market_data_foundation.historical.tdx_trading_calendar import (
    EXCHANGE_INDEX,
    GOVERNMENT_TITLE,
    government_search_url,
)
from market_data_foundation.web.ashare_calendar_read import (
    CalendarReadHost,
    CalendarReadUnavailable,
)
from market_data_foundation.web.ashare_calendar_write import (
    CalendarJobs,
    CalendarTimerObservation,
    CalendarWriteBinding,
    SystemdCalendarTimerObserver,
    bind_adopted_calendar_writer,
)
from market_data_foundation.web.pce_dev_host import (
    CANDIDATE_ORIGIN,
    FULL_WORKBENCH_READ_ORIGIN,
)
from tests.test_cpi_timeseries_web_host import setup
from tests.test_tdx_calendar_publication import CalendarSQL, CalendarStore
from tests.test_tdx_trading_calendar import GOV_URL, SSE_URL, YEAR, index, notice

ORIGIN = "http://127.0.0.1:18840"
HEADERS = {"Origin": ORIGIN}
JOB_ID = "a1111111-1111-4111-8111-111111111111"
COMMAND = dict(request_id=JOB_ID, start=f"{YEAR}-01-01", end=f"{YEAR}-01-04")


@pytest.fixture(autouse=True)
def forbid_external_io(monkeypatch):
    def forbidden(*_, **__):
        pytest.fail("calendar test attempted external IO")

    for name in ("connect", "connect_ex", "bind", "listen"):
        monkeypatch.setattr(socket.socket, name, forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)


def official_bytes(url):
    responses = {
        government_search_url(YEAR): json.dumps(
            dict(
                code=200,
                searchVO=dict(
                    listVO=[
                        dict(
                            title=GOVERNMENT_TITLE.format(year=YEAR),
                            puborg="国务院办公厅",
                            url=GOV_URL,
                        )
                    ]
                ),
            )
        ).encode(),
        GOV_URL: notice(exchange=False),
        EXCHANGE_INDEX: index(),
        SSE_URL: notice(exchange=True),
    }
    return responses[url]


class FixtureCalendarStore(CalendarStore):
    def published_calendar_years(self, *, as_of):
        return sorted({row[0] for row in self.sql.rows if row[2] <= as_of})


def test_adopted_writer_reuses_calendar_namespace_lock_and_capability(tmp_path):
    state = tmp_path / "state.json"
    schema = "mdf_tdx_p0_test_a123bc456def"
    state.write_text(json.dumps({"calendar_schema": schema}))
    journal = tmp_path / "calendar-jobs"
    journal.mkdir()
    lock = journal / "refresh.lock"
    lock.touch()
    original_inode = lock.stat().st_ino
    config = tmp_path / "tdx-workbench-capabilities-v2.json"
    (journal / "configuration.json").write_text(
        json.dumps(
            {"package_store_directory": str(tmp_path), "environment_id": "mdf-dev"}
        )
    )
    executed = []

    class ScopedSQL(CalendarSQL):
        def execute(self, sql, params=()):
            executed.append(sql)
            if "p0_trading_calendar" in sql:
                assert f"{schema}.p0_trading_calendar" in sql
            return super().execute(sql.replace(schema, "mdf_tdx_daily"), params)

    connection = ScopedSQL()

    def bind():
        return bind_adopted_calendar_writer(
            state,
            connector=lambda: connection,
            get=official_bytes,
            worker_online=lambda: True,
            timer_unit="mdf-tdx-live-calendar-isolated.timer",
            service_unit="mdf-tdx-live-calendar-isolated.service",
        )

    writer = bind()
    assert writer.origin == ORIGIN
    assert writer.jobs.directory == writer.observe_timer.journal == journal
    assert not executed
    assert writer.jobs.capability_enabled() is False
    config.write_text(
        json.dumps(
            {
                "schema_revision": "d01-local-v1",
                "records": [
                    {
                        "environment_id": "mdf-dev",
                        "package_id": "tdx",
                        "revision": "r1",
                        "enabled_capability_ids": ["trading_calendar"],
                    }
                ],
            }
        )
    )
    assert writer.jobs.capability_enabled() is True
    assert writer.jobs.submit(COMMAND)["state"] == "QUEUED"
    job = writer.jobs.run_next()
    assert job["state"] == "COMPLETE"
    assert job["request_id"] == JOB_ID
    assert lock.stat().st_ino == original_inode
    assert executed[0] == "SELECT pg_advisory_xact_lock(41681332,%s)"
    (published,) = connection.rows
    assert published[0] == YEAR and published[1][0] == date(YEAR, 1, 1)
    store = writer.jobs.store
    assert (
        store.trading_calendar_publication(
            YEAR, as_of=published[2] - timedelta(microseconds=1)
        )
        is None
    )
    assert (
        store.trading_calendar_publication(YEAR, as_of=published[2])["available_at"]
        == published[2]
    )
    assert writer.jobs.run(JOB_ID) == job and connection.rows == [published]
    config.unlink()
    assert writer.jobs.capability_enabled() is False
    state.write_text(json.dumps({"calendar_schema": "mdf_tdx_daily"}))
    with pytest.raises(ContractError, match="tdx_live_calendar_namespace"):
        bind()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    directory = tmp_path / "artifacts" / "calendar-jobs"
    store = FixtureCalendarStore()
    controls = SimpleNamespace(online=True, enabled=True, timer=None)
    calls, timer_checks = [], []
    app_count = 0

    def get(url):
        calls.append(url)
        return official_bytes(url)

    def observe(journal):
        timer_checks.append(journal)
        return controls.timer

    def binding(getter=get, *, clock=None):
        jobs = CalendarJobs(
            directory,
            store,
            get=getter,
            capability_enabled=lambda: controls.enabled,
            clock=clock,
        )
        return CalendarWriteBinding(ORIGIN, jobs, lambda: controls.online, observe)

    def app(**options):
        nonlocal app_count
        app_count += 1
        folder = tmp_path / f"app-{app_count}"
        folder.mkdir()
        result, _, connections, _, _, _, _ = setup(folder, monkeypatch, **options)
        assert connections == []
        return result

    return SimpleNamespace(
        directory=directory,
        store=store,
        controls=controls,
        calls=calls,
        timer_checks=timer_checks,
        binding=binding,
        app=app,
    )


def client(app, *, origin=ORIGIN, peer="127.0.0.1"):
    return TestClient(app, base_url=origin, client=(peer, 1234))


def checked(response, status=200, classification=None):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    result = response.json()
    if classification is not None:
        assert result == dict(status="NOT_AVAILABLE", classification=classification)
    return result


def post_paths(app):
    return {
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith(PREFIX) and "POST" in route.methods
    }


def test_default_and_18768_never_register_calendar_posts(isolated):
    for origin, options in (
        (CANDIDATE_ORIGIN, {}),
        (
            FULL_WORKBENCH_READ_ORIGIN,
            {"calendar_read_host": CalendarReadHost(jobs=object())},
        ),
    ):
        app = isolated.app(dev_origin=origin, **options)
        assert post_paths(app) == set()
        with client(app, origin=origin) as http:
            assert checked(http.get(PREFIX + "/help"))["write_eligible"] is False
            for path in ("/jobs", "/strategy"):
                checked(
                    http.post(PREFIX + path, json={}, headers={"Origin": origin}),
                    405,
                    "method_not_allowed",
                )
    assert not isolated.directory.exists()
    binding = isolated.binding()
    with pytest.raises(ValueError, match="full_workbench_read_only_options"):
        isolated.app(
            dev_origin=FULL_WORKBENCH_READ_ORIGIN, calendar_write_binding=binding
        )
    with pytest.raises(ValueError, match="calendar_write_origin_invalid"):
        replace(binding, origin=FULL_WORKBENCH_READ_ORIGIN)
    with pytest.raises(ValueError, match="calendar_write_binding_required"):
        isolated.app(calendar_write_binding=CalendarReadHost(jobs=binding.jobs))


def test_bound_calendar_is_visible_in_the_product_catalog_without_enabling_writes(
    isolated,
):
    binding = isolated.binding()
    read_host = CalendarReadHost(
        calendar_scope=binding.calendar_scope,
        jobs=binding.jobs,
        strategy_reader=binding.strategy,
    )
    for origin, options, collect in (
        (FULL_WORKBENCH_READ_ORIGIN, {"calendar_read_host": read_host}, False),
        (
            CANDIDATE_ORIGIN,
            {"calendar_write_binding": replace(binding, origin=CANDIDATE_ORIGIN)},
            None,
        ),
    ):
        with client(isolated.app(dev_origin=origin, **options), origin=origin) as http:
            packages = checked(http.get("/api/r5/packages"))["packages"]
            tdx = next(p for p in packages if p["package_id"] == "tdx")
            item = next(a for a in tdx["assets"] if a["identity"] == ASSET)
            revision = item["revisions"][0]
            assert revision["definition_ref"] == {"identity": ASSET, "revision": "r1"}
            assert revision["visibility_basis"] == ["REGISTERED_MANUAL"]
            assert revision["collect"]["allowed"] is collect
            assert revision["upstream_read"]["allowed"] is False
            assert revision["source_entries"][0]["binding_contract"]["identity"] == (
                "mdf.binding.ashare.official-calendar"
            )
            assert checked(http.get(PREFIX + "/status"))["write_eligible"] is (
                collect is None
            )
            assert checked(http.get(PREFIX + "/strategy"))["write_eligible"] is False


def test_binding_admits_only_exact_same_origin_posts_and_bound_reads(isolated):
    binding = isolated.binding()
    app = isolated.app(calendar_write_binding=binding)
    assert post_paths(app) == {PREFIX + "/jobs", PREFIX + "/strategy"}
    valid = [("Origin", ORIGIN), ("Content-Type", "application/json")]
    with client(app) as http:
        checked(
            http.get(PREFIX + "/jobs", headers={"Origin": CANDIDATE_ORIGIN}),
            403,
            "operator_not_authorized",
        )
        assert checked(http.get(PREFIX + "/jobs")) == {"jobs": []}
        for suffix in (
            "/jobs/",
            "/%6aobs",
            "/jobs/resume",
            "/jobs/" + JOB_ID,
            "/jobs?dry_run=1",
            "/strategy?enabled=false",
        ):
            checked(
                http.post(PREFIX + suffix, json=COMMAND, headers=HEADERS),
                405,
                "method_not_allowed",
            )
        for suffix in ("/jobs", "/strategy"):
            for headers in (
                [],
                {"Origin": CANDIDATE_ORIGIN},
                {"Origin": "null"},
                valid + [("Host", "foreign.test")],
                valid + [("Host", "127.0.0.1:18840")] * 2,
                valid + [("Origin", ORIGIN)],
                valid + [("Content-Type", "application/json")],
                valid + [("Content-Length", "2")] * 2,
                valid + [("Content-Length", "2,2")],
                valid + [("Transfer-Encoding", "chunked")],
                valid + [("Sec-Fetch-Site", "same-origin")] * 2,
                valid + [("Sec-Fetch-Site", "cross-site")],
                valid + [("Forwarded", "for=127.0.0.1")],
                valid + [("X-Forwarded-Port", "18840")],
                valid + [("Authorization", "synthetic")],
            ):
                checked(
                    http.post(PREFIX + suffix, json={}, headers=headers),
                    405,
                    "method_not_allowed",
                )
    with client(app, origin=CANDIDATE_ORIGIN) as http:
        checked(http.get(PREFIX + "/strategy"), 403, "operator_not_authorized")
    with client(app, peer="198.51.100.1") as http:
        checked(
            http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS),
            405,
            "method_not_allowed",
        )
        checked(http.get(PREFIX + "/jobs"), 403, "operator_not_authorized")
    assert binding.jobs.list() == isolated.calls == isolated.timer_checks == []
    assert list(isolated.directory.iterdir()) == []


def test_jobs_validate_contract_and_gate_only_first_acceptance_on_capability(isolated):
    binding = isolated.binding()
    app = isolated.app(calendar_write_binding=binding)
    with client(app) as http:
        for value, error in (
            ({}, "calendar_request_fields"),
            ([], "calendar_request_fields"),
            (dict(COMMAND, market="sh"), "calendar_request_fields"),
            (dict(COMMAND, origin="periodic"), "calendar_request_fields"),
            (dict(COMMAND, strategy_id=STRATEGY), "calendar_request_fields"),
            (dict(COMMAND, slot="2027-01-04"), "calendar_request_fields"),
            (dict(COMMAND, scheduled_for="2027-01-04"), "calendar_request_fields"),
            (dict(COMMAND, request_id=JOB_ID.upper()), "calendar_request_identity"),
            (dict(COMMAND, request_id="../receipt"), "calendar_request_identity"),
            (dict(COMMAND, start=None), "tdx_invalid_parameter"),
            (dict(COMMAND, end=f"{YEAR}-02-30"), "tdx_invalid_parameter"),
            (dict(COMMAND, start="1989-12-31"), "calendar_refresh_range"),
            (dict(COMMAND, end="2101-01-01"), "calendar_refresh_range"),
            (dict(COMMAND, end=f"{YEAR - 1}-12-31"), "calendar_refresh_range"),
            (dict(COMMAND, end=f"{YEAR + 5}-01-01"), "calendar_refresh_range"),
        ):
            checked(
                http.post(PREFIX + "/jobs", json=value, headers=HEADERS), 400, error
            )
        checked(
            http.post(
                PREFIX + "/jobs",
                content=b'{"start":1,"start":2}',
                headers=HEADERS | {"Content-Type": "application/json"},
            ),
            400,
            "invalid_json_body",
        )
        isolated.controls.online = False
        checked(
            http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS),
            400,
            "calendar_not_authorized",
        )
        isolated.controls.online = True
        isolated.controls.enabled = False
        checked(
            http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS),
            400,
            "calendar_capability_disabled",
        )
        assert binding.jobs.list() == []
        isolated.controls.enabled = True
        command = dict(COMMAND, start="2096-12-31", end="2100-01-01")
        queued = checked(
            http.post(PREFIX + "/jobs", json=command, headers=HEADERS), 202
        )
        assert queued["request_id"] == JOB_ID and queued["asset"] == ASSET
        assert queued["state"] == "QUEUED" and queued["command"] == command
        assert queued["origin"] == "manual" and queued["strategy_id"] is None
        assert queued["provider_requests"] == 0 and queued["results"] == []
        assert json.loads(binding.jobs.path(JOB_ID).read_bytes()) == queued
        isolated.controls.enabled = False
        assert (
            checked(http.post(PREFIX + "/jobs", json=command, headers=HEADERS), 202)
            == queued
        )
        checked(
            http.post(
                PREFIX + "/jobs",
                json=dict(command, start="2096-12-30"),
                headers=HEADERS,
            ),
            400,
            "calendar_request_intent_conflict",
        )
        assert checked(http.get(PREFIX + "/jobs/" + JOB_ID)) == queued
    assert isolated.calls == []


def test_running_job_recovers_from_same_journal_and_publishes_real_evidence(isolated):
    class WorkerStopped(BaseException):
        pass

    def interrupted(_):
        raise WorkerStopped

    initial = isolated.binding(interrupted)
    with client(isolated.app(calendar_write_binding=initial)) as http:
        queued = checked(
            http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS), 202
        )
        with pytest.raises(WorkerStopped):
            initial.jobs.run_next()
        running = checked(http.get(PREFIX + "/jobs/" + JOB_ID))
    assert running["state"] == "RUNNING" and running["provider_requests"] == 1
    assert running["created_at"] == queued["created_at"]
    restarted = isolated.binding()
    with client(isolated.app(calendar_write_binding=restarted)) as http:
        assert checked(http.get(PREFIX + "/jobs/" + JOB_ID)) == running
        done = restarted.jobs.run_next()
        assert checked(http.get(PREFIX + "/jobs/" + JOB_ID)) == done
        assert (
            checked(http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS), 202)
            == done
        )
        assert checked(http.get(PREFIX + "/jobs")) == {"jobs": [done]}
        assert restarted.jobs.run_next() is None
        assert restarted.jobs.run(JOB_ID) == done
        query = checked(
            http.get(
                PREFIX + "/query",
                params={
                    "start": COMMAND["start"],
                    "end": COMMAND["end"],
                },
            )
        )
        assert [row["is_open"] for row in query["rows"]] == [False, False, False, True]
        strategy = checked(http.get(PREFIX + "/strategy"))
        assert (
            strategy["latest_any_execution"] == done
            and strategy["latest_execution"] is None
        )
        assert strategy["last_successful_collection_at"] == done["finished_at"]
        assert strategy["last_successful_execution"]["request_id"] == JOB_ID
        assert strategy["latest_data_period"] == f"{YEAR} 年度（交易所已确认）"
    assert done["state"] == "COMPLETE" and done["restart_count"] == 1
    assert done["request_id"] == JOB_ID and done["started_at"] == running["started_at"]
    assert done["provider_requests"] == 1 + len(isolated.calls) == 5
    assert isolated.calls == [
        government_search_url(YEAR),
        GOV_URL,
        EXCHANGE_INDEX,
        SSE_URL,
    ]
    result = done["results"][0]
    assert result["outcome"] == "NEW_PUBLICATION"
    assert result["effective_publication"]["exchange_confirmed"] is True
    assert (
        isolated.directory / JOB_ID / str(YEAR) / "sse-notice.html"
    ).read_bytes() == notice(exchange=True)
    assert len(isolated.store.sql.rows) == 1


def test_source_failure_keeps_old_publication_and_only_classifications(isolated):
    priming = isolated.binding()
    priming.jobs.submit(COMMAND)
    published = priming.jobs.run_next()["results"][0]["effective_publication"]

    def broken(_):
        raise httpx.ConnectError("private upstream diagnostic")

    binding = isolated.binding(broken)
    identity = str(uuid4())
    with client(isolated.app(calendar_write_binding=binding)) as http:
        checked(
            http.post(
                PREFIX + "/jobs",
                json=dict(COMMAND, request_id=identity),
                headers=HEADERS,
            ),
            202,
        )
        binding.jobs.run_next()
        job = checked(http.get(PREFIX + "/jobs/" + identity))
    assert job["state"] == "PARTIAL" and job["provider_requests"] == 2
    result = job["results"][0]
    assert result["outcome"] == "SOURCE_FAILED_CACHE_RETAINED"
    assert result["effective_publication"] == published
    assert result["attempts"] == [
        {"source": source, "classification": "ConnectError"}
        for source in ("state_council_holiday_notice", "sse_notice_index")
    ]
    assert (
        b"private upstream diagnostic" not in binding.jobs.path(identity).read_bytes()
    )
    assert len(isolated.store.sql.rows) == 1


def test_refresh_lock_serializes_workers_without_blocking_same_id_receipt(isolated):
    entered, release = Event(), Event()
    calls = []

    def blocked_get(url):
        calls.append(url)
        entered.set()
        assert release.wait(5)
        return official_bytes(url)

    first = isolated.binding(blocked_get)
    second = isolated.binding(blocked_get)
    with client(isolated.app(calendar_write_binding=first)) as http:
        checked(http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS), 202)
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(first.jobs.run, JOB_ID)
            try:
                assert entered.wait(5)
                duplicate = pool.submit(second.jobs.run, JOB_ID)
                running = checked(
                    http.post(PREFIX + "/jobs", json=COMMAND, headers=HEADERS), 202
                )
                assert (
                    running["state"] == "RUNNING" and running["provider_requests"] == 1
                )
                assert checked(http.get(PREFIX + "/jobs/" + JOB_ID)) == running
            finally:
                release.set()
            assert duplicate.result(timeout=5) == original.result(timeout=5)
    assert calls == [government_search_url(YEAR), GOV_URL, EXCHANGE_INDEX, SSE_URL]
    assert len(isolated.store.sql.rows) == 1


def test_restart_after_publication_rechecks_year_without_duplicate_version(
    isolated, monkeypatch
):
    class WorkerStopped(BaseException):
        pass

    binding = isolated.binding()
    save = isolated.store.save_trading_calendar

    def interrupted_save(*args):
        save(*args)
        raise WorkerStopped

    binding.jobs.submit(COMMAND)
    with monkeypatch.context() as patch:
        patch.setattr(isolated.store, "save_trading_calendar", interrupted_save)
        with pytest.raises(WorkerStopped):
            binding.jobs.run_next()
    assert binding.jobs.read(JOB_ID)["state"] == "RUNNING"
    assert len(isolated.store.sql.rows) == 1
    reloaded = isolated.binding()
    done = reloaded.jobs.run_next()
    assert done["request_id"] == JOB_ID and done["restart_count"] == 1
    assert done["state"] == "COMPLETE" and done["provider_requests"] == 8
    assert done["results"][0]["outcome"] == "FETCHED_UNCHANGED"
    assert len(isolated.store.sql.rows) == 1


def test_strategy_requires_current_same_journal_observation_and_persists_intent(
    isolated,
):
    binding = isolated.binding()
    path = isolated.directory / "periodic" / "intent.json"
    with client(isolated.app(calendar_write_binding=binding)) as http:
        assert checked(http.get(PREFIX + "/strategy"))["configured_enabled"] is True
        for observation in (
            None,
            {"timer_state": "active"},
            CalendarTimerObservation(isolated.directory, "active"),
            CalendarTimerObservation(
                isolated.directory.parent / "other", "active", True
            ),
        ):
            isolated.controls.timer = observation
            checked(
                http.post(
                    PREFIX + "/strategy", json={"enabled": False}, headers=HEADERS
                ),
                400,
                "calendar_not_authorized",
            )
            assert not path.parent.exists()
        isolated.controls.timer = CalendarTimerObservation(
            isolated.directory, "active", True, timer_substate="waiting"
        )
        isolated.controls.online = False
        # Legacy Help describes the routes, while Status proves current eligibility.
        assert "write_eligible" not in checked(http.get(PREFIX + "/help"))
        assert checked(http.get(PREFIX + "/status"))["write_eligible"] is False
        checked(
            http.post(PREFIX + "/strategy", json={"enabled": False}, headers=HEADERS),
            400,
            "calendar_not_authorized",
        )
        isolated.controls.online = True
        for body, error in (
            ({"enabled": 1}, "calendar_strategy_intent"),
            ({"enabled": "false"}, "calendar_strategy_intent"),
            ({"enabled": False, "start": COMMAND["start"]}, "calendar_strategy_fields"),
        ):
            checked(
                http.post(PREFIX + "/strategy", json=body, headers=HEADERS), 400, error
            )
        assert not path.exists()
        disabled = checked(
            http.post(PREFIX + "/strategy", json={"enabled": False}, headers=HEADERS)
        )
        assert disabled["id"] == STRATEGY and disabled["timer_state"] == "active"
        assert (
            disabled["timer_substate"] == "waiting"
            and disabled["write_eligible"] is True
        )
        assert disabled["configured_enabled"] is disabled["enabled"] is False
        assert json.loads(path.read_bytes()) == {"enabled": False}
        assert sorted(p.name for p in path.parent.iterdir()) == [
            "intent.json",
            "intent.lock",
        ]

    isolated.controls.timer = None
    reloaded = isolated.binding()
    with client(isolated.app(calendar_write_binding=reloaded)) as http:
        value = checked(http.get(PREFIX + "/strategy"))
        assert value["configured_enabled"] is value["write_eligible"] is False
        assert value["timer_state"] == "UNVERIFIED"
        checked(
            http.post(PREFIX + "/strategy", json={"enabled": True}, headers=HEADERS),
            400,
            "calendar_not_authorized",
        )
        assert json.loads(path.read_bytes()) == {"enabled": False}
        assert checked(http.get(PREFIX + "/jobs")) == {"jobs": []}
        isolated.controls.timer = CalendarTimerObservation(
            isolated.directory, "active", True
        )
        isolated.controls.enabled = False
        configured = checked(
            http.post(PREFIX + "/strategy", json={"enabled": True}, headers=HEADERS)
        )
        assert (
            configured["configured_enabled"] is True and configured["enabled"] is False
        )
        assert json.loads(path.read_bytes()) == {"enabled": True}
        assert not path.with_suffix(".tmp").exists()
    assert isolated.timer_checks and set(isolated.timer_checks) == {isolated.directory}


def periodic_identity(slot):
    return str(uuid5(NAMESPACE_URL, "mdf-calendar-official:" + slot))


def test_periodic_catch_up_restarts_and_reuses_the_same_receipt(isolated):
    class WorkerStopped(BaseException):
        pass

    def interrupted(_):
        raise WorkerStopped

    slot = "2027-01-04"
    identity = periodic_identity(slot)
    first = isolated.binding(
        interrupted, clock=lambda: datetime(2027, 1, 3, 23, 59, tzinfo=UTC)
    ).jobs
    with pytest.raises(WorkerStopped):
        first.run_periodic()
    running = first.read(identity)
    assert running["state"] == "RUNNING" and running["provider_requests"] == 1
    assert running["command"] == {
        "request_id": identity,
        "start": "2027-01-01",
        "end": "2027-12-31",
    }
    assert running["origin"] == "periodic" and running["strategy_id"] == STRATEGY
    assert running["scheduled_for"] == slot and "clock_controlled" not in running

    binding = isolated.binding(clock=lambda: datetime(2027, 1, 4, 7, tzinfo=UTC))
    assert binding.jobs is not first and binding.jobs.directory == first.directory
    completed = binding.jobs.run_periodic()
    assert completed["state"] == "COMPLETE" and completed["restart_count"] == 1
    assert completed["request_id"] == identity
    assert completed["created_at"] == running["created_at"]
    assert completed["started_at"] == running["started_at"]
    assert completed["provider_requests"] == 1 + len(isolated.calls) == 5
    assert binding.jobs.run_periodic() == completed
    assert isolated.binding().jobs.list() == [completed]
    assert len(isolated.store.sql.rows) == 1 and len(isolated.calls) == 4
    with client(isolated.app(calendar_write_binding=binding)) as http:
        assert checked(http.get(PREFIX + "/jobs/" + identity)) == completed
        strategy = checked(http.get(PREFIX + "/strategy"))
        assert strategy["latest_execution"] == completed
        assert strategy["latest_periodic_execution"]["request_id"] == identity
        assert strategy["last_successful_execution"]["request_id"] == identity


def test_periodic_respects_same_journal_intent_and_capability(isolated):
    binding = isolated.binding(clock=lambda: datetime(2027, 1, 4, 7, tzinfo=UTC))
    isolated.controls.timer = CalendarTimerObservation(
        isolated.directory, "active", verified=True
    )
    paused = {"state": "PAUSED", "provider_requests": 0}
    isolated.controls.enabled = False
    assert binding.jobs.run_periodic() == paused
    assert list(isolated.directory.iterdir()) == []
    isolated.controls.enabled = True
    with client(isolated.app(calendar_write_binding=binding)) as http:
        for enabled in (False, True):
            result = checked(
                http.post(
                    PREFIX + "/strategy", json={"enabled": enabled}, headers=HEADERS
                )
            )
            assert result["configured_enabled"] is enabled
            if not enabled:
                assert binding.jobs.run_periodic() == paused
                assert binding.jobs.list() == isolated.calls == []
    assert binding.jobs.run_periodic()["state"] == "COMPLETE"


@pytest.mark.parametrize("intent", [b"{", b'{"enabled":1}', b"{}", b"[]", None])
def test_bad_periodic_intent_rejects_reads_and_execution(isolated, intent):
    binding = isolated.binding()
    path = isolated.directory / "periodic" / "intent.json"
    path.parent.mkdir()
    if intent is None:
        path.mkdir()
    else:
        path.write_bytes(intent)
    with pytest.raises(
        CalendarReadUnavailable, match="calendar_strategy_read_unavailable"
    ):
        binding.jobs.run_periodic()
    with client(isolated.app(calendar_write_binding=binding)) as http:
        checked(
            http.get(PREFIX + "/strategy"), 503, "calendar_strategy_read_unavailable"
        )
    assert binding.jobs.list() == isolated.calls == []


def test_periodic_slots_and_year_plans_follow_shanghai_midnight(isolated):
    def unavailable(_):
        raise httpx.ConnectError("synthetic source outage")

    now = datetime(2026, 10, 31, 15, 59, tzinfo=UTC)
    jobs = isolated.binding(unavailable, clock=lambda: now).jobs
    for utc, slot, years in (
        (now, "2026-10-31", [2026]),
        (datetime(2026, 10, 31, 16, tzinfo=UTC), "2026-11-01", [2026, 2027]),
        (datetime(2026, 12, 31, 15, 59, tzinfo=UTC), "2026-12-31", [2026, 2027]),
        (datetime(2026, 12, 31, 16, tzinfo=UTC), "2027-01-01", [2027]),
    ):
        now = utc
        job = jobs.run_periodic()
        assert job["request_id"] == periodic_identity(slot)
        assert job["scheduled_for"] == slot
        assert (job["start"], job["end"]) == (f"{years[0]}-01-01", f"{years[-1]}-12-31")
        assert [result["year"] for result in job["results"]] == years


def test_periodic_rejects_a_manual_receipt_at_the_same_identity(isolated):
    jobs = isolated.binding(clock=lambda: datetime(2027, 1, 4, 7, tzinfo=UTC)).jobs
    identity = periodic_identity("2027-01-04")
    manual = jobs.submit(
        {"request_id": identity, "start": "2027-01-01", "end": "2027-12-31"}
    )
    with pytest.raises(ContractError, match="calendar_request_intent_conflict"):
        jobs.run_periodic()
    assert jobs.list() == [manual] and manual["origin"] == "manual"
    assert isolated.calls == []


@pytest.fixture
def systemd_facts(isolated, monkeypatch):
    timer, service = "candidate-calendar.timer", "candidate-collector.service"
    assignment = f"MDF_CALENDAR_JOURNAL={isolated.directory}"
    calendar = (
        "{ OnCalendar=*-*-* 08:00:00 Asia/Shanghai ; "
        "next_elapse=Mon 2026-12-07 08:00:00 CST }"
    )
    facts = {
        timer: {
            "Id": timer,
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "waiting",
            "Unit": service,
            "TimersCalendar": calendar,
            "TimersMonotonic": "{ OnActiveSec=5s ; next_elapse=1min }",
            "NextElapseUSecRealtime": "Mon 2026-12-07 08:00:00 CST",
            "LastTriggerUSec": "Sun 2026-12-06 10:26:15 CST",
        },
        service: {
            "Id": service,
            "LoadState": "loaded",
            "Environment": "OTHER=value " + shlex.quote(assignment),
            "UnsetEnvironment": "",
        },
    }
    calls, failures = [], {}

    def read(argv, *, capture_output, text, check, timeout, env):
        assert argv[:4] == ["systemctl", "show", "--no-pager", "--all"]
        assert argv[5] == "--" and len(argv) == 7
        assert capture_output and text and check and timeout == 2
        assert env == {"LC_ALL": "C", "TZ": "Asia/Shanghai"}
        unit = argv[-1]
        calls.append(unit)
        if unit in failures:
            raise failures[unit]
        prefix, _, names = argv[4].partition("=")
        assert prefix == "--property"
        output = "".join(
            f"{name}={facts[unit][name]}\n"
            for name in names.split(",")
            if name in facts[unit]
        )
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", read)
    return SimpleNamespace(
        timer=timer,
        service=service,
        facts=facts,
        calendar=calendar,
        assignment=assignment,
        calls=calls,
        failures=failures,
        observe=SystemdCalendarTimerObserver(
            timer_unit=timer, service_unit=service, journal=isolated.directory
        ),
    )


def test_systemd_observer_refreshes_real_facts_for_the_strategy_gate(
    isolated, systemd_facts
):
    systemd = systemd_facts
    systemd.facts[systemd.timer]["TimersCalendar"] = (
        "{ OnCalendar=Mon *-*-* 09:30:00 Asia/Shanghai ; next_elapse=n/a }\n"
        "TimersCalendar=" + systemd.calendar
    )
    assert systemd.observe(isolated.directory.parent / "unbound") is None
    assert systemd.calls == []
    binding = replace(isolated.binding(), observe_timer=systemd.observe)
    assert binding.timer() == CalendarTimerObservation(
        journal=isolated.directory,
        timer_state="active",
        verified=True,
        timer_substate="waiting",
        next_trigger="2026-12-07T08:00:00+08:00",
        last_trigger="2026-12-06T10:26:15+08:00",
        timer_unit=systemd.timer,
    )
    with client(isolated.app(calendar_write_binding=binding)) as http:
        disabled = checked(
            http.post(PREFIX + "/strategy", json={"enabled": False}, headers=HEADERS)
        )
        assert disabled["source"] == systemd.timer
        assert disabled["write_eligible"] is True and disabled["enabled"] is False
        systemd.facts[systemd.service]["Environment"] = "MDF_CALENDAR_JOURNAL=/other"
        checked(
            http.post(PREFIX + "/strategy", json={"enabled": True}, headers=HEADERS),
            400,
            "calendar_not_authorized",
        )
        strategy = checked(http.get(PREFIX + "/strategy"))
        assert strategy["timer_state"] == "UNVERIFIED"
        assert strategy["configured_enabled"] is strategy["write_eligible"] is False
    assert systemd.calls == [systemd.timer, systemd.service] * 4


def test_systemd_observer_accepts_known_inactive_timer_without_trigger_times(
    isolated, systemd_facts
):
    systemd = systemd_facts
    systemd.facts[systemd.timer].update(
        ActiveState="inactive",
        SubState="dead",
        NextElapseUSecRealtime="",
        LastTriggerUSec="n/a",
    )
    result = systemd.observe(isolated.directory)
    assert result.verified is True and result.timer_state == "inactive"
    assert result.next_trigger is result.last_trigger is None


@pytest.mark.parametrize(
    ("unit_kind", "property_name", "bad_value"),
    [
        ("timer", "Id", "other.timer"),
        ("timer", "LoadState", "not-found"),
        ("timer", "Unit", "other.service"),
        ("timer", "ActiveState", "unknown"),
        ("timer", "SubState", "dead"),
        ("timer", "TimersCalendar", ""),
        (
            "timer",
            "TimersCalendar",
            "{ OnCalendar=*-*-* 09:00:00 Asia/Shanghai ; next_elapse=n/a }",
        ),
        ("timer", "TimersCalendar", "{ OnCalendar=*-*-* 08:00:00 ; next_elapse=n/a }"),
        (
            "timer",
            "TimersCalendar",
            "{ OnCalendar=*-*-* 08:00:00 Asia/ShanghaiX ; next_elapse=n/a }",
        ),
        ("timer", "NextElapseUSecRealtime", "Mon 2026-12-07 08:00:00 UTC"),
        ("timer", "LastTriggerUSec", "not a timestamp"),
        ("timer", "LastTriggerUSec", None),
        ("service", "Id", "other.service"),
        ("service", "LoadState", "masked"),
        ("service", "Environment", ""),
        ("service", "Environment", "MDF_CALENDAR_JOURNAL=relative"),
        ("service", "Environment", "MDF_CALENDAR_JOURNAL='/broken"),
        ("service", "EnvironmentFiles", "/tmp/override (ignore_errors=no)"),
        ("service", "UnsetEnvironment", "MDF_CALENDAR_JOURNAL"),
    ],
)
def test_systemd_observer_rejects_missing_or_wrong_facts(
    isolated, systemd_facts, unit_kind, property_name, bad_value
):
    facts = systemd_facts.facts[getattr(systemd_facts, unit_kind)]
    if bad_value is None:
        del facts[property_name]
    else:
        facts[property_name] = bad_value
    assert systemd_facts.observe(isolated.directory) is None


def test_systemd_observer_rejects_ambiguous_environment_and_output(
    isolated, systemd_facts
):
    systemd = systemd_facts
    service = systemd.facts[systemd.service]
    service["Environment"] = f"{systemd.assignment} {systemd.assignment}"
    assert systemd.observe(isolated.directory) is None
    service["Environment"] = systemd.assignment + "\nLoadState=loaded"
    assert systemd.observe(isolated.directory) is None


@pytest.mark.parametrize(
    ("unit_kind", "error"),
    [
        ("timer", FileNotFoundError("systemctl missing")),
        ("timer", subprocess.TimeoutExpired("systemctl", 2)),
        ("service", subprocess.CalledProcessError(1, "systemctl")),
        ("service", subprocess.TimeoutExpired("systemctl", 2)),
    ],
)
def test_systemd_observer_rejects_reader_errors(
    isolated, systemd_facts, unit_kind, error
):
    systemd_facts.failures[getattr(systemd_facts, unit_kind)] = error
    assert systemd_facts.observe(isolated.directory) is None


@pytest.mark.parametrize(
    ("key", "invalid", "classification"),
    [
        ("timer_unit", "*.timer", "calendar_timer_unit_invalid"),
        ("timer_unit", "candidate@.timer", "calendar_timer_unit_invalid"),
        ("timer_unit", "/path/candidate.timer", "calendar_timer_unit_invalid"),
        ("service_unit", "candidate.timer", "calendar_service_unit_invalid"),
        ("journal", "relative/calendar-jobs", "calendar_timer_journal_invalid"),
    ],
)
def test_systemd_observer_requires_explicit_valid_binding(
    isolated, key, invalid, classification
):
    options = dict(
        timer_unit="candidate.timer",
        service_unit="candidate.service",
        journal=isolated.directory,
    )
    options[key] = invalid
    with pytest.raises(ContractError, match=classification):
        SystemdCalendarTimerObserver(**options)
