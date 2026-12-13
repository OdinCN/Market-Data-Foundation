"""Explicit, content-pinned SSE/SZSE/TDX replay. No network capability."""

import json
from copy import deepcopy
from pathlib import Path

from market_data_foundation.canonical.model import digest, require
from market_data_foundation.historical.tdx_etf_list_publication import (
    KIND,
    OFFLINE_REPLAY,
    validate_value,
)


class SealedEtfDirectory:
    """Reuse an operator-pinned seal and its original observation clocks.

    The trusted digest comes from the reviewed transaction, never from the file
    beside the seal. The historical request count remains evidence, not new work.
    This does not requalify the age, classification, or completeness of that seal.
    """

    def __init__(self, directory, *, expected_sha256):
        root = Path(directory)
        raw = (root / "sealed-input.json").read_bytes()
        require(digest(raw) == expected_sha256, "tdx_etf_seal_digest_mismatch")
        sealed = json.loads(raw)
        proof_raw = (root / "proof.json").read_bytes()
        provenance = sealed["provenance"]
        require(
            digest(proof_raw) == provenance["response_manifest_sha256"],
            "tdx_etf_seal_proof_mismatch",
        )
        proof = json.loads(proof_raw)
        require(
            proof["status"] == "PASS"
            and sealed["request_id"] == proof["request_id"]
            and sealed["provider_requests"] == proof["provider_requests"]
            and provenance["raw_responses"] == proof["raw_responses"]
            and {r["provider"] for r in proof["raw_responses"]}
            == {"SSE", "SZSE", "TDX"}
            and digest(
                json.dumps(
                    sealed["value"],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            )
            == proof["normalized_sha256"],
            "tdx_etf_seal_evidence_mismatch",
        )
        validate_value(sealed["value"], None)
        self._sealed = sealed
        self.seal_sha256 = expected_sha256

    def scope(self, kind):
        require(kind == KIND, "tdx_etf_seal_kind")
        return dict(
            scope_mode="directory",
            acquisition_mode=OFFLINE_REPLAY,
            seal_sha256=self.seal_sha256,
            source_request_id=self._sealed["request_id"],
        )

    def for_scope(self, kind, scope):
        require(scope == self.scope(kind), "tdx_etf_seal_scope_changed")
        return self

    def collect(self, kind, artifact, ledger):
        self.scope(kind)
        value = deepcopy(self._sealed["value"])
        provenance = deepcopy(self._sealed["provenance"])
        provenance.update(
            source_request_id=self._sealed["request_id"],
            source_provider_requests=self._sealed["provider_requests"],
            seal_sha256=self.seal_sha256,
            mode=OFFLINE_REPLAY,
        )
        return value, provenance, 0
