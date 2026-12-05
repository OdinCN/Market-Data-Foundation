"""Restart, provenance and request-control tests over synthetic BEA responses."""

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest

from market_data_foundation.historical import gdp_history_checkpoint
from market_data_foundation.historical.bls_cpi_direct_live import HttpResult
from market_data_foundation.historical.cpi_timeseries_store import canonical, digest
from market_data_foundation.historical.gdp_contract import SERIES_IDS, TABLES
from market_data_foundation.historical.gdp_history_checkpoint import MAX_AGE
from market_data_foundation.historical.gdp_schedule import (
    HISTORY_MAX_TRANSPORT_ATTEMPTS,
    GdpReleaseScheduler,
)
from market_data_foundation.historical.gdp_source import GdpRangeSource
from market_data_foundation.historical.gdp_store import InMemoryGdpStore
from market_data_foundation.historical.gdp_timeseries import (
    GdpTimeSeriesService,
    quarters,
)
from market_data_foundation.web.gdp_jobs import GdpJobRunner, WebError
from tests.test_gdp_chain import DatasetWire, Raw
from tests.test_gdp_schedule import event, ics
from tests.test_gdp_source import KEY

START, END = "2022-Q4", "2026-Q3"
NEXT_RELEASE = datetime(2026, 11, 25, 14, 30, tzinfo=UTC)
PLAN = [
    (table, years) for years in ("2021,2022,2023,2024,2025", "2026") for table in TABLES
]


@pytest.fixture
def recovery(tmp_path):
    release = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
    clock = [release - timedelta(minutes=2)]
    archive = Raw()
    store = InMemoryGdpStore(archive, clock=lambda: clock[0] + timedelta(seconds=1))

    def start(outcomes=(), *, key_loader=lambda: KEY, overrides=None):
        wire = DatasetWire()
        wire.overrides = overrides or {}
        post = wire.post
        statuses = iter(outcomes)
        exchanges = []

        def exchange(*args, **kwargs):
            response = post(*args, **kwargs)
            call = wire.calls[-1]
            exchanges.append(
                (
                    call["TableName"][0],
                    call["Year"][0],
                    clock[0],
                    store.status(),
                    len(archive.saved),
                )
            )
            status = next(statuses, 200)
            if status == "partial":
                doc = json.loads(response.body)
                doc["BEAAPI"]["Results"]["Data"].pop()
                return HttpResult(200, json.dumps(doc).encode(), {})
            if status == "buffer_gap":
                doc = json.loads(response.body)
                rows = doc["BEAAPI"]["Results"]["Data"]
                doc["BEAAPI"]["Results"]["Data"] = [
                    row for row in rows if row["TimePeriod"] != "2021Q4"
                ]
                return HttpResult(200, json.dumps(doc).encode(), {})
            if status == "malformed":
                return HttpResult(200, b"{", {})
            if status == "release_boundary":
                clock[0] = NEXT_RELEASE
                return response
            if status == 429:
                return HttpResult(429, b"", {"Retry-After": "360"})
            return response if status == 200 else HttpResult(status, b"", {})

        def sleep(seconds):
            clock[0] += timedelta(seconds=seconds)

        wire.post = exchange
        source = GdpRangeSource(
            credential_loader=key_loader,
            transport=wire,
            clock=lambda: clock[0],
            sleep=sleep,
            request_control_path=tmp_path / "shared-bea.json",
            max_transport_attempts=HISTORY_MAX_TRANSPORT_ATTEMPTS,
        )
        runner = GdpJobRunner(
            GdpTimeSeriesService(store, source),
            tmp_path / "jobs",
            clock=lambda: clock[0],
        )
        scheduler = GdpReleaseScheduler(
            runner,
            tmp_path / "schedule.json",
            clock=lambda: clock[0],
            history_start=START,
            calendar_fetcher=lambda: ics(event()),
        )
        return scheduler, runner, exchanges

    scheduler, runner, _ = start()
    assert runner.service.update_range(START, END)["coverage"]["available"] == 128
    scheduler.refresh_calendar()
    clock[0] = release
    assert scheduler.due_check()["state"] == "complete"
    return start, clock, store, archive


def sidecars(runner):
    return list(runner.journal.directory.glob(".gdp-history-*.checkpoint"))


def receipt(scheduler, runner):
    outcome = scheduler.due_check()
    return outcome, runner.journal.read(outcome["job_id"])


def next_due(scheduler):
    return datetime.fromisoformat(
        scheduler.status()["targets"][0]["history"]["next_attempt_at"]
    )


def test_restart_resumes_third_step_and_publishes_only_full_range(recovery):
    start, clock, store, archive = recovery
    changes = {("A191RX", "2023Q1"): "25000", ("LB000003", "2023Q1"): "30000"}
    scheduler, runner, first = start(
        [503, 200, 503, 200, 503, 503, 503], overrides=changes
    )
    before = store.status(), len(archive.saved)
    published = scheduler.status()["targets"][0]["target"]
    current = runner.service.query_range(END, END)
    failed, job = receipt(scheduler, runner)
    assert failed["state"] == "awaiting_provider"
    assert job["state"] == "failed"
    assert job["result"] == {
        "provider_requests": 3,
        "provider_attempts": 7,
        "provider_http_status": 503,
        "retry_at": None,
    }
    assert [x[:2] for x in first] == [PLAN[0]] * 2 + [PLAN[1]] * 2 + [PLAN[2]] * 3
    assert (store.status(), len(archive.saved)) == before
    assert runner.service.query_range(END, END) == current
    paths = sidecars(runner)
    assert len(paths) == 2
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in paths)
    for path in paths:
        data = json.loads(path.read_bytes().split(b"\n", 1)[1])
        assert data["job_id"] == job["job_id"]
        assert data["identity"]["scope"]["schedule"]["origin_job_id"] == job["job_id"]
        assert data["identity"]["guarded_range"] == ["2021-Q4", END]
        raw = base64.b64decode(data["projection"])
        projection = json.loads(raw)
        assert "Request" not in projection and KEY.encode() not in raw
    command = {k: job[k] for k in ("request_id", "action", "start", "end")}
    scope = data["identity"]["scope"]["schedule"]
    options = {"origin": "schedule", "stage": "history", "history_scope": scope}
    assert runner.submit(command, **options) == job
    with pytest.raises(WebError, match="request_id_conflict"):
        runner.submit(dict(command, start="2022-Q3"), **options)
    with pytest.raises(WebError, match="request_id_conflict"):
        runner.submit(
            command, **dict(options, history_scope=dict(scope, uid="changed"))
        )
    with pytest.raises(WebError, match="request_id_conflict"):
        runner.submit(command)

    resolutions = []

    def resolve():
        resolutions.append(clock[0])
        return KEY

    clock[0] = max(clock[0], next_due(scheduler))
    fresh, reader, second = start(key_loader=resolve)
    assert fresh is not scheduler and reader is not runner
    outcome, complete = receipt(fresh, reader)
    assert outcome["state"] == "complete" == complete["state"]
    assert resolutions and len(resolutions) == 1
    assert [x[:2] for x in second] == PLAN[2:]
    assert all(
        b[2] - a[2] >= timedelta(seconds=3.1)
        for a, b in zip(first + second, (first + second)[1:])
    )
    assert all((x[3], x[4]) == before for x in first + second)
    assert complete["result"]["provider_requests"] == 6
    assert complete["result"]["provider_attempts"] == 6
    assert complete["result"]["source_missing"] == []
    assert complete["result"]["readback"]["verified"] is True
    assert complete["result"]["coverage"]["available"] == 128
    local = reader.service.query_range(START, END)
    assert {(p["series_id"], p["quarter"]) for p in local["points"]} == {
        (s, q) for s in SERIES_IDS for q in quarters(START, END)
    }
    for series, at in (("A191RX", first[1][2]), ("LB000003", first[3][2])):
        (point,) = [
            p
            for p in local["points"]
            if (p["series_id"], p["quarter"]) == (series, "2023-Q1")
        ]
        assert point["origin"] == "local"
        assert point["observed_at"] == at.isoformat()
        assert point["value"] == changes[(series, "2023Q1")]
        assert store.batches[point["batch_id"]].attempts == 2
    assert local["provider_requests"] == local["provider_attempts"] == 0
    state = fresh.status()
    assert state["targets"][0]["target"] == published
    assert reader.service.query_range(END, END) == current
    assert [a["reserved_http"] for a in state["data_admissions"]] == [8, 24, 24]
    assert len(reader.executions()["executions"]) == 3
    assert not sidecars(reader)


@pytest.mark.parametrize("invalid", ["checksum", "identity", "expired", "unknown"])
def test_invalid_retained_step_is_refetched(recovery, invalid):
    start, clock, _, _ = recovery
    scheduler, runner, _ = start([200, 503, 503, 503])
    _, failed = receipt(scheduler, runner)
    (path,) = sidecars(runner)
    checksum, payload = path.read_bytes().split(b"\n", 1)
    clock[0] = max(clock[0], next_due(scheduler))
    if invalid == "checksum":
        path.write_bytes(checksum + b"\n" + payload + b" ")
    elif invalid == "identity":
        data = json.loads(payload)
        data["identity"]["scope"]["schedule"]["event_id"] = "different-event"
        changed = canonical(data).encode()
        path.write_bytes(digest(changed).encode() + b"\n" + changed)
    elif invalid == "expired":
        clock[0] = datetime.fromisoformat(json.loads(payload)["observed_at"]) + MAX_AGE
    else:
        runner.journal.save(dict(failed, state="unknown"))
    fresh, reader, calls = start()
    _, complete = receipt(fresh, reader)
    assert [x[:2] for x in calls] == PLAN
    assert complete["result"]["provider_requests"] == 8
    assert complete["result"]["readback"]["verified"] is True


@pytest.mark.parametrize("response", [204, "partial"])
def test_incomplete_step_keeps_partial_receipt_and_refetches_next_time(
    recovery, response
):
    start, clock, store, archive = recovery
    scheduler, runner, calls = start([200, response])
    before = store.status(), len(archive.saved)
    outcome, job = receipt(scheduler, runner)
    assert outcome["state"] == "awaiting_provider"
    assert job["state"] == "complete"
    assert job["result"]["completion"] == "source_coverage_partial"
    assert job["result"]["source_missing"]
    assert [x[:2] for x in calls] == PLAN
    assert all((x[3], x[4]) == before for x in calls)
    assert len(sidecars(runner)) == 7
    clock[0] = max(clock[0], next_due(scheduler))
    fresh, reader, calls = start()
    _, complete = receipt(fresh, reader)
    assert [x[:2] for x in calls] == [PLAN[1]]
    assert complete["result"]["coverage"]["available"] == 128
    assert complete["result"]["provider_attempts"] == 1
    assert not sidecars(reader)


def test_gap_only_in_calculation_buffer_keeps_complete_target_coverage(recovery):
    start, _, _, _ = recovery
    scheduler, runner, calls = start(["buffer_gap"])
    outcome, job = receipt(scheduler, runner)
    assert [x[:2] for x in calls] == PLAN
    assert outcome["state"] == job["state"] == "complete"
    assert job["result"]["source_missing"] == []
    assert job["result"]["completion"] == "local_readback_verified"
    assert job["result"]["coverage"]["available"] == 128
    assert sidecars(runner) == []


def test_malformed_step_is_never_checkpointed_or_published(recovery):
    start, _, store, archive = recovery
    scheduler, runner, calls = start([200, "malformed"])
    before = store.status(), len(archive.saved)
    outcome, job = receipt(scheduler, runner)
    assert outcome["state"] == job["state"] == "unknown"
    assert [x[:2] for x in calls] == PLAN[:2]
    assert len(sidecars(runner)) == 1
    assert (store.status(), len(archive.saved)) == before


def test_step_returning_at_next_release_is_not_retained_or_published(recovery):
    start, clock, store, archive = recovery
    scheduler, runner, calls = start(["release_boundary"])
    scheduler.import_calendar(
        ics(event(), event("Third", "20261125T143000Z", "third")), clock[0]
    )
    before = store.status(), len(archive.saved)

    outcome, job = receipt(scheduler, runner)

    assert outcome["state"] == "awaiting_provider"
    assert job["state"] == "failed"
    assert job["classification"] == "gdp_timeseries_source_checkpoint_release_boundary"
    assert job["result"]["provider_requests"] == job["result"]["provider_attempts"] == 1
    assert [x[:2] for x in calls] == PLAN[:1]
    assert clock[0] == NEXT_RELEASE
    assert not sidecars(runner)
    assert (store.status(), len(archive.saved)) == before


def test_new_admitted_release_invalidates_retained_step_before_expiry(recovery):
    start, clock, _, _ = recovery
    scheduler, runner, _ = start([200, 503, 503, 503])
    receipt(scheduler, runner)
    (path,) = sidecars(runner)
    captured = json.loads(path.read_bytes().split(b"\n", 1)[1])["observed_at"]
    scheduler.import_calendar(
        ics(event(), event("Third", "20261125T143000Z", "third")), clock[0]
    )
    clock[0] = NEXT_RELEASE
    assert clock[0] - datetime.fromisoformat(captured) < MAX_AGE
    assert scheduler.due_check()["state"] == "complete"  # Third estimate target.
    state = scheduler._read()
    state["targets"][1]["history"]["next_attempt_at"] = (
        clock[0] + timedelta(hours=2)
    ).isoformat()
    scheduler._save(state)
    fresh, reader, calls = start()
    _, complete = receipt(fresh, reader)
    assert [x[:2] for x in calls] == PLAN
    assert complete["result"]["readback"]["verified"] is True


def test_retry_after_and_rolling_reservations_still_apply(recovery):
    start, clock, _, _ = recovery
    scheduler, runner, _ = start([200, 200, 503, 503, 503])
    receipt(scheduler, runner)
    clock[0] = max(clock[0], next_due(scheduler))
    second, reader, calls = start([429])
    _, throttled = receipt(second, reader)
    assert [x[:2] for x in calls] == [PLAN[2]]
    assert throttled["result"]["provider_requests"] == 1
    assert throttled["result"]["provider_attempts"] == 1
    retry = datetime.fromisoformat(throttled["result"]["retry_at"])
    assert next_due(second) == retry == clock[0] + timedelta(seconds=360)
    clock[0] = retry - timedelta(seconds=1)
    third, reader, calls = start()
    assert third.due_check()["action"] == "not_due"
    assert not calls
    clock[0] = retry
    _, complete = receipt(third, reader)
    assert [x[:2] for x in calls] == PLAN[2:]
    assert complete["state"] == "complete"
    assert sum(a["reserved_http"] for a in third.status()["data_admissions"]) == 80


def test_no_reuse_without_resolving_credential(recovery):
    start, clock, store, archive = recovery
    scheduler, runner, _ = start([200, 503, 503, 503])
    receipt(scheduler, runner)
    before = store.status(), len(archive.saved)
    clock[0] = max(clock[0], next_due(scheduler))
    fresh, reader, calls = start(key_loader=lambda: None)
    result, job = receipt(fresh, reader)
    assert result["state"] == "unknown"
    assert job["classification"] == "gdp_timeseries_bea_credential_invalid"
    assert job["result"]["provider_attempts"] == 0
    assert not calls
    assert (store.status(), len(archive.saved)) == before


def test_uncertain_checkpoint_write_requires_admin_review(recovery, monkeypatch):
    start, _, store, archive = recovery
    scheduler, runner, calls = start()
    before = store.status(), len(archive.saved)
    write = gdp_history_checkpoint._write_atomic

    def after_rename(path, content):
        write(path, content)
        raise OSError("private operating system text")

    monkeypatch.setattr(gdp_history_checkpoint, "_write_atomic", after_rename)
    result, job = receipt(scheduler, runner)
    assert result["state"] == "unknown"
    assert job["classification"] == "gdp_history_checkpoint_write_unknown"
    assert job["result"]["provider_requests"] == job["result"]["provider_attempts"] == 1
    assert [x[:2] for x in calls] == [PLAN[0]]
    assert (store.status(), len(archive.saved)) == before
    assert scheduler.due_check()["action"] == "not_due"
