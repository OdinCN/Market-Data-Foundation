"""Verify evidence for an already published version without calling its provider."""

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

_SHA = re.compile(r"[0-9a-f]{64}")


def admitted_archive_path(locator, allowed_roots):
    path = Path(locator)
    if not path.is_absolute():
        return None
    try:
        path = path.resolve()
        if any(path.is_relative_to(Path(root).resolve()) for root in allowed_roots):
            return path
    except OSError, RuntimeError:
        return None
    return None


def bounded_archive_bytes(locator, allowed_roots, maximum):
    """Read an admitted ordinary file without opening a blocking special file."""
    path = admitted_archive_path(locator, allowed_roots)
    if path is None:
        return "locator_not_admitted", None
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return "original_regular_file_required", None
        if info.st_size > maximum:
            return "original_budget_exceeded", None
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                return "original_regular_file_required", None
            if info.st_size > maximum:
                return "original_budget_exceeded", None
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                raw = source.read(maximum + 1)
            if len(raw) > maximum:
                return "original_budget_exceeded", None
            return "available", raw
        finally:
            os.close(descriptor)
    except OSError:
        return "original_unavailable", None


def _local_bytes(locator, representation, allowed_roots, maximum=None):
    if maximum is not None and representation == "bytes":
        return bounded_archive_bytes(locator, allowed_roots, maximum)
    path = admitted_archive_path(locator, allowed_roots)
    if path is None:
        return "locator_not_admitted", None
    try:
        if not path.is_file():
            return "original_unavailable", None
        if representation == "retail_raw":
            value = json.loads(path.read_bytes())["raw"]
            if not isinstance(value, str):
                return "original_format_invalid", None
            return "available", value.encode("utf-8")
        if representation in {"bytes", "tdx_receipt"}:
            return "available", path.read_bytes()
    except ValueError, KeyError, TypeError, UnicodeError:
        return "original_format_invalid", None
    except OSError:
        return "original_unavailable", None
    return "representation_not_supported", None


def verify_original(original, *, local_roots=(), garage_get: Callable | None = None):
    """Return check status and byte count. Never include the original bytes."""
    mode = original["representation"]
    locator, sha = original.get("locator"), original.get("sha256")
    backend = original["backend"]
    status, raw = "metadata_missing", None
    if mode == "canonical_snapshot":
        status = "snapshot_only"
    elif isinstance(locator, str) and isinstance(sha, str) and _SHA.fullmatch(sha):
        if backend == "local":
            status, raw = _local_bytes(
                locator, mode, local_roots, original.get("max_bytes")
            )
        elif backend == "garage" and mode == "bytes":
            if garage_get is None:
                status = "verification_not_configured"
            else:
                try:
                    raw = garage_get(locator, sha)
                except ValueError:
                    status = "locator_not_admitted"
                except RuntimeError:
                    status = "original_unavailable"
                else:
                    status = "original_unavailable" if raw is None else "available"
        else:
            status = "representation_not_supported"
    if raw is not None:
        status = (
            "verified" if hashlib.sha256(raw).hexdigest() == sha else "digest_mismatch"
        )
    if status == "verified" and original.get("record_binding", "matched") != "matched":
        status = "record_binding_unverified"
    return dict(
        original,
        verification=status,
        verified_bytes=len(raw) if raw is not None else None,
    )


def evidence_report(fact, *, verify=False, local_roots=(), garage_get=None):
    """Copy the published facts and annotate the receipt verification state."""
    if fact is None:
        return {"state": "not_available"}
    result = dict(fact, state="found")
    for field in ("originals", "retained_materials"):
        if field in fact:
            result[field] = [
                verify_original(item, local_roots=local_roots, garage_get=garage_get)
                if verify
                else dict(item, verification="not_checked", verified_bytes=None)
                for item in fact[field]
            ]
    return result
