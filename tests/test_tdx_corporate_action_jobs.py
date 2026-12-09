from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical import tdx_corporate_action_jobs as jobs
from market_data_foundation.historical.tdx_p0_source import TdxError, encoded

_RUN = "61695c90-62aa-478c-81c0-5d3710d406c1"
_CUTOFF = datetime(2026, 12, 9, 10, tzinfo=UTC)


def _roster():
    return {
        "snapshot_id": "frozen-a-shares",
        "observed_at": "2026-12-09T09:00:00+00:00",
        "available_at": "2026-12-09T09:01:00+00:00",
        "details": {"markets": [{"market": n, "state": "COMPLETE"} for n in range(3)]},
        "members": [
            {"market": 0, "instrument": "000001", "name": "SZ 1", "evidence": {}},
            {"market": 0, "instrument": "002436", "name": "SZ 2", "evidence": {}},
            {"market": 1, "instrument": "600519", "name": "SH 1", "evidence": {}},
            {
                "market": 1,
                "instrument": "600999",
                "name": "Excluded terminated share",
                "evidence": {"delist_date": "2026-10-08"},
            },
            {
                "market": 2,
                "instrument": "920656",
                "name": "BJ 1",
                "evidence": {"old_code": "870656"},
            },
        ],
    }


class _Store:
    def __init__(self, roster):
        self.roster = roster
        self.reads = []

    def universe(self, *, snapshot_id, as_of):
        self.reads.append((snapshot_id, as_of))
        return self.roster


class _Source:
    def __init__(self, *, fail_once=None, interrupt_once=None):
        self.requests = []
        self.fail_once = fail_once
        self.interrupt_once = interrupt_once

    def request(self, operation, market, *, code):
        assert operation == "GetGbbq"
        self.requests.append((market, code))
        if code == self.interrupt_once:
            self.interrupt_once = None
            raise KeyboardInterrupt
        if code == self.fail_once:
            self.fail_once = None
            raise TdxError("source_failed")
        row = {"code": code, "event_count": int(code != "000001")}
        return {"row": row, "sha256": sha256(encoded(row)).hexdigest()}


def _options(tmp_path, source, store=None):
    return dict(
        store=store or _Store(_roster()),
        source=source,
        db=object(),
        schema="corporate_actions",
        run_id=_RUN,
        snapshot_id="frozen-a-shares",
        state_dir=tmp_path,
        as_of=_CUTOFF,
    )


@pytest.fixture
def verified_snapshot(monkeypatch):
    def verify(outcome, market, instrument):
        raw = Path(outcome["path"]).read_bytes()
        assert sha256(raw).hexdigest() == outcome["sha256"]
        assert outcome["row"]["code"] == instrument
        return SimpleNamespace(
            version_id=f"version-{market}-{instrument}",
            event_count=outcome["row"]["event_count"],
        )

    monkeypatch.setattr(jobs, "source_snapshot", verify)


def test_frozen_roster_has_separate_coverage_states_on_resume(
    tmp_path,
    monkeypatch,
    verified_snapshot,
):
    published = []

    def publish(db, schema, snapshot):
        published.append(snapshot.version_id)

    monkeypatch.setattr(jobs, "publish_retained", publish)
    source = _Source(fail_once="002436", interrupt_once="600519")
    options = _options(tmp_path, source)
    with pytest.raises(KeyboardInterrupt):
        jobs.run_getgbbq_batch(**options)
    partial = jobs.getgbbq_batch_coverage(tmp_path, _RUN)
    assert partial["markets"]["SZ"]["denominator"] == 2
    assert partial["markets"]["SZ"]["no_events"] == 1
    assert partial["markets"]["SZ"]["failed"] == 1
    assert partial["markets"]["SH"]["failed"] == 1
    assert partial["markets"]["BJ"]["unattempted"] == 1

    # The frozen denominator survives a replacement or outage of the roster store.
    options["store"].roster = None
    full = jobs.run_getgbbq_batch(**options)
    assert options["store"].reads == [("frozen-a-shares", _CUTOFF)]
    assert full["roster_snapshot_id"] == "frozen-a-shares"
    assert full["markets"]["SZ"]["with_events"] == 1
    assert full["markets"]["SZ"]["no_events"] == 1
    assert full["markets"]["SH"]["denominator"] == 1
    assert full["markets"]["BJ"]["with_events"] == 1
    beijing = full["securities"][-1]
    assert (beijing["instrument"], beijing["old_code"]) == ("920656", "870656")
    assert source.requests == [
        (0, "000001"),
        (0, "002436"),
        (1, "600519"),
        (0, "002436"),
        (1, "600519"),
        (2, "920656"),
    ]
    assert len(published) == len(set(published)) == 4
    assert jobs.run_getgbbq_batch(**options) == full
    assert len(source.requests) == 6
    with pytest.raises(ContractError, match="getgbbq_roster_changed"):
        jobs.run_getgbbq_batch(**dict(options, snapshot_id="a-different-roster"))


def test_publication_failure_resumes_from_the_same_response(
    tmp_path,
    monkeypatch,
    verified_snapshot,
):
    versions = []
    source = _Source()

    def publish(db, schema, snapshot):
        versions.append(snapshot.version_id)
        if versions == ["version-0-000001"]:
            raise RuntimeError

    monkeypatch.setattr(jobs, "publish_retained", publish)
    options = _options(tmp_path, source)
    first = jobs.run_getgbbq_batch(**options)["securities"][0]
    assert first["state"] == "failed"
    assert first["stage"] == "publish"
    second = jobs.run_getgbbq_batch(**options)["securities"][0]
    assert second["state"] == "no_events"
    assert second["raw_sha256"] == first["raw_sha256"]
    assert second["version"] == first["version"]
    assert second["attempts"] == first["attempts"] == 1
    assert len(versions) == 5
    assert len(source.requests) == 4


def test_partial_roster_rejected_before_requests(tmp_path):
    roster = _roster()
    roster["details"]["markets"][2]["enumeration"] = "EXCHANGE_KNOWN_MEMBERS_PARTIAL"
    source = _Source()
    with pytest.raises(ContractError, match="getgbbq_roster_incomplete"):
        jobs.run_getgbbq_batch(**_options(tmp_path, source, _Store(roster)))
    assert not source.requests


def test_beijing_alias_conflict_rejected_before_requests(tmp_path):
    roster = _roster()
    roster["members"].append(
        {"market": 2, "instrument": "870656", "name": "BJ old", "evidence": {}}
    )
    source = _Source()
    with pytest.raises(ContractError, match="getgbbq_roster_beijing_alias_conflict"):
        jobs.run_getgbbq_batch(**_options(tmp_path, source, _Store(roster)))
    assert not source.requests
