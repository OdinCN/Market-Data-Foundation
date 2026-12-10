import base64
import struct
import zlib
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical import tdx_corporate_action_jobs as jobs
from market_data_foundation.historical import tdx_p0_source as wire
from market_data_foundation.historical.tdx_p0_source import TdxError, encoded
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from market_data_foundation.runtime.tdx_watchlist import V100_DRIVER_SDK_RELEASE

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


class _EmptyResponseSource:
    def __init__(self, echoes):
        self.echoes = echoes
        self.requests = []

    def request(self, operation, market, *, code):
        assert operation == "GetGbbq"
        key = market, code
        self.requests.append(key)
        request = dict(operation=operation, market=market, code=code, start=0, count=0)
        sent = request_wire(SimpleNamespace(**request), 1)
        identity = self.echoes.get(key, bytes((market,)) + code.encode("ascii"))
        payload = sent[12:14] + identity + bytes(2)
        header = struct.pack(
            "<4sBIxHHH",
            bytes.fromhex("b1cb7400"),
            0x1C,
            struct.unpack_from("<I", sent, 1)[0],
            0x000F,
            len(payload),
            len(payload),
        )
        projection = {"Count": 0, "List": []}
        row = {
            "request": request,
            "classification": "retained_raw",
            "sdk_release": V100_DRIVER_SDK_RELEASE,
            "requested_at": "2026-01-12T01:00:00+00:00",
            "received_at": "2026-01-12T01:00:01+00:00",
            "request_wire": base64.b64encode(sent).decode(),
            "response_wire": base64.b64encode(header + payload).decode(),
            "source_projection": projection,
            "source_projection_json": encoded(projection).decode(),
        }
        return {"row": row, "sha256": sha256(encoded(row)).hexdigest()}


@pytest.fixture
def connect_ack(monkeypatch):
    info = b"SDK connection info (test fixture)".ljust(121, bytes(1))
    monkeypatch.setattr(wire, "_GBBQ_CONNECT_INFO_SHA256", sha256(info).hexdigest())

    def frame(compressed, *, msg_id=0):
        header = struct.pack(
            "<4sBIxHHH",
            bytes.fromhex("b1cb7400"),
            0x1C,
            msg_id,
            0x000D,
            len(compressed),
            189,
        )
        return header + compressed

    return info, frame


def test_getgbbq_connect_ack_allows_opaque_payload_variation(connect_ack):
    info, frame = connect_ack
    row = _EmptyResponseSource({}).request("GetGbbq", 2, code="920656")["row"]
    business = base64.b64decode(row["response_wire"])
    ack = frame(zlib.compress(bytes(68) + info))
    changed_ack = frame(zlib.compress(bytes(range(68)) + info, level=1))
    assert len(ack) != len(changed_ack)
    for response in (business, ack + business, changed_ack + business):
        observation = dict(row, response_wire=base64.b64encode(response).decode())
        assert wire.verify_wire(observation)[1] == response


def test_getgbbq_connect_ack_preserves_rejection_boundaries(connect_ack):
    info, frame = connect_ack
    row = _EmptyResponseSource({}).request("GetGbbq", 2, code="920656")["row"]
    business = base64.b64decode(row["response_wire"])
    compressed = zlib.compress(bytes(68) + info)
    ack = frame(compressed)
    wrong_business_id = business[:5] + struct.pack("<I", 7) + business[9:]
    cases = [
        (ack, "tdx_response_missing"),
        (b"", "tdx_response_missing"),
        (ack + ack + business, "tdx_gbbq_wire_count_drift"),
        (ack + business + business, "tdx_gbbq_wire_count_drift"),
        (business + ack, "tdx_gbbq_wire_count_drift"),
        (frame(compressed, msg_id=9) + business, "tdx_gbbq_wire_count_drift"),
        (frame(compressed[:-1]) + business, "tdx_gbbq_wire_count_drift"),
        (frame(compressed + b"x") + business, "tdx_gbbq_wire_count_drift"),
        (
            frame(zlib.compress(bytes(68) + info + b"x")) + business,
            "tdx_gbbq_wire_count_drift",
        ),
        (
            frame(zlib.compress(bytes(68) + info[:-1] + b"x")) + business,
            "tdx_gbbq_wire_count_drift",
        ),
        (ack + wrong_business_id, "tdx_response_missing"),
    ]
    for response, classification in cases:
        observation = dict(row, response_wire=base64.b64encode(response).decode())
        with pytest.raises(ContractError, match=classification):
            wire.verify_wire(observation)


@pytest.mark.parametrize("echo", [bytes(7), b"\x01920656", b"\x02920319"])
def test_getgbbq_connect_ack_does_not_supply_empty_response_identity(connect_ack, echo):
    info, frame = connect_ack
    source = _EmptyResponseSource({(2, "920656"): echo})
    row = source.request("GetGbbq", 2, code="920656")["row"]
    ack = frame(zlib.compress(bytes(68) + info))
    row["response_wire"] = base64.b64encode(
        ack + base64.b64decode(row["response_wire"])
    ).decode()
    with pytest.raises(ContractError, match="tdx_gbbq_empty_identity_unverified"):
        wire.verify_wire(row)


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


def test_empty_response_requires_security_identity_before_completion(
    tmp_path, monkeypatch
):
    source = _EmptyResponseSource(
        {(0, "002436"): bytes((0,)) + b"002437", (1, "600519"): bytes(7)}
    )
    published = []

    def publish(db, schema, snapshot):
        assert snapshot.event_count == 0
        published.append(snapshot.security_id)

    monkeypatch.setattr(jobs, "publish_retained", publish)
    options = _options(tmp_path, source)
    first = {
        row["instrument"]: row
        for row in jobs.run_getgbbq_batch(**options)["securities"]
    }
    for instrument in ("000001", "920656"):
        assert first[instrument]["state"] == "no_events"
        assert first[instrument]["version"].startswith("tdx-gbbq-v100-")
    for instrument in ("002436", "600519"):
        pending = first[instrument]
        assert pending["state"] == "failed"
        assert pending["stage"] == "validation"
        assert pending["classification"] == "tdx_gbbq_empty_identity_unverified"
        assert pending["attempts"] == 1
        assert "version" not in pending
    assert published == ["stock:sz000001", "stock:bj920656"]

    source.echoes.clear()
    resumed = jobs.run_getgbbq_batch(**options)
    outcomes = {
        row["instrument"]: (row["state"], row["attempts"])
        for row in resumed["securities"]
    }
    assert outcomes == {
        "000001": ("no_events", 1),
        "002436": ("no_events", 2),
        "600519": ("no_events", 2),
        "920656": ("no_events", 1),
    }
    assert source.requests == [
        (0, "000001"),
        (0, "002436"),
        (1, "600519"),
        (2, "920656"),
        (0, "002436"),
        (1, "600519"),
    ]
    assert published == [
        "stock:sz000001",
        "stock:bj920656",
        "stock:sz002436",
        "stock:sh600519",
    ]
    assert jobs.run_getgbbq_batch(**options) == resumed
    assert len(source.requests) == 6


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
