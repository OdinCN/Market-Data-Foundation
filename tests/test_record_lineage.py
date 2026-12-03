import hashlib
import json

import pytest

from market_data_foundation.historical.bls_cpi_material_store import GarageCredentials
from market_data_foundation.historical.record_lineage import (
    evidence_report,
    verify_original,
)
from market_data_foundation.historical.verified_garage_raw import VerifiedGarageRawStore


def _descriptor(path, representation, raw):
    return dict(
        locator=str(path),
        sha256=hashlib.sha256(raw).hexdigest(),
        backend="local",
        representation=representation,
        role="provider_response",
    )


def test_retail_digest_matches_original_utf8_not_outer_json(tmp_path):
    body = '[["时间","金额"],["2026-10","5"]]'.encode()
    archive = tmp_path / "archive"
    archive.mkdir()
    file = archive / "wrapped.json"
    file.write_text(json.dumps({"raw": body.decode(), "observed_at": None}))
    item = _descriptor(file, "retail_raw", body)
    result = verify_original(item, local_roots=[archive])
    assert result["verification"] == "verified"
    assert result["verified_bytes"] == len(body) != file.stat().st_size
    assert "raw" not in result

    file.write_text(json.dumps({"raw": "altered"}))
    assert (
        verify_original(item, local_roots=[archive])["verification"]
        == "digest_mismatch"
    )
    file.unlink()
    assert (
        verify_original(item, local_roots=[archive])["verification"]
        == "original_unavailable"
    )


def test_local_link_outside_root_and_snapshot_without_raw_are_distinct(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(b"private")
    target = archive / "escape"
    target.symlink_to(elsewhere)
    item = _descriptor(target, "bytes", b"private")
    assert (
        verify_original(item, local_roots=[archive])["verification"]
        == "locator_not_admitted"
    )
    snapshot = dict(
        locator="frozen-id", backend="ledger", representation="canonical_snapshot"
    )
    assert verify_original(snapshot)["verification"] == "snapshot_only"
    assert evidence_report(None, verify=True) == {"state": "not_available"}
    assert (
        evidence_report(dict(originals=[snapshot]))["originals"][0]["verification"]
        == "not_checked"
    )


def test_garage_read_only_resolves_matching_profile_digest():
    raw = b"PCE source artifact"
    body_hash = hashlib.sha256(raw).hexdigest()
    methods = []

    def transport(method, url, headers, body, maximum, timeout):
        methods.append(method)
        return 200, raw

    store = VerifiedGarageRawStore(
        GarageCredentials("test-access", "test-secret"),
        raw_prefix="stub/sha256/",
        transport=transport,
    )
    locator = store.locator(body_hash)
    with pytest.raises(ValueError, match="raw_locator_not_admitted"):
        store.read_retained(locator + "?another", body_hash)
    assert methods == []
    item = dict(
        backend="garage", representation="bytes", locator=locator, sha256=body_hash
    )
    result = verify_original(item, garage_get=store.read_retained)
    assert result["verification"] == "verified"
    assert result["verified_bytes"] == len(raw)
    assert methods == ["GET"]


def test_retained_projection_checks_digest_and_preserves_missing_original(tmp_path):
    body = b'{"Results":{}}'
    file = tmp_path / "projection.json"
    file.write_bytes(body)
    projection = dict(
        _descriptor(file, "bytes", body),
        role="redacted_projection",
        selector={"table": "NIPA"},
    )
    missing = dict(backend="garage", representation="bytes", locator=None, sha256=None)
    fact = dict(originals=[missing], retained_materials=[projection])

    pending = evidence_report(fact)
    assert pending["retained_materials"][0]["verification"] == "not_checked"

    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert report["originals"][0]["verification"] == "metadata_missing"
    assert report["retained_materials"] == [
        dict(projection, verification="verified", verified_bytes=len(body))
    ]
    assert fact["retained_materials"] == [projection]

    file.write_bytes(b"changed")
    damaged = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert damaged["retained_materials"][0]["verification"] == "digest_mismatch"
