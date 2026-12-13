"""Offline contract migration and content-pinned three-source replay."""

import json
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest

from market_data_foundation.canonical.codec import dumps, loads
from market_data_foundation.canonical.model import ContractError, Kind, digest
from market_data_foundation.canonical.repository import InMemoryLedger
from market_data_foundation.historical.tdx_etf_list_publication import (
    LEGACY_DEFINITION,
    publish,
)
from market_data_foundation.historical.tdx_etf_sealed_source import SealedEtfDirectory
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.historical.tdx_workbench_read import (
    WorkbenchReadUnavailable,
)
from market_data_foundation.web.tdx_etf_list_write import EtfListWriter
from tests.tdx_etf_list_fixture import KIND, NOW, Fixture


def seal(root, fixture):
    value, provenance, requests = fixture.source.collect(KIND, root, fixture.ledger)
    responses = [dict(provider=p) for p in ("SSE", "SZSE", "TDX")]
    proof = dict(
        status="PASS",
        request_id=str(uuid4()),
        provider_requests=129,
        raw_responses=responses,
        normalized_sha256=digest(
            json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ),
    )
    proof_raw = encoded(proof)
    provenance.update(
        raw_responses=responses, response_manifest_sha256=digest(proof_raw)
    )
    raw = encoded(
        dict(
            value=value,
            provenance=provenance,
            request_id=proof["request_id"],
            provider_requests=129,
        )
    )
    (root / "proof.json").write_bytes(proof_raw)
    (root / "sealed-input.json").write_bytes(raw)
    return digest(raw), proof


def test_pinned_three_source_replay_nochange_and_source_clocks(tmp_path):
    fixture = Fixture(tmp_path)
    checksum, proof = seal(tmp_path, fixture)
    source = SealedEtfDirectory(tmp_path, expected_sha256=checksum)
    value, provenance, requests = source.collect(KIND, tmp_path, fixture.ledger)
    assert requests == 0 and provenance["source_provider_requests"] == 129
    assert provenance["source_request_id"] == proof["request_id"]
    assert provenance["requests"][0]["requested_at"] == NOW.isoformat()
    value["rows"][0]["name"] = "caller modification"
    assert source.collect(KIND, tmp_path, fixture.ledger)[0] != value
    with pytest.raises(ContractError, match="scope_changed"):
        source.for_scope(KIND, dict(source.scope(KIND), seal_sha256="x"))
    fixture.source = source
    fixture.writer = fixture.rebuild()
    fixture.writer.capability_enabled = lambda: True
    first, second = str(uuid4()), str(uuid4())
    fixture.writer.submit(first)
    published = fixture.writer.run_next()
    fixture.writer.submit(second)
    unchanged = fixture.writer.run_next()
    assert published["new_versions"] == 1 and unchanged["new_versions"] == 0
    assert unchanged["versions"] == published["versions"]
    assert unchanged["publication_request_id"] == first
    assert published["provider_requests"] == unchanged["provider_requests"] == 0
    assert fixture.writer.submit(first) == published


@pytest.mark.parametrize("failure", ["seal", "proof", "provider", "normalized"])
def test_seal_rejects_untrusted_or_incomplete_evidence(tmp_path, failure):
    fixture = Fixture(tmp_path)
    checksum, proof = seal(tmp_path, fixture)
    if failure == "seal":
        checksum = "0" * 64
    elif failure == "proof":
        (tmp_path / "proof.json").write_bytes(b"{}")
    else:
        raw = json.loads((tmp_path / "sealed-input.json").read_bytes())
        if failure == "provider":
            proof["raw_responses"].pop()
            raw["provenance"]["raw_responses"] = proof["raw_responses"]
        else:
            proof["normalized_sha256"] = "0" * 64
        proof_raw = encoded(proof)
        raw["provenance"]["response_manifest_sha256"] = digest(proof_raw)
        (tmp_path / "proof.json").write_bytes(proof_raw)
        (tmp_path / "sealed-input.json").write_bytes(encoded(raw))
        checksum = digest(encoded(raw))
    with pytest.raises(ContractError, match="tdx_etf_seal_"):
        SealedEtfDirectory(tmp_path, expected_sha256=checksum)


def legacy_fixture(tmp_path):
    fixture = Fixture(tmp_path)
    first = str(uuid4())
    fixture.writer.submit(first)
    fixture.writer.run_next()
    legacy = InMemoryLedger()
    contract = {}
    for raw in fixture.ledger._records.values():
        record = loads(raw)
        if record.key.kind == Kind.DEFINITION:
            record = LEGACY_DEFINITION
        elif record.key.kind == Kind.SOURCE:
            record = replace(
                record,
                freshness_contract=(
                    "actual request/receipt times; completed daily bars only"
                ),
            )
        legacy.put(record)
        if record.key.kind in {Kind.SOURCE, Kind.DEFINITION, Kind.BINDING}:
            contract[record.key.kind] = record
    for version in legacy.versions_for_definition(LEGACY_DEFINITION.key):
        legacy.put_content(version, fixture.ledger.get_content(version.key))
    fixture.ledger = legacy
    return fixture, tuple(
        contract[k] for k in (Kind.SOURCE, Kind.DEFINITION, Kind.BINDING)
    )


def test_explicit_legacy_contract_preserves_old_records_and_fixed_content(tmp_path):
    fixture, contract = legacy_fixture(tmp_path)
    old_records = dict(fixture.ledger._records)
    old_contents = dict(fixture.ledger._contents)
    fixture.writer = EtfListWriter(
        tmp_path / "successor-journal",
        namespace=fixture.writer.namespace,
        ledger_scope=lambda: nullcontext(fixture.ledger),
        source=fixture.source,
        calendar=fixture.calendar,
        capability_enabled=lambda: True,
        retained_contract=contract,
        enabled=True,
        clock=lambda: NOW,
    )
    fixture.source.revision = "修订"
    identity = str(uuid4())
    fixture.writer.submit(identity)
    result = fixture.writer.run_next()
    assert result["state"] == "COMPLETE" and result["new_versions"] == 1
    assert all(fixture.ledger._records[k] == v for k, v in old_records.items())
    assert all(fixture.ledger._contents[k] == v for k, v in old_contents.items())
    assert tuple(fixture.ledger.get(r.key) for r in contract) == contract
    assert fixture.writer.submit(identity) == result


def test_arbitrary_same_key_legacy_definition_is_rejected_before_writes(tmp_path):
    fixture, contract = legacy_fixture(tmp_path)
    forged = replace(contract[1], unit_semantics="unreviewed units")
    # Even an operator-supplied same-key record must match the reviewed contract.
    fixture.ledger._records[(Kind.DEFINITION.value, forged.identity, "r1")] = dumps(
        forged
    )
    before = dict(fixture.ledger._records)
    value, provenance, _ = fixture.source.collect(KIND, tmp_path, fixture.ledger)
    provenance.update(normalized_at=NOW.isoformat(), artifact=str(tmp_path))
    with pytest.raises(ContractError, match="retained_contract_mismatch"):
        publish(
            fixture.ledger,
            lambda: NOW,
            value,
            provenance,
            str(uuid4()),
            0,
            retained_contract=(contract[0], forged, contract[2]),
        )
    assert fixture.ledger._records == before


def test_capability_lost_after_staging_recovers_original_id_without_recollecting(
    tmp_path,
):
    fixture = Fixture(tmp_path)
    collect = fixture.source.collect

    def lose_capability(*args):
        result = collect(*args)
        fixture.source.available = False
        return result

    fixture.source.collect = lose_capability
    identity = str(uuid4())
    fixture.writer.submit(identity)
    uncertain = fixture.writer.run_next()
    assert uncertain["state"] == "UNKNOWN"
    assert uncertain["classification"] == "tdx_live_capability_not_enabled"
    assert not fixture.ledger.versions_for_definition(LEGACY_DEFINITION.key)
    fixture.source.available = True
    terminal = fixture.writer.run_next(recover_unknown=True)
    assert terminal["request_id"] == identity
    assert terminal["state"] == "COMPLETE" and terminal["new_versions"] == 1
    assert fixture.source.acquisitions == 1


def test_injected_journal_is_authoritative_and_periodic_intent_is_preserved(tmp_path):
    class Journal:
        def __init__(self):
            self.records = {}
            self.strategy = dict(enabled=True, retained_marker="original")

        def read(self, identity):
            if identity not in self.records:
                raise WorkbenchReadUnavailable("job_not_found", 404)
            return deepcopy(self.records[identity])

        def identities(self):
            return list(self.records)

        def save(self, job):
            self.records[job["request_id"]] = deepcopy(job)

        def policy(self):
            return deepcopy(self.strategy)

        def save_policy(self, policy):
            self.strategy = deepcopy(policy)

    fixture = Fixture(tmp_path)
    journal = Journal()
    writer = EtfListWriter(
        tmp_path / "artifacts-only",
        namespace=fixture.writer.namespace,
        ledger_scope=lambda: nullcontext(fixture.ledger),
        source=fixture.source,
        calendar=fixture.calendar,
        capability_enabled=lambda: True,
        journal=journal,
        periodic_enabled=False,
        clock=lambda: NOW,
        enabled=True,
    )
    identity = str(uuid4())
    writer.submit(identity)
    assert not writer.path(identity).exists()
    terminal = writer.run_next()
    assert terminal["state"] == "COMPLETE" and terminal["new_versions"] == 1
    assert writer.submit(identity) == terminal
    assert writer.read(KIND, identity)["versions"] == terminal["versions"]
    assert len(writer.jobs(KIND)["jobs"]) == 1
    assert journal.strategy == dict(enabled=True, retained_marker="original")
    assert writer.strategy(KIND)["configured_enabled"] is True
    assert writer.strategy(KIND)["enabled"] is False
    assert writer.tick() is None
    assert fixture.source.acquisitions == 1
