"""Read the registered M3 capture envelope or an exactly hashed embedded response."""

import hashlib
import re

from market_data_foundation.historical.bls_cpi_material_store import BUCKET
from market_data_foundation.historical.m3_capital_goods_store import M3Batch
from market_data_foundation.historical.verified_garage_raw import VerifiedGarageRawStore

_PREFIX = "macro/m3-capital-goods/r1/"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LOCATOR = re.compile(
    rf"mdf-s3://{re.escape(BUCKET)}/{_PREFIX}([0-9a-f]{{64}})/raw-response\.bin"
)


def m3_archive_reader(credentials, *, transport=None):
    """Return a GET-only verifier confined to this product's M3 archive."""
    store = VerifiedGarageRawStore(credentials, raw_prefix=_PREFIX, transport=transport)
    captures = {}

    def read(locator, sha):
        match = _LOCATOR.fullmatch(locator) if isinstance(locator, str) else None
        if not match or not isinstance(sha, str) or not _DIGEST.fullmatch(sha):
            raise ValueError("lineage_m3_archive_locator_not_admitted")
        container_sha = match.group(1)
        if container_sha not in captures:
            raw = store.read_retained(locator, container_sha)
            if raw is None:
                return None
            if hashlib.sha256(raw).hexdigest() != container_sha:
                raise RuntimeError("lineage_m3_archive_container_digest_mismatch")
            captures[container_sha] = raw
        raw = captures[container_sha]
        if sha == container_sha:
            return raw
        try:
            batch = M3Batch.from_raw(raw)
        except TypeError, ValueError, RuntimeError:
            raise RuntimeError("lineage_m3_archive_container_invalid") from None
        for snapshot in batch.snapshots:
            if (
                snapshot.raw_sha256 == sha
                and hashlib.sha256(snapshot.raw).hexdigest() == sha
            ):
                return snapshot.raw
        raise RuntimeError("lineage_m3_embedded_original_unavailable")

    return read
