"""Deterministic pages, retained recovery, local API and coverage failures."""

import base64
import fcntl
import json
import os
import stat
import struct
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_p0_contract import ORIGIN, PREFIX
from market_data_foundation.historical.tdx_p0_jobs import (
    DailyJobs,
    atomic,
    batch_from_pending,
    coverage,
    latest_day,
    strategy_slot_id,
    validate,
)
from market_data_foundation.historical.tdx_p0_source import (
    GoDailySource,
    TdxError,
    encoded,
    verify_wire,
)
from market_data_foundation.historical.tdx_p0_strategy import DailyStrategy
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from market_data_foundation.runtime.tdx_watchlist import V100_DRIVER_SDK_RELEASE
from market_data_foundation.storage.tdx_daily_pg import OfflineCurrent
from market_data_foundation.web.tdx_daily_api import (
    DailyRuntime,
    TdxOptions,
    tdx_router,
)


def test_daily_driver_forged_sidecar_cannot_authorize_unknown_bytes(
    tmp_path, monkeypatch
):
    binary = tmp_path / "unknown-driver"
    binary.write_bytes(b"#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    binary.with_suffix(".build.json").write_bytes(
        encoded(
            dict(state="built", binary_sha256=sha256(binary.read_bytes()).hexdigest())
        )
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("untrusted_child_must_not_start")

    monkeypatch.setattr(
        "market_data_foundation.historical.tdx_p0_source.subprocess.Popen", forbidden
    )
    source = GoDailySource(binary, "unused:1", tmp_path / "raw", live_opt_in=True)
    with pytest.raises(ContractError, match="driver_binary_release_mismatch"):
        source._connect()


class Store:
    def observed_names(self, day, cutoff, market):
        return {}

    def name_changes(self, day, cutoff, market):
        return {}

    def __init__(self):
        self.oracle = OfflineCurrent()
        self.fail_after_commit = False
        self.snapshots = []

    def universe(self, **_):
        return (
            self.snapshots[-1]
            if self.snapshots
            else dict(
                snapshot_id="roster",
                members=[dict(market=2, instrument="920002", name="fixture")],
                details=dict(
                    markets=[dict(market=m, state="COMPLETE") for m in (0, 1, 2)]
                ),
            )
        )

    def save_universe(self, snapshot):
        self.snapshots.append(snapshot)

    def write(self, batch):
        result = self.oracle.apply(batch)
        if self.fail_after_commit:
            self.fail_after_commit = False
            raise TdxError("commit_outcome_unknown")
        return result

    def query(self, **_):
        return dict(rows=[], total=0, as_of=datetime.now(UTC), provider_requests=0)

    def summary(self):
        return dict(markets=[], provider_requests=0)


class Source:
    def __init__(
        self,
        directory,
        *,
        repeated=False,
        fail=False,
        length=1000,
        volumes=None,
        days=None,
        page_size=None,
    ):
        self.directory = directory
        self.requests = 0
        self.closed = False
        self.repeated = repeated
        self.fail = fail
        self.offsets = []
        self.days = (
            [date(2020, 1, 1) + timedelta(days=i) for i in range(length)]
            if days is None
            else days
        )
        self.volumes = volumes or {}
        if page_size is not None:
            self.page_size = page_size

    def request(self, operation, market, code="", start=0, count=0):
        self.requests += 1
        self.offsets.append(start)
        if self.fail:
            raise TdxError("timeout")
        request = dict(
            id=uuid4().hex,
            operation=operation,
            market=market,
            code=code,
            start=start,
            count=count,
        )
        if operation == "GetKline":
            offset = 0 if self.repeated else start
            selected = self.days[
                max(0, len(self.days) - offset - count) : max(
                    0, len(self.days) - offset
                )
            ]
            rows = [
                dict(
                    Time=d.isoformat() + "T15:00:00+08:00",
                    Open=1000,
                    High=1100,
                    Low=900,
                    Close=1050,
                    Volume=self.volumes.get(d, 0),
                    Amount=0,
                    Last=999,
                    Order=0,
                    UpCount=0,
                    DownCount=0,
                )
                for d in selected
            ]
            projection = dict(Count=len(rows), List=rows or None)
            payload = struct.pack("<H", len(rows))
        else:
            projection = dict(
                Count=1,
                List=[
                    dict(
                        Code="920002"
                        if market == 2
                        else "600000"
                        if market == 1
                        else "000001",
                        Name="fixture",
                    )
                ],
            )
            payload = b"\x01\x00"
        sent = (
            request_wire(SimpleNamespace(**request), 0)
            if operation != "GetBJDirectory"
            else request_wire(None, 0)
        )
        header = bytearray(16)
        header[:4] = bytes.fromhex("b1cb7400")
        struct.pack_into("<I", header, 5, 2)
        header[10:12] = sent[10:12]
        struct.pack_into("<HH", header, 12, len(payload), len(payload))
        row = dict(
            request=request,
            received_at=datetime.now(UTC).isoformat(),
            request_wire=base64.b64encode(sent).decode(),
            response_wire=base64.b64encode(header + payload).decode(),
            source_projection=projection,
            classification="retained_raw",
        )
        raw = encoded(row)
        path = self.directory / (request["id"] + ".json")
        path.write_bytes(raw)
        return dict(row=row, path=str(path), sha256=sha256(raw).hexdigest())

    def close(self):
        self.closed = True


def jobs(tmp_path, store=None, **source_options):
    store = store or Store()
    sources = []

    def factory(_):
        source = Source(tmp_path, **source_options)
        sources.append(source)
        return source

    return DailyJobs(tmp_path / "jobs", store, factory, workers=1), store, sources


def test_retention_sync_failure_cannot_admit_a_source_page(tmp_path, monkeypatch):
    source = GoDailySource("unused", "fixture.invalid:1", tmp_path, live_opt_in=True)
    sent = {}
    monkeypatch.setattr(source, "_connect", lambda: None)
    monkeypatch.setattr(source, "_send", lambda kind, request: sent.update(request))

    def receive():
        row = Source(tmp_path).request("GetCount", 0)["row"]
        row.update(
            request=dict(sent),
            requested_at=row["received_at"],
            sdk_release=V100_DRIVER_SDK_RELEASE,
        )
        return row

    monkeypatch.setattr(source, "_receive", receive)
    real_fsync = os.fsync
    failed = False

    def fail_first_file(fd):
        nonlocal failed
        if not failed and stat.S_ISREG(os.fstat(fd).st_mode):
            failed = True
            raise OSError("synthetic disk failure must not escape into observations")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_first_file)
    with pytest.raises(TdxError, match="^OSError$"):
        source.request("GetCount", 0)
    assert failed and source.requests == 1
    raw = next(tmp_path.glob("*.observation.json")).read_text()
    assert '"success":false' in raw
    assert "synthetic disk failure" not in raw


@pytest.mark.parametrize("present", [False, True])
def test_normal_asset_directory_uses_visible_existence_not_full_summary(
    monkeypatch, present
):
    from market_data_foundation.web.cpi_timeseries_host import TimeSeriesRuntime
    from market_data_foundation.web.package_catalog import (
        HistoryEvidence,
        PackageCatalog,
        PackageHistory,
    )
    from market_data_foundation.web.readonly_host import ReadonlyRuntime

    runtime = object.__new__(TimeSeriesRuntime)
    runtime.packages = SimpleNamespace(catalog=PackageCatalog())
    definition = next(
        c.definition_ref
        for c in runtime.packages.catalog.package("tdx").capabilities
        if c.capability_id == "daily_native"
    )
    monkeypatch.setattr(
        ReadonlyRuntime,
        "history",
        lambda *_: PackageHistory(
            history=[HistoryEvidence(definition_ref=definition, holding="unknown")]
        ),
    )
    cutoff = datetime(2026, 11, 12, 9, tzinfo=UTC)
    runtime.clock = lambda: cutoff
    calls = []

    def has_data(*, as_of):
        calls.append(as_of)
        return present

    # No summary method: opening the normal directory must not scan all facts.
    runtime.tdx_runtime = SimpleNamespace(store=SimpleNamespace(has_data=has_data))
    result = runtime.history("fixture", "tdx", None)
    assert calls == [cutoff]
    assert result.history[0].holding == ("present" if present else "absent")
    assert result.history[0].publication_readable is present


def test_bj_long_history_overlap_and_fresh_rerun_only_confirms(tmp_path):
    host, store, sources = jobs(tmp_path)
    command = dict(
        request_id=str(uuid4()), action="init", start="1990-01-01", end="2025-01-01"
    )
    host.submit(command, launch=False)
    first = host.run(command["request_id"])
    assert first["state"] == "COMPLETE"
    assert sources[0].offsets == [0, 799]
    assert len(store.oracle.current) == 1000
    assert first["steps"][0]["boundary"] == "SOURCE_EXHAUSTED_LISTING_UNKNOWN"
    assert first["provider_requests"] == 2
    second = dict(command, request_id=str(uuid4()))
    host.submit(second, launch=False)
    repeated = host.run(second["request_id"])
    assert repeated["state"] == "COMPLETE"
    assert repeated["steps"][0]["counts"]["new"] == 0
    assert repeated["steps"][0]["counts"]["unchanged"] == 1001
    assert store.oracle.corrections == []


class HistoryStore(Store):
    def __init__(self, *, count=1, delist="2020-01-07"):
        super().__init__()
        roster = self.universe()
        roster["details"].update(
            roster_kind="exchange_lifecycle", valid_through="2025-01-01"
        )
        roster["members"] = [
            dict(
                market=0,
                instrument=f"000{i:03}",
                name="退市样本",
                evidence=dict(listing_date="2020-01-02", delist_date=delist),
            )
            for i in range(1, count + 1)
        ]
        self.snapshots.append(roster)
        self.calendar = {date(2020, 1, day): day not in (4, 5) for day in range(1, 9)}
        self.published_days = set()
        self.suspensions = []

    def trading_calendar(self, *, start, end, as_of):
        return {
            day: opened for day, opened in self.calendar.items() if start <= day <= end
        }

    def daily_history_coverage(self, *, market, instrument, start, end, as_of):
        days = self.published_days | {
            date.fromisoformat(day)
            for m, code, _, day, _ in map(json.loads, self.oracle.current)
            if (m, code) == (market, instrument)
        }
        return {day for day in days if start <= day <= end}, self.suspensions


def submit_history(host, **options):
    command = dict(
        request_id=str(uuid4()), action="init", start="2020-01-01", end="2020-01-08"
    )
    host.submit(dict(command, **options), launch=False)
    return command["request_id"]


def test_retired_history_native_empty_marks_all_24_shards_reviewable(tmp_path):
    host, store, sources = jobs(tmp_path, HistoryStore(count=24), length=0)
    identity = submit_history(host)

    job = host.run(identity)
    assert job["state"] == "PARTIAL"
    assert host.detail_summary(identity)["complete_steps"] == 0
    assert sources[0].offsets == [0] * 24
    assert not store.oracle.current
    raw = json.loads(next(tmp_path.glob("*.json")).read_bytes())
    assert raw["source_projection"] == {"Count": 0, "List": None}
    assert base64.b64decode(raw["response_wire"])[16:] == b"\x00\x00"
    page = host.step_page(identity, limit=5, search="tdx_history_coverage_missing")
    assert (page["total"], page["next_offset"]) == (24, 5)
    for step in page["steps"]:
        assert step["state"] == "PARTIAL" and step["pending"] is None
        assert step["history_coverage"] == dict(
            start="2020-01-02",
            end="2020-01-06",
            expected_sessions=3,
            published_sessions=0,
            suspended_sessions=0,
            missing_sessions=3,
            first_missing="2020-01-02",
            last_missing="2020-01-06",
            unverified_calendar_days=0,
            source_boundary="SOURCE_EMPTY_NO_HISTORY_AVAILABLE",
        )


@pytest.mark.parametrize(
    ("scenario", "classification", "published", "suspended", "missing", "unverified"),
    [
        ("published", None, 3, 0, 0, 0),
        ("suspended", None, 0, 3, 0, 0),
        ("closed", None, 0, 0, 0, 0),
        ("calendar_missing", "tdx_history_calendar_insufficient", 0, 0, 0, 3),
        ("calendar_partial", "tdx_history_coverage_missing", 0, 0, 1, 2),
        ("future_suspension", "tdx_history_coverage_missing", 0, 0, 3, 0),
    ],
)
def test_retired_history_empty_uses_dated_local_evidence(
    tmp_path, scenario, classification, published, suspended, missing, unverified
):
    host, store, _ = jobs(tmp_path, HistoryStore(), length=0)
    if scenario == "published":
        store.published_days = {date(2020, 1, day) for day in (2, 3, 6)}
    elif scenario in {"suspended", "future_suspension"}:
        store.suspensions = [
            dict(
                start="2020-01-02",
                end="2020-01-06",
                available_at="9999-01-01T00:00:00+00:00"
                if scenario == "future_suspension"
                else "2020-01-02T00:00:00+00:00",
            )
        ]
    elif scenario == "closed":
        store.calendar.update({date(2020, 1, day): False for day in (2, 3, 6)})
    else:
        store.calendar.clear()
        if scenario == "calendar_partial":
            store.universe()["details"]["calendar"] = [
                dict(
                    market=0,
                    day="2020-01-06",
                    is_open=True,
                    available_at="2020-01-01T00:00:00+00:00",
                )
            ]
    job = host.run(submit_history(host))
    (step,) = job["steps"]
    assert (
        job["state"] == step["state"] == ("PARTIAL" if classification else "COMPLETE")
    )
    assert step.get("classification") == classification
    if not classification:
        assert step["boundary"] == "HISTORY_COVERED"
    evidence = step["history_coverage"]
    assert evidence["published_sessions"] == published
    assert evidence["suspended_sessions"] == suspended
    assert evidence["missing_sessions"] == missing
    assert evidence["unverified_calendar_days"] == unverified


@pytest.mark.parametrize(
    ("page_size", "boundary", "offsets", "unchanged"),
    [
        (3, "REQUESTED_WINDOW_REACHED", [0, 2], 6),
        (6, "SOURCE_EXHAUSTED_LISTING_UNKNOWN", [0], 4),
    ],
)
def test_history_gap_resumes_and_confirms_existing_rows(
    tmp_path, page_size, boundary, offsets, unchanged
):
    days = [date(2020, 1, day) for day in (1, 2, 6, 7, 8)]
    host, store, sources = jobs(
        tmp_path, HistoryStore(delist="2020-01-09"), days=days, page_size=page_size
    )
    identity = submit_history(host, start="2020-01-02")

    job = host.run(identity)
    assert job["state"] == "PARTIAL"
    (step,) = job["steps"]
    assert step["classification"] == "tdx_history_coverage_missing"
    assert step["history_coverage"]["first_missing"] == "2020-01-03"
    assert step["history_coverage"]["last_missing"] == "2020-01-03"
    assert step["boundary"] == boundary
    assert sources[0].offsets == offsets
    assert len(store.oracle.current) == 4

    days.insert(2, date(2020, 1, 3))
    rebuilt = DailyJobs(host.directory, store, host.source_factory, workers=1)
    rebuilt.resume(identity, launch=False)
    job = rebuilt.run(identity)
    assert job["state"] == "COMPLETE" and sources[1].offsets == offsets
    (step,) = job["steps"]
    assert "classification" not in step
    assert step["counts"]["new"] == 5 and step["counts"]["unchanged"] == unchanged
    assert step["history_coverage"]["published_sessions"] == 5
    assert len(store.oracle.current) == 5 and store.oracle.corrections == []


def test_history_terminal_coverage_read_failure_replays_retained_page(
    tmp_path, monkeypatch
):
    host, store, sources = jobs(
        tmp_path, HistoryStore(), days=[date(2020, 1, day) for day in (2, 3, 6)]
    )
    identity = submit_history(host)
    read = store.daily_history_coverage

    def unavailable(**_):
        raise TdxError("synthetic_coverage_read_failure")

    monkeypatch.setattr(store, "daily_history_coverage", unavailable)
    failed = host.run(identity)
    assert failed["state"] == "PARTIAL" and failed["steps"][0]["pending"]
    assert len(store.oracle.current) == 3
    monkeypatch.setattr(store, "daily_history_coverage", read)
    host.resume(identity, launch=False)
    completed = host.run(identity)
    assert completed["state"] == "COMPLETE" and sources[1].offsets == []
    assert completed["steps"][0]["counts"]["replays"] == 1


def test_empty_increment_retains_existing_completion_semantics(tmp_path):
    host, _, _ = jobs(tmp_path, HistoryStore(), length=0)
    job = host.run(submit_history(host, action="update"))
    assert job["state"] == "COMPLETE"
    (step,) = job["steps"]
    assert step["boundary"] == "SOURCE_EMPTY_NO_HISTORY_AVAILABLE"
    assert "history_coverage" not in step


@pytest.mark.parametrize("publication", ["2020-01-09", "9999-01-09"])
def test_init_uses_visible_exchange_window_and_suspension(
    tmp_path, monkeypatch, publication
):
    host, store, _ = jobs(tmp_path, HistoryStore(), length=0)
    store.published_days = {date(2020, 1, 2)}
    received = "2020-01-08T17:00:00+08:00"
    notice = dict(
        market=0,
        instrument="000001",
        available_at=received,
        evidence=dict(
            url="https://exchange.example/notice",
            path="not-present.txt",
            sha256="a" * 64,
            received_at=received,
        ),
    )
    path = tmp_path / "status.json"
    path.write_bytes(
        encoded(
            dict(
                format="mdf.stock.exchange.v1",
                available_at=publication + "T00:00:00+08:00",
                delisted=[dict(notice, delist_date="2020-01-06")],
                suspensions=[dict(notice, start="2020-01-02", end="2020-01-03")],
            )
        )
    )
    monkeypatch.setenv("MDF_TDX_STOCK_STATUS_FILE", str(path))
    monkeypatch.setenv(
        "MDF_TDX_STOCK_STATUS_SHA256", sha256(path.read_bytes()).hexdigest()
    )

    job = host.run(submit_history(host))
    (step,) = job["steps"]
    evidence = step["history_coverage"]
    if publication == "2020-01-09":
        assert job["state"] == "COMPLETE"
        assert evidence["end"] == "2020-01-05"
        assert evidence["expected_sessions"] == 2
        assert evidence["published_sessions"] == evidence["suspended_sessions"] == 1
        excluded = host.run(submit_history(host, start="2020-01-06"))
        assert excluded["state"] == "COMPLETE" and excluded["provider_requests"] == 0
        assert excluded["steps"][0]["boundary"] == "EXCLUDED_BY_EXCHANGE_LIFECYCLE"
    else:
        assert job["state"] == "PARTIAL"
        assert evidence["end"] == "2020-01-06" and evidence["missing_sessions"] == 2
    assert store.universe()["members"][0]["evidence"]["delist_date"] == "2020-01-07"


def test_init_of_active_roster_keeps_normal_collection(tmp_path, monkeypatch):
    host, store, _ = jobs(tmp_path, HistoryStore(delist=None), length=0)
    store.universe()["members"][0]["evidence"]["valid_through"] = "2025-01-01"

    def unexpected_read(**_):
        pytest.fail("active multi-year init attempted retired coverage")

    monkeypatch.setattr(store, "trading_calendar", unexpected_read)
    job = host.run(submit_history(host, start="1990-01-01"))
    assert job["state"] == "COMPLETE"
    assert job["steps"][0]["boundary"] == "SOURCE_EMPTY_NO_HISTORY_AVAILABLE"


def test_next_daily_update_inserts_and_revises_from_one_page(tmp_path):
    host, store, _ = jobs(tmp_path, length=6)

    def collect(day):
        identity = str(uuid4())
        host.submit(dict(request_id=identity, action="update", end=day), launch=False)
        result = host.run(identity)
        assert result["state"] == "COMPLETE"
        assert result["provider_requests"] == 1
        return result["steps"][0]["counts"]

    assert collect("2020-01-06")["new"] == 6
    host.source_factory = lambda _: Source(
        tmp_path, length=7, volumes={date(2020, 1, 6): 1}
    )
    counts = collect("2020-01-07")
    assert (counts["new"], counts["changed"], counts["unchanged"]) == (1, 1, 5)
    (correction,) = store.oracle.corrections
    assert json.loads(correction["key"])[3] == "2020-01-06"
    assert correction["old"]["values"][4] == 0
    assert correction["new"]["values"][4] == 1
    assert correction["old"]["changed_at"] < correction["new"]["changed_at"]


def test_daily_resume_only_requests_failed_instrument(tmp_path):
    store = Store()
    roster = store.universe()
    roster["members"].append(dict(market=2, instrument="920003", name="second"))
    store.snapshots.append(roster)
    calls = []

    class FailOnce(Source):
        def request(self, operation, market, code="", start=0, count=0):
            calls.append(code)
            if code == "920003" and calls.count(code) == 1:
                raise TdxError("timeout")
            return super().request(operation, market, code, start, count)

    host = DailyJobs(
        tmp_path / "jobs", store, lambda _: FailOnce(tmp_path, length=3), workers=1
    )
    identity = str(uuid4())
    host.submit(
        dict(request_id=identity, action="update", end="2020-01-03"), launch=False
    )
    assert host.run(identity)["state"] == "PARTIAL"
    assert sorted(calls) == ["920002", "920003"]
    calls_before_resume = len(calls)
    host.resume(identity, launch=False)
    assert host.run(identity)["state"] == "COMPLETE"
    assert calls[calls_before_resume:] == ["920003"]


def test_commit_unknown_cold_resume_uses_original_page_without_refetch(tmp_path):
    host, store, sources = jobs(tmp_path)
    store.fail_after_commit = True
    command = dict(
        request_id=str(uuid4()), action="init", start="1990-01-01", end="2025-01-01"
    )
    host.submit(command, launch=False)
    failed = host.run(command["request_id"])
    pending = failed["steps"][0]["pending"]
    assert failed["state"] == "PARTIAL" and pending
    assert len(store.oracle.current) == 800
    rebuilt = DailyJobs(host.directory, store, host.source_factory, workers=1)
    queued = rebuilt.resume(command["request_id"], launch=False)
    assert queued["finished_at"] is None
    assert queued["last_attempt_finished_at"] == failed["finished_at"]
    assert queued["resumed_at"] >= failed["finished_at"]
    completed = rebuilt.run(command["request_id"])
    assert completed["state"] == "COMPLETE"
    assert sources[1].offsets == [799]
    assert completed["steps"][0]["counts"]["replays"] == 1
    assert len(store.oracle.current) == 1000
    assert completed["steps"][0]["pending"] is None


def test_terminal_single_overlap_is_source_exhaustion_not_no_progress(tmp_path):
    host, store, sources = jobs(tmp_path, length=1599)
    command = dict(
        request_id=str(uuid4()), action="init", start="1990-01-01", end="2025-01-01"
    )
    host.submit(command, launch=False)
    result = host.run(command["request_id"])
    assert result["state"] == "COMPLETE"
    assert sources[0].offsets == [0, 799, 1598]
    assert len(store.oracle.current) == 1599


def test_resume_old_increment_excludes_proven_retired_member_without_refetch(tmp_path):
    host, store, sources = jobs(tmp_path, fail=True)
    command = dict(
        request_id=str(uuid4()), action="update", start="2024-12-01", end="2025-01-01"
    )
    host.submit(command, launch=False)
    failed = host.run(command["request_id"])
    assert failed["state"] == "PARTIAL"
    assert failed["steps"][0]["pending"] is None
    snapshot = store.universe()
    snapshot["members"][0]["evidence"] = dict(
        listing_date="2020-01-01", delist_date="2024-11-30", valid_through="2025-01-01"
    )
    store.snapshots.append(snapshot)
    host.resume(command["request_id"], launch=False)
    completed = host.run(command["request_id"])
    assert completed["state"] == "COMPLETE"
    assert completed["steps"][0]["boundary"] == "EXCLUDED_BY_EXCHANGE_LIFECYCLE"
    assert sources[1].offsets == []


def test_targeted_large_roster_uses_declared_body_budget(tmp_path):
    runtime = DailyRuntime(
        TdxOptions(tmp_path, Path("/unused"), "unused", True),
        Store(),
        lambda _: Source(tmp_path),
    )
    runtime.jobs.launch = lambda _: None
    app = FastAPI()
    app.include_router(tdx_router(runtime))
    command = dict(
        request_id=str(uuid4()),
        action="init",
        end="2025-01-01",
        instruments=[f"0:{i:06}" for i in range(339)],
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        response = client.post(
            PREFIX + "/jobs", json=command, headers={"Origin": ORIGIN}
        )
    assert response.status_code == 202
    assert len(response.json()["command"]["instruments"]) == 339


def test_duplicate_page_stops_and_preserves_durable_progress(tmp_path):
    host, store, _ = jobs(tmp_path, repeated=True)
    command = dict(
        request_id=str(uuid4()), action="init", start="1990-01-01", end="2025-01-01"
    )
    host.submit(command, launch=False)
    result = host.run(command["request_id"])
    assert result["state"] == "PARTIAL"
    assert result["steps"][0]["pending"] is not None
    assert len(store.oracle.current) == 800


def test_retained_tamper_rejected_before_write(tmp_path):
    source = Source(tmp_path)
    outcome = source.request("GetKline", 2, "920002", 0, 32)
    pending = dict(
        path=outcome["path"],
        sha256=outcome["sha256"],
        admitted_at=datetime.now(UTC).isoformat(),
        batch_id="test",
        start="1990-01-01",
        end="2025-01-01",
    )
    assert len(batch_from_pending(pending).bars) == 32
    Path(outcome["path"]).write_bytes(b"{}")
    with pytest.raises(ContractError, match="tdx_retained_digest"):
        batch_from_pending(pending)
    row = outcome["row"]
    wire = bytearray(base64.b64decode(row["response_wire"]))
    wire[5] ^= 1
    row["response_wire"] = base64.b64encode(wire).decode()
    with pytest.raises(ContractError):
        verify_wire(row)


def test_native_bj_zero_volume_does_not_prove_suspension_or_historical_membership():
    store = Store()
    snapshot = store.universe()
    snapshot["details"]["markets"] = [dict(market=2, state="COMPLETE")]
    store.snapshots.append(snapshot)
    result = coverage(store, date(2025, 1, 1))
    assert result["complete"] is False
    assert result["markets"][2]["roster_count"] == 1
    assert result["markets"][2]["unknown"] == 1
    assert result["markets"][2]["confirmed_suspended"] == 0
    assert result["markets"][0]["roster_count"] is None
    assert result["markets"][2]["expected_trading_count"] is None


def test_intraday_day_is_never_admitted_as_after_close():
    assert latest_day(datetime(2026, 11, 12, 7, 4, tzinfo=UTC)) == date(2026, 11, 11)
    assert latest_day(datetime(2026, 11, 12, 7, 5, tzinfo=UTC)) == date(2026, 11, 12)
    with pytest.raises(ContractError):
        validate(dict(request_id=str(uuid4()), action="init", end="2099-01-01"))
    with pytest.raises(ContractError):
        validate(dict(request_id=str(uuid4()), action="init", markets=[True]))
    with pytest.raises(ContractError):
        GoDailySource("unused", "unused", Path("/unused"))


def test_local_query_and_help_no_source_effects_and_strict_parameters(tmp_path):
    store = Store()

    def forbidden(_):
        raise AssertionError("local query created a source")

    runtime = DailyRuntime(
        TdxOptions(tmp_path, Path("/unused"), "unused"), store, forbidden
    )
    app = FastAPI()
    app.include_router(tdx_router(runtime))
    with TestClient(app) as client:
        assert (
            client.get(PREFIX + "/query?day=2025-01-01").json()["provider_requests"]
            == 0
        )
        fallback = client.get(PREFIX + "/query?day=2025-01-01&local_only=false")
        assert fallback.status_code == 200
        assert fallback.json()["provider_requests"] == 0
        assert (
            client.get(PREFIX + "/query?day=2025-01-01&local_only=invalid").status_code
            == 400
        )
        assert (
            client.get(PREFIX + "/query?day=2025-01-01&day=2025-01-02").status_code
            == 400
        )
        assert client.get(PREFIX + "/query?day=2025-01-01&basis=qfq").status_code == 400
        help = client.get(PREFIX + "/help").json()
        assert help["markets"]["2"] == "BJ"
        assert client.get(help["examples"]["cross_section"]).status_code == 200
        assert (
            client.post(
                PREFIX + "/jobs", json=dict(request_id=str(uuid4()), action="init")
            ).status_code
            == 403
        )


def test_strategy_actual_executor_dispatches_slot_and_pause_stops_new_jobs(tmp_path):
    runtime = DailyRuntime(
        TdxOptions(tmp_path, Path("/unused"), "unused", True),
        Store(),
        lambda _: Source(tmp_path),
    )
    launched = []
    runtime.jobs.launch = lambda identity: launched.append(identity)
    at = datetime(2026, 1, 5, 8, tzinfo=UTC)
    runtime.strategy.set(True)
    runtime.strategy.tick(at)
    assert not launched
    assert runtime.strategy.read()["calendar_state"] == "UNKNOWN"
    snapshot = runtime.store.universe()
    snapshot["details"]["calendar"] = [
        dict(
            market=m,
            day="2026-01-05",
            is_open=True,
            available_at="2026-01-01T00:00:00+00:00",
        )
        for m in range(3)
    ]
    runtime.store.snapshots.append(snapshot)
    runtime.strategy.tick(at)
    assert len(launched) == 1
    assert runtime.jobs.read(launched[0])["origin"] == "periodic"
    path = runtime.jobs.path(launched[0])
    record = json.loads(path.read_text())
    record.pop("origin")
    path.write_text(json.dumps(record))
    app = FastAPI()
    app.include_router(tdx_router(runtime))
    with TestClient(app) as client:
        assert client.get(PREFIX + "/jobs").json()["jobs"][0]["origin"] == "periodic"
        assert (
            client.get(PREFIX + "/jobs/" + launched[0]).json()["origin"] == "periodic"
        )
    snapshot["details"]["calendar"][0]["is_open"] = False
    runtime.strategy.tick(at)
    assert runtime.strategy.read()["calendar_state"] == "CLOSED"
    runtime.strategy.tick(at)
    assert len(launched) == 1
    runtime.strategy.set(False)
    runtime.strategy.tick(at + timedelta(days=1))
    assert len(launched) == 1


def test_dev_hosts_share_jobs_but_have_independent_strategy_switches(tmp_path):
    first = DailyRuntime(
        TdxOptions(tmp_path, Path("/unused"), "unused", True),
        Store(),
        lambda _: Source(tmp_path),
    )
    second = DailyRuntime(
        TdxOptions(
            tmp_path,
            Path("/unused"),
            "unused",
            True,
            origin="http://192.168.10.20:18767",
        ),
        Store(),
        lambda _: Source(tmp_path),
    )
    first.strategy.set(True)
    second.strategy.set(False)
    assert first.strategy.read()["enabled"] is True
    assert second.strategy.read()["enabled"] is False
    assert first.jobs.directory == second.jobs.directory


def test_write_origin_and_job_id_replay_conflict(tmp_path):
    runtime = DailyRuntime(
        TdxOptions(tmp_path, Path("/unused"), "unused", True),
        Store(),
        lambda _: Source(tmp_path),
    )
    runtime.jobs.launch = lambda _: None
    app = FastAPI()
    app.include_router(tdx_router(runtime))
    command = dict(request_id=str(uuid4()), action="init", end="2025-01-01")
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        assert client.post(PREFIX + "/jobs", json=command).status_code == 403
        first = client.post(PREFIX + "/jobs", json=command, headers={"Origin": ORIGIN})
        assert first.status_code == 202
        assert first.json()["origin"] == "manual"
        assert client.get(PREFIX + "/jobs").json()["jobs"][0]["origin"] == "manual"
        assert (
            client.post(
                PREFIX + "/jobs", json=command, headers={"Origin": ORIGIN}
            ).json()["request_id"]
            == command["request_id"]
        )
        assert (
            client.post(
                PREFIX + "/jobs",
                json=dict(command, end="2024-01-01"),
                headers={"Origin": ORIGIN},
            ).status_code
            == 400
        )


def test_summary_reuses_terminal_legacy_journal_and_refreshes_after_save(
    tmp_path, monkeypatch
):
    jobs = DailyJobs(tmp_path, None, None)
    identity = str(uuid4())
    step = dict(market=1, instrument="600519", state="COMPLETE")
    record = dict(
        request_id=identity,
        command={"action": "init"},
        created_at="t",
        state="COMPLETE",
        steps=[step],
    )
    jobs.save(record, step=step)
    path = jobs.path(identity)
    legacy = json.loads(path.read_bytes())
    legacy.pop("completed_step_count")
    path.write_text(json.dumps(legacy))
    reads = []
    original_read = jobs.read

    def counted(key):
        reads.append(key)
        return original_read(key)

    monkeypatch.setattr(jobs, "read", counted)
    first = jobs.summaries()
    assert first == jobs.summaries() and reads == [identity]
    assert first[0]["step_count"] == first[0]["complete_steps"] == 1
    step["state"] = "FAILED"
    record["state"] = "PARTIAL"
    jobs.save(record, step=step)
    assert jobs.summaries()[0]["complete_steps"] == 0
    assert reads == [identity]
    assert "completed_step_count" not in original_read(identity)


def strategy_store():
    store = Store()
    store.strategy_calendar = lambda **_: [
        dict(
            market=m,
            day="2026-01-05",
            is_open=True,
            available_at="2026-01-01T00:00:00+00:00",
        )
        for m in range(3)
    ]
    store.universe = lambda **_: pytest.fail("scheduler must not load membership")
    return store


@pytest.mark.parametrize("state", ["QUEUED", "RUNNING"])
@pytest.mark.parametrize("legacy", [False, True])
def test_periodic_roster_recovers_only_after_writer_exit(tmp_path, state, legacy):
    jobs = DailyJobs(tmp_path, strategy_store(), lambda _: pytest.fail("no provider"))
    launched = []
    jobs.launch = launched.append
    strategy = DailyStrategy(jobs)
    strategy.set(True)
    close = datetime(2026, 1, 5, 7, 35, tzinfo=UTC)
    strategy.tick(close - timedelta(hours=1))
    identity = strategy_slot_id("2026-01-05", "universe")
    path = jobs.path(identity)
    atomic(path, dict(json.loads(path.read_bytes()), state=state))
    original = path.read_bytes()
    lock = path.with_suffix(".lock")
    with lock.open("a") if legacy else jobs.lock(identity) as stream:
        if legacy:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        strategy.tick(close)
        assert launched == [identity] and path.read_bytes() == original
        assert strategy.read()["blocked"] is None
    # A passive GET still cannot rule out a legacy flock-only executor.
    assert jobs.summary(identity)["execution_state"] == "UNKNOWN"
    assert path.read_bytes() == original
    for _ in range(2):
        DailyStrategy(jobs).tick(close)
    assert launched == [identity, identity]
    assert json.loads(path.read_bytes())["resume_count"] == 1


@pytest.mark.parametrize("action", ["universe", "update"])
def test_previous_periodic_slot_waits_for_writer_then_advances(tmp_path, action):
    store = strategy_store()
    calendar = store.strategy_calendar()
    store.strategy_calendar = lambda **_: [
        dict(c, day=f"2026-01-{day:02}") for c in calendar for day in (5, 6)
    ]
    jobs = DailyJobs(tmp_path, store, lambda _: pytest.fail("no provider"))
    launched = []
    jobs.launch = launched.append
    strategy = DailyStrategy(jobs)
    strategy.set(True)
    old = "2026-01-05"
    close = datetime(2026, 1, 5, 7, 35, tzinfo=UTC)
    strategy.tick(close)
    identity = strategy_slot_id(old, action)
    if action == "update":
        roster = jobs.path(launched[-1])
        atomic(
            roster,
            dict(
                json.loads(roster.read_bytes()),
                state="COMPLETE",
                snapshot_id=uuid4().hex,
                steps=[dict(market=m, state="COMPLETE") for m in range(3)],
            ),
        )
        strategy.tick(close)
    path = jobs.path(identity)
    atomic(path, dict(json.loads(path.read_bytes()), state="RUNNING"))
    saved = path.read_bytes()
    cursor = tmp_path / "strategy-cursor.state"
    tomorrow = close + timedelta(days=1)
    with jobs.lock(identity):
        strategy.tick(tomorrow)
        assert json.loads(cursor.read_bytes())["day"] == old
        assert launched[-1] == identity
    for _ in range(2):
        DailyStrategy(jobs).tick(tomorrow)
    assert launched[-1] == strategy_slot_id("2026-01-06", "universe")
    assert path.read_bytes() == saved


def test_periodic_rechecks_under_lock_and_defers_if_unavailable(tmp_path, monkeypatch):
    jobs = DailyJobs(tmp_path, strategy_store(), lambda _: pytest.fail("no provider"))
    launched = []
    jobs.launch = launched.append
    strategy = DailyStrategy(jobs)
    strategy.set(True)
    close = datetime(2026, 1, 5, 7, 35, tzinfo=UTC)
    strategy.tick(close - timedelta(hours=1))
    identity = launched[0]
    original = jobs.path(identity).read_bytes()

    def unavailable(_):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "lock", unavailable)
        strategy.tick(close)
        assert launched == [identity]
        assert jobs.path(identity).read_bytes() == original

    # The previous writer finishes after the summary, before arbitration.
    summary = jobs.summary

    def finish_after_read(job_id):
        stale = summary(job_id)
        with jobs.lock(job_id):
            atomic(jobs.path(job_id), dict(json.loads(original), state="COMPLETE"))
        return stale

    monkeypatch.setattr(jobs, "summary", finish_after_read)
    assert (
        strategy._slot_summary("2026-01-05", "universe", arbitrate=True)["state"]
        == "COMPLETE"
    )


@pytest.mark.parametrize("partial_again", [False, True])
def test_strategy_resumes_saved_roster_once_across_instances(tmp_path, partial_again):
    store = strategy_store()
    launched = []

    def worker():
        jobs = DailyJobs(tmp_path, store, lambda _: pytest.fail("unexpected provider"))
        jobs.launch = launched.append
        return DailyStrategy(jobs)

    strategy = worker()
    strategy.set(True)
    strategy.tick(datetime(2026, 1, 5, 1, tzinfo=UTC))
    roster = strategy_slot_id("2026-01-05", "universe")
    assert launched == [roster]
    jobs = strategy.jobs
    jobs.save(dict(jobs.read(roster), state="PARTIAL"))
    close = datetime(2026, 1, 5, 7, 35, tzinfo=UTC)
    strategy.tick(close - timedelta(seconds=1))
    assert launched == [roster]
    strategy.tick(close)  # Real resume, only the background launch is stubbed.
    queued = json.loads(jobs.path(roster).read_bytes())
    assert queued["state"] == "QUEUED" and queued["resume_count"] == 1
    assert launched == [roster, roster]
    if partial_again:
        jobs.save(dict(queued, state="PARTIAL"))

    fresh = worker()
    for current in (strategy, DailyStrategy(jobs), fresh):
        current.tick(close + timedelta(seconds=30))
    assert launched == [roster, roster]
    assert fresh.jobs.read(roster)["resume_count"] == 1

    completed = dict(
        fresh.jobs.read(roster),
        state="COMPLETE",
        snapshot_id=uuid4().hex,
        steps=[dict(market=m, state="COMPLETE") for m in range(3)],
    )
    fresh.jobs.save(completed)
    update = strategy_slot_id("2026-01-05", "update")
    for current in (fresh, strategy, worker()):
        current.tick(close + timedelta(minutes=1))
    assert launched == [roster, roster, update]
    assert (
        jobs.read(update)["roster_binding"]["snapshot_id"] == completed["snapshot_id"]
    )
    jobs.save(dict(jobs.read(update), state="COMPLETE"))
    worker().tick(close + timedelta(minutes=2))
    assert launched == [roster, roster, update]


def test_strategy_single_1535_update_with_overlap_and_restart(tmp_path, monkeypatch):
    store = strategy_store()
    jobs = DailyJobs(tmp_path, store, lambda _: None)
    launched = []
    jobs.launch = launched.append
    monkeypatch.setattr(
        jobs, "read", lambda _: pytest.fail("scheduler must not read shards")
    )
    strategy = DailyStrategy(jobs)
    strategy.set(True)
    early = datetime(2026, 1, 5, 0, 59, 59, tzinfo=UTC)
    strategy.tick(early)
    assert launched == []

    def complete(identity):
        record = json.loads(jobs.path(identity).read_bytes())
        record["state"] = "COMPLETE"
        count = 3 if record["command"]["action"] == "universe" else 1
        record["step_refs"] = [f"must-not-be-opened-{i}" for i in range(count)]
        record["completed_step_count"] = count
        if record["command"]["action"] == "universe":
            record["snapshot_id"] = uuid4().hex
        record.pop("steps", None)
        atomic(jobs.path(identity), record)

    strategy.tick(early + timedelta(seconds=1))
    universe = strategy_slot_id("2026-01-05", "universe")
    assert launched == [universe]
    # At the close, resume the original partially completed directory once.
    failed = json.loads(jobs.path(universe).read_bytes())
    failed["state"] = "PARTIAL"
    atomic(jobs.path(universe), failed)
    resumes = []

    def resume(identity):
        resumes.append(identity)
        failed["resume_count"] = 1
        # Only the inode distinguishes these equal-size, equal-mtime headers.
        path = jobs.path(identity)
        before = path.stat()
        atomic(path, failed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        assert after.st_ino != before.st_ino
        assert after.st_size == before.st_size
        assert after.st_mtime_ns == before.st_mtime_ns

    monkeypatch.setattr(jobs, "resume", resume)
    strategy.tick(datetime(2026, 1, 5, 7, 34, 59, tzinfo=UTC))
    assert resumes == []
    strategy.tick(datetime(2026, 1, 5, 7, 35, tzinfo=UTC))
    strategy.tick(datetime(2026, 1, 5, 7, 35, 30, tzinfo=UTC))
    assert resumes == [universe] and launched == [universe]
    complete(universe)
    DailyStrategy(jobs).tick(datetime(2026, 1, 5, 7, 35, 45, tzinfo=UTC))
    first = strategy_slot_id("2026-01-05", "update")
    assert launched[-1] == first
    command = json.loads(jobs.path(first).read_bytes())["command"]
    assert command["start"] == "2025-12-22"
    strategy.tick(datetime(2026, 1, 5, 8, tzinfo=UTC))
    assert launched == [universe, first]  # first run still unfinished
    complete(first)
    restarted = DailyStrategy(jobs)
    assert command["end"] == "2026-01-05"
    for at in (
        datetime(2026, 1, 5, 8, tzinfo=UTC),
        datetime(2026, 1, 6, 0, tzinfo=UTC),
        datetime(2026, 1, 10, 8, tzinfo=UTC),
    ):
        restarted.tick(at)
    assert launched == [universe, first]
    assert not jobs.path(strategy_slot_id("2026-01-05", "review")).exists()
    # The persisted Jan 5 run is terminal. After two missed open days start
    # the next evidenced day, and a failed Jan 6 must not starve Jan 7.
    calendar = store.strategy_calendar(as_of=early)
    store.strategy_calendar = lambda **_: [
        dict(c, day=f"2026-01-{d:02}") for c in calendar for d in (5, 6, 7)
    ]
    late = datetime(2026, 1, 7, 9, tzinfo=UTC)
    restarted.tick(late)
    jan6 = strategy_slot_id("2026-01-06", "universe")
    assert launched[-1] == jan6
    header = json.loads(jobs.path(jan6).read_bytes())
    header["state"] = "PARTIAL"
    atomic(jobs.path(jan6), header)
    restarted.tick(late)
    restarted.tick(late)
    assert launched[-1] == strategy_slot_id("2026-01-07", "universe")
    assert json.loads(jobs.path(jan6).read_bytes())["state"] == "PARTIAL"


def test_retired_without_listing_day_never_completes_on_empty_page(tmp_path):
    host, store, _ = jobs(tmp_path, HistoryStore(), length=0)
    store.universe()["members"][0]["evidence"].pop("listing_date")
    job = host.run(submit_history(host))
    assert job["state"] == "PARTIAL"
    assert job["steps"][0]["classification"] == "tdx_history_lifecycle_insufficient"


def test_retired_init_only_publishes_inside_listing_window(tmp_path):
    host, store, _ = jobs(
        tmp_path, HistoryStore(), days=[date(2020, 1, d) for d in (1, 2, 3, 6, 7, 8)]
    )
    job = host.run(submit_history(host))
    assert job["state"] == "COMPLETE"
    assert len(store.oracle.current) == 3
    assert (job["steps"][0]["first"], job["steps"][0]["last"]) == (
        "2020-01-02",
        "2020-01-06",
    )
