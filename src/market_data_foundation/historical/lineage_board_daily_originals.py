"""Bind one persisted board response file to its exact Type9 business row."""

import re
import struct
import zlib
from datetime import date
from pathlib import Path

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.lineage_market_fund import _captures, _encoded
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    exact_time,
    postgres_receipt_time,
)
from market_data_foundation.historical.lineage_stock_wire import (
    decode_daily_receipt,
    wire_row_selector,
)
from market_data_foundation.historical.record_lineage import bounded_archive_bytes

MAX_BYTES = 32 * 1024**2
MAX_CAPTURES = 4_096
INVALID = (
    ContractError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
    OSError,
    struct.error,
    zlib.error,
)
_SHA = re.compile(r"[0-9a-f]{64}")
_REQUEST = (
    "operation",
    "market",
    "code",
    "start",
    "count",
    "requested_at",
    "received_at",
)
_VALUES = ("open", "high", "low", "close", "volume", "amount")


def _file(detail):
    # Old snapshots can retain a file pointer into a different acquisition.
    # Prefer that explicit proof over the enclosing snapshot's batch. Never
    # search roots or probe several candidate archives for a matching price.
    pointers = {
        (p["path"], p["sha256"])
        for p in detail["proofs"] or []
        if isinstance(p, dict)
        and isinstance(p.get("path"), str)
        and Path(p["path"]).name == "raw-batch.json"
        and p.get("sha256")
    }
    require(len(pointers) <= 1, "board_daily_original_pointer_ambiguous")
    if pointers:
        locator, sha = pointers.pop()
    else:
        artifact, sha = detail["artifact"], detail["raw_sha256"]
        require(isinstance(artifact, str), "board_daily_response_not_retained")
        path = Path(artifact)
        locator = str(
            path if path.name == "raw-batch.json" else path / "raw-batch.json"
        )
    path = Path(locator)
    require(
        path.is_absolute() and ".." not in path.parts,
        "board_daily_original_locator_invalid",
    )
    require(
        isinstance(sha, str) and _SHA.fullmatch(sha),
        "persisted_original_digest_missing",
    )
    return locator, sha


def _proof(capture, proofs):
    sha = digest(_encoded(capture))
    matches = [
        (i, p)
        for i, p in enumerate(proofs)
        if isinstance(p, dict)
        and p.get("raw_sha256") == sha
        and all(
            type(p.get(k)) is type(capture.get(k)) and p.get(k) == capture.get(k)
            for k in _REQUEST
        )
        and type(p.get("period", 9)) is int
        and p.get("period", 9) == 9
    ]
    require(len(matches) == 1, "board_daily_request_evidence_missing_or_ambiguous")
    return sha, matches[0][0]


def _bind(original, raw, row, detail):
    published = exact_time(row["evidence_available_at"].isoformat())
    observed = row["batch_observed_at"]
    if observed is not None:
        require(
            exact_time(observed.isoformat()) <= published,
            "board_daily_observation_publication_clock",
        )
        if detail["prepared_at"] is not None:
            require(
                observed <= detail["prepared_at"],
                "board_daily_observation_freeze_clock",
            )
    matches = []
    for number, (capture, chunk, offset, pointer, _) in enumerate(
        _captures(raw, "daily")
    ):
        require(number < MAX_CAPTURES, "board_daily_capture_work_budget")
        if not isinstance(capture, dict) or capture.get("code") != row["quote_code"]:
            continue
        require(
            capture["success"] is True
            and capture["operation"] == "GetIndex"
            and type(capture["market"]) is int
            and capture["market"] == 1
            and type(capture.get("period", 9)) is int
            and capture.get("period", 9) == 9
            and type(capture["start"]) is int
            and 0 <= capture["start"] <= 65535
            and type(capture["count"]) is int
            and 1 <= capture["count"] <= 800
            and type(capture["request_wire_writes"]) is int
            and capture["request_wire_writes"] == 1,
            "board_daily_receipt_identity",
        )
        sha, proof_index = _proof(capture, detail["proofs"])
        received, started = (
            exact_time(capture[k]) for k in ("received_at", "requested_at")
        )
        require(
            started <= received <= published,
            "board_daily_receipt_publication_clock",
        )
        if detail["prepared_at"] is not None:
            require(
                received <= exact_time(detail["prepared_at"].isoformat()) <= published,
                "board_daily_receipt_freeze_clock",
            )
        if "completed_at" in capture:
            require(
                received <= exact_time(capture["completed_at"]) <= published,
                "board_daily_receipt_completion_clock",
            )
        request = {k: capture[k] for k in ("operation", "market", "start", "count")}
        decoded = decode_daily_receipt(
            dict(capture, request=dict(request, code=row["quote_code"][2:], period=9)),
            index=True,
        )
        days = [date.fromisoformat(v["value"]["Time"][:10]) for v in decoded]
        require(
            days == sorted(set(days)), "board_daily_receipt_duplicate_or_unordered_day"
        )
        indices = [i for i, day in enumerate(days) if day == row["trading_day"]]
        if not indices:
            continue
        index = indices[0]
        persisted = detail["value"].get("received_at")
        if persisted is not None:
            require(
                persisted == capture["received_at"],
                "board_daily_persisted_receipt_clock",
            )
        if row["bar_received_at"] is not None:
            require(
                postgres_receipt_time(capture["received_at"]) == row["bar_received_at"],
                "board_daily_persisted_receipt_clock",
            )
        # PostgreSQL exposes NUMERIC, so exact integral Decimals are legitimate;
        # the decoder independently enforces integer projection types.
        require(
            all(
                decoded[index]["value"][k.title()] == row[k + "_native"]
                for k in _VALUES
            ),
            "board_daily_receipt_business_values",
        )
        require(
            tuple(
                row[k]
                for k in (
                    "native_price_unit",
                    "native_volume_unit",
                    "native_amount_unit",
                )
            )
            == ("0.001 index point", "lot", "0.001 CNY"),
            "board_daily_receipt_native_units",
        )
        wires = wire_row_selector(capture, chunk, decoded, index)
        for value in wires.values():
            value["file_byte_range"] = [v + offset for v in value["file_byte_range"]]
        matches.append(
            dict(
                json_pointer=pointer + f"/source_projection/List/{index}",
                native_row_index=index,
                receipt_file_byte_range=[offset, offset + len(chunk)],
                receipt_sha256=sha,
                receipt_digest_basis="tdx_sorted_compact_json_utf8",
                persisted_request_ordinal=proof_index,
                receipt_requested_at=capture["requested_at"],
                receipt_received_at=capture["received_at"],
                received_at_raw=capture["received_at"],
                request={
                    k: capture.get(k, 9)
                    for k in ("operation", "market", "code", "period", "start", "count")
                },
                **wires,
            )
        )
    require(
        len(matches) == 1,
        "board_daily_receipt_ambiguous"
        if matches
        else "board_daily_business_record_not_bound",
    )
    original["selector"].update(matches[0])


def retained_originals(row, detail, *, roots, verify):
    originals = []
    try:
        locator, sha = _file(detail)
        original = dict(
            backend="local",
            locator=locator,
            sha256=sha,
            representation="bytes",
            max_bytes=MAX_BYTES,
            role="tdx_board_daily_response",
            record_binding="not_checked",
            selector=dict(
                business_row_locator=f"sector_daily_member/{row['snapshot_id']}/{row['ordinal']}",
                evidence_revision=row["evidence_snapshot_id"],
            ),
        )
        originals.append(original)
        if not verify:
            return originals, []
        state, raw = bounded_archive_bytes(locator, roots, MAX_BYTES)
        require(raw is not None, state)
        require(digest(raw) == sha, "original_digest_mismatch")
        _bind(original, raw, row, detail)
        original["record_binding"] = "matched"
        return originals, []
    except INVALID as error:
        gap = (
            error.args[0]
            if isinstance(error, ContractError)
            else "board_daily_original_format_invalid"
        )
    if originals:
        originals[0]["record_binding"] = gap
    if (
        detail["original_snapshot_id"]
        and detail["snapshot_sha256"]
        and len(detail["original_ordinals"]) == 1
    ):
        originals.append(
            dict(
                backend="ledger",
                locator="legacy-sector-snapshot:" + detail["original_snapshot_id"],
                sha256=detail["snapshot_sha256"],
                role="tdx_board_daily_snapshot",
                representation="canonical_snapshot",
                record_binding="snapshot_only",
                selector=dict(
                    json_pointer=f"/daily/{detail['original_ordinals'][0] - 1}",
                    digest_basis="postgres_jsonb_text_utf8",
                ),
            )
        )
        gap = "board_daily_response_unverified_snapshot_only:" + gap
    return originals, [gap]
