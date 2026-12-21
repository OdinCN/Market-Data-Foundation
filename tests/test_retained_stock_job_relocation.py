"""Old receipts survive path relocation; status GET never owns executor locks."""

import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.historical.tdx_p0_jobs import DailyJobs
from market_data_foundation.runtime.retained_artifacts import ArtifactMismatch
from market_data_foundation.web.tdx_daily_api import (
    DailyRuntime,
    TdxOptions,
    tdx_router,
)
from tests.test_tdx_job_reads import assert_idle_observation, journal
from tests.test_tdx_p0 import Store, jobs


def test_get_existing_number_observes_without_creating_or_changing(
    tmp_path, monkeypatch
):
    host, identity, _ = journal(tmp_path, 2)
    record_path = host.path(identity)
    lock = record_path.with_suffix(".lock")
    raw = json.loads(record_path.read_bytes())
    raw["state"] = "RUNNING"
    record_path.write_text(json.dumps(raw))
    runtime = DailyRuntime(
        TdxOptions(tmp_path / "runtime", Path("/unused"), "unused", True),
        Store(),
        lambda _: pytest.fail("GET must not construct a source"),
    )
    runtime.jobs = host
    app = FastAPI()
    app.include_router(tdx_router(runtime))
    url = "/api/r5/tdx/daily/jobs/" + identity

    def names():
        return sorted(p.relative_to(host.directory) for p in host.directory.rglob("*"))

    with TestClient(app) as client:
        before = names(), record_path.read_bytes(), record_path.stat().st_mtime_ns
        for suffix in ("", "?view=summary"):
            result = client.get(url + suffix).json()
            assert result["state"] == "RUNNING"
            assert result["execution_state"] == "UNKNOWN"
            assert result["lock_observation"] == "missing"
            assert result["recoverable"] is None
        assert before == (
            names(),
            record_path.read_bytes(),
            record_path.stat().st_mtime_ns,
        )
        with host.lock(identity):
            held = client.get(url).json()
            assert (held["state"], held["lock_observation"]) == (
                "RUNNING",
                "exclusive_held",
            )
        lock_before = lock.read_bytes(), lock.stat().st_mtime_ns
        assert_idle_observation(client.get(url).json(), "RUNNING")
        original = Path.open

        def deny(path, *args, **kwargs):
            if path == lock:
                raise PermissionError("controlled read denial")
            return original(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", deny)
            denied = client.get(url + "?view=summary").json()
            assert denied["execution_state"] == "UNKNOWN"
            assert denied["lock_observation"] == "permission_denied"
        assert lock_before == (lock.read_bytes(), lock.stat().st_mtime_ns)
        lock.unlink()
        raw["state"] = "COMPLETE"
        record_path.write_text(json.dumps(raw))
        before = names(), record_path.read_bytes(), record_path.stat().st_mtime_ns
        terminal = client.get(url).json()
        assert terminal["state"] == "COMPLETE" and "lock_observation" not in terminal
        assert before == (
            names(),
            record_path.read_bytes(),
            record_path.stat().st_mtime_ns,
        )


@pytest.mark.parametrize("damage", ["none", "missing", "changed"])
def test_old_number_cold_resume_uses_one_verified_relocated_page(
    tmp_path, monkeypatch, damage
):
    old = tmp_path / "old"
    old.mkdir()
    host, store, sources = jobs(old, length=5)
    command = dict(
        request_id=str(uuid4()), action="init", start="1990-01-01", end="2025-01-01"
    )
    identity = command["request_id"]
    store.fail_after_commit = True
    host.submit(command, launch=False)
    failed = host.run(identity)
    assert failed["state"] == "PARTIAL" and len(sources) == 1
    pending = failed["steps"][0]["pending"]
    old_path = Path(pending["path"])
    rel = old_path.relative_to(old).as_posix()
    new = tmp_path / "new"
    old.rename(new)
    assert not old_path.exists()
    manifest = tmp_path / "mapping.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "previous_root": str(old),
                "members": {rel: pending["sha256"]},
            }
        )
    )
    monkeypatch.setenv("MDF_ARTIFACT_ROOT", str(new))
    monkeypatch.setenv("MDF_ARTIFACT_MANIFEST", str(manifest))
    manifest_sha = sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setenv("MDF_ARTIFACT_MANIFEST_SHA256", manifest_sha)
    rebuilt = DailyJobs(new / "jobs", store, host.source_factory, workers=1)
    if damage != "none":
        record = rebuilt.read(identity, inspect_lock=False)
        record["steps"][0]["classification"] = "tdx_page_no_progress"
        rebuilt.save(record, record["steps"][0])
        if damage == "missing":
            (new / rel).unlink()
        else:
            (new / rel).write_bytes(b"{}")
        saved = {p: p.read_bytes() for p in rebuilt.directory.rglob("*.json")}
        with pytest.raises((FileNotFoundError, ArtifactMismatch)):
            rebuilt.resume(identity, launch=False)
        assert saved == {p: p.read_bytes() for p in rebuilt.directory.rglob("*.json")}
        assert len(sources) == 1 and len(store.oracle.current) == 5
        return
    assert rebuilt.resume(identity, launch=False)["state"] == "QUEUED"
    completed = rebuilt.run(identity)
    assert completed["state"] == "COMPLETE" and completed["request_id"] == identity
    assert completed["steps"][0]["counts"]["replays"] == 1
    assert sources[1].requests == 0 and len(store.oracle.current) == 5
    assert rebuilt.submit(command, launch=False)["state"] == "COMPLETE"
    assert rebuilt.resume(identity, launch=False)["state"] == "COMPLETE"
    assert len(sources) == 2


@pytest.mark.parametrize("style", ["ofd", "old_flock"])
def test_external_executor_observation_has_no_journal_or_lock_effect(tmp_path, style):
    import subprocess
    import sys

    host, identity, _ = journal(tmp_path, 2)
    path = host.path(identity)
    lock = path.with_suffix(".lock")
    item = json.loads(path.read_bytes())
    item["state"] = "RUNNING"
    path.write_text(json.dumps(item))
    worker = """
import fcntl
import sys
from pathlib import Path
from market_data_foundation.historical.tdx_p0_jobs import record_lock

with Path(sys.argv[1]).open("a") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    if sys.argv[2] == "ofd":
        record_lock(stream, observe=False)
    print("ready", flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", worker, str(lock), style],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout.readline().strip() == "ready"

            def evidence(p):
                return p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()

            before = evidence(path), evidence(lock)
            observed = host.read(identity)
            if style == "ofd":
                assert observed.get("lock_observation") == "exclusive_held"
            else:
                assert observed["lock_observation"] == "existing_unverified"
                assert observed["recoverable"] is None
            assert observed["state"] == "RUNNING"
            assert before == (evidence(path), evidence(lock))
        finally:
            process.stdin.write("done\n")
            process.stdin.flush()
            assert process.wait(timeout=8) == 0


def test_unavailable_observer_does_not_block_original_executor(tmp_path, monkeypatch):
    import fcntl

    host, identity, _ = journal(tmp_path, 1)
    path = host.path(identity)
    header = json.loads(path.read_bytes())
    header["state"] = "QUEUED"
    path.write_text(json.dumps(header))

    def unsupported(*args):
        raise OSError("controlled unsupported OFD command")

    monkeypatch.setattr(fcntl, "fcntl", unsupported)
    with host.lock(identity):
        result = host.read(identity)
        assert result["lock_observation"] == "observation_unavailable"
        assert result["execution_state"] == "UNKNOWN" and result["recoverable"] is None
