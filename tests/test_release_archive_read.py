"""Offline, non-service tests of explicit release archive scope and immutable reads."""

import hashlib
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.release.archive_jobs import ArchiveStockJobs
from market_data_foundation.release.archive_read import ArchiveDatabase, ArchiveFiles
from market_data_foundation.web.tdx_daily_api import tdx_router


def profile():
    return dict(
        version=1,
        database="archive_test",
        database_oid=12345,
        role="archive_reader",
        schema="mdf_p3_canonical_kernel_r1_archive",
        schema_oid=23456,
        schema_owner="producer",
        port=55234,
        jobs="jobs",
        index_daily=None,
        official_series=None,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"role": "producer"},
        {"database": "postgres"},
        {"schema": "public"},
        {"port": 18768},
        {"schema_oid": True},
        {"port": 54321.5},
        {"database": "wrong/name"},
        {"schema_owner": "UPPER"},
        {"extra": True},
    ],
)
def test_bad_profile_never_connects(tmp_path, change):
    with pytest.raises(ValueError):
        ArchiveDatabase(profile() | change, tmp_path)


@pytest.mark.parametrize("fault", [None, "schema", "writer", "missing"])
def test_server_identity_and_close(tmp_path, monkeypatch, fault):
    from market_data_foundation.release import archive_read

    options = profile()
    socket = tmp_path / "pg-socket"
    socket.mkdir()
    (socket / ".s.PGSQL.55234").touch()
    # This is a unit double only; it cannot reach any PG endpoint.
    monkeypatch.setattr(archive_read.stat, "S_ISSOCK", lambda mode: True)
    row = (
        [
            options[k]
            for k in (
                "role",
                "role",
                "database",
                "database_oid",
                "schema_oid",
                "schema_owner",
            )
        ]
        + ["on"]
        + [True] * 10
    )
    if fault == "schema":
        row[4] += 1
    if fault == "writer":
        row[-2] = False

    class Session:
        closed = False

        def execute(self, statement, args):
            assert args == (options["schema"],)
            assert "current_user" in statement
            assert "has_any_column_privilege" in statement
            return self

        def fetchone(self):
            return None if fault == "missing" else tuple(row)

        def close(self):
            self.closed = True

    session = Session()

    def connect(**kwargs):
        assert kwargs["host"] == str(socket) and kwargs["passfile"] == "/dev/null"
        assert kwargs["dbname"] == options["database"]
        assert kwargs["user"] == options["role"]
        assert "default_transaction_read_only=on" in kwargs["options"]
        return session

    monkeypatch.setattr(archive_read.psycopg, "connect", connect)
    db = ArchiveDatabase(options, tmp_path)
    if fault:
        with pytest.raises(ValueError):
            db.connect()
        assert session.closed
    else:
        assert db.connect() is session


def test_file_identity_and_existing_stock_get(tmp_path, monkeypatch):
    identity = "1f907020-1cda-462a-b06b-f86227f8d35d"
    wrong = "2f907020-1cda-462a-b06b-f86227f8d35d"
    spec = {"version": 1, "previous_root": None, "members": {}}
    root = tmp_path / "artifacts"
    root.mkdir()
    ref = f"jobs/{identity}.json"
    command = dict(request_id=identity, action="update", end="2025-01-01")
    record = dict(
        request_id=identity,
        command=command,
        resume_count=1,
        created_at="2025-01-01T12:00:00+00:00",
        state="COMPLETE",
        step_refs=["0-000001"],
        completed_step_count=1,
    )
    row = dict(market=0, instrument="000001", state="COMPLETE", checkpoint=7)
    shard = f"jobs/{identity}/0-000001.json"
    for key, obj in [(ref, record), (shard, row)]:
        dest = root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(obj).encode()
        dest.write_bytes(raw)
        spec["members"][key] = hashlib.sha256(raw).hexdigest()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(spec))
    monkeypatch.setenv("MDF_ARTIFACT_ROOT", str(root))
    monkeypatch.setenv("MDF_ARTIFACT_MANIFEST", str(manifest))
    monkeypatch.setenv(
        "MDF_ARTIFACT_MANIFEST_SHA256",
        hashlib.sha256(manifest.read_bytes()).hexdigest(),
    )
    bound = ArchiveFiles(tmp_path)
    jobs = ArchiveStockJobs(bound, "jobs")
    app = FastAPI()
    app.include_router(tdx_router(archive_stock_jobs=jobs, readonly_profile=True))
    with TestClient(app) as client:
        route = "/api/r5/tdx/daily/jobs/"
        raw = client.get(route + identity).json()
        assert raw["steps"] == [row] and raw["resume_count"] == 1
        summary = client.get(route + identity + "?view=summary").json()
        assert summary["complete_steps"] == 1
        assert client.get(route + identity + "?view=steps").json()["steps"] == [row]
        assert client.get(route + wrong).status_code == 404
        assert client.post(route.rstrip("/"), json={}).status_code != 202
        (root / shard).write_text("{}")
        assert client.get(route + identity).status_code != 200
    assert not (root / "jobs" / (identity + ".lock")).exists()
    for key in ("absent", "/outside", "../x", "."):
        with pytest.raises(ValueError):
            bound.bytes(key)
    (root / shard).unlink()
    (root / shard).symlink_to(Path(ref))
    with pytest.raises(OSError):
        bound.bytes(shard)
