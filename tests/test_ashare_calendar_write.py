"""Test the actual ASGI composition with disposable calendar bindings."""

import json
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from market_data_foundation.historical.ashare_calendar import ASSET, PREFIX, STRATEGY
from market_data_foundation.historical.tdx_trading_calendar import (
    EXCHANGE_INDEX,
    GOVERNMENT_TITLE,
    government_search_url,
)
from market_data_foundation.web.ashare_calendar_read import CalendarReadHost
from market_data_foundation.web.ashare_calendar_write import (
    CalendarJobs,
    CalendarTimerObservation,
    CalendarWriteBinding,
)
from market_data_foundation.web.pce_dev_host import (
    CANDIDATE_ORIGIN,
    FULL_WORKBENCH_READ_ORIGIN,
)
from tests.test_cpi_timeseries_web_host import setup
from tests.test_tdx_calendar_publication import CalendarStore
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

    def binding(getter=get):
        jobs = CalendarJobs(
            directory, store, get=getter, capability_enabled=lambda: controls.enabled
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
