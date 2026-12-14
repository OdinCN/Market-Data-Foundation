"""Read published stock corrections and bind both sides to retained TDX receipts."""

import json
import re
import struct
import zlib
from base64 import b64decode
from datetime import date
from pathlib import Path

from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.lineage_stock_wire import (
    decode_daily_receipt,
    wire_row_selector,
)
from market_data_foundation.historical.record_lineage import admitted_archive_path
from market_data_foundation.historical.tdx_p0_contract import DATASET_ID
from market_data_foundation.historical.tdx_p0_jobs import MARKETS
from market_data_foundation.historical.tdx_roster_verification import receipt_time
from market_data_foundation.integration.tdx_daily_ingest import native_bar
from market_data_foundation.runtime.tdx_watchlist import V100_DRIVER_SDK_RELEASE
from market_data_foundation.storage.tdx_daily_pg import ARCHIVE_SOURCE, PRIMARY_SOURCE
from market_data_foundation.storage.tdx_daily_pg import digest as projection_digest
from market_data_foundation.storage.tdx_stock_archive_pg import archive_original

_PAGE_SIZE = 1000
_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_PAGE = """
    SELECT * FROM mdf_stock.daily_corrections_at(
        cutoff=>%(cutoff)s, target_market=>%(market)s,
        target_instrument=>%(code)s, start_day=>%(day)s, end_day=>%(day)s,
        page_offset=>%(offset)s, page_limit=>1000
    )
"""
_DETAIL = """
    SELECT c.old_values,c.new_values,
           o.evidence AS old_evidence,n.evidence AS new_evidence,
           o.batch_digest AS old_batch_digest,n.batch_digest AS new_batch_digest,
           o.last_confirmed_at AS old_batch_observed_at,
           n.last_confirmed_at AS new_batch_observed_at,
           o.admitted_at AS old_batch_admitted_at,
           n.admitted_at AS new_batch_admitted_at
    FROM mdf_tdx_daily.bars_daily_corrections c
    LEFT JOIN mdf_tdx_daily.source_refresh_batches o
      ON (o.source,o.batch_id,o.market,o.instrument,o.period,o.basis)=
         (c.old_source,c.old_batch_id,c.market,c.instrument,c.period,c.basis)
    LEFT JOIN mdf_tdx_daily.source_refresh_batches n
      ON (n.source,n.batch_id,n.market,n.instrument,n.period,n.basis)=
         (c.source,c.batch_id,c.market,c.instrument,c.period,c.basis)
    WHERE (c.source,c.batch_id,c.market,c.instrument,c.trading_day,c.period,c.basis)=
          (%(source)s,%(batch)s,%(market)s,%(code)s,%(day)s,%(period)s,%(basis)s)
"""


def _pick(cursor, params, revision):
    # The product reader owns publication/withdrawal semantics. Its field rows
    # are adjacent per correction, but an older pinned group can cross a page.
    selected, fields = None, []
    offset = 0
    while True:
        page = cursor.execute(_PAGE, dict(params, offset=offset)).fetchall()
        for row in page:
            identity = (row["new_source"], row["new_batch_id"])
            if selected is None and revision in (
                None,
                identity[1],
                "/".join(identity),
            ):
                selected = identity
            if selected is not None:
                if identity != selected:
                    return fields
                fields.append(row)
        if len(page) < _PAGE_SIZE:
            return fields
        offset += _PAGE_SIZE


def _receipt(batch_id, sha, archive_roots):
    # DailyJobs uses p0-<request UUID hex> and raw/<job>/<request UUID hex>.json.
    # The job directory is not in the SQL receipt; search only the supplied roots
    # for that exact filename, then admit the resolved path before reading it.
    if not re.fullmatch(r"p0-[0-9a-f]{32}", batch_id):
        return "locator_metadata_missing", None, None
    if not archive_roots:
        return "archive_roots_required", None, None
    candidates = set()
    for root in archive_roots:
        try:
            candidates.update(Path(root).resolve().rglob(batch_id[3:] + ".json"))
        except OSError, RuntimeError:
            continue
    failure = ("original_unavailable", None, None)
    for candidate in sorted(candidates):
        path = admitted_archive_path(candidate, archive_roots)
        if path is None:
            failure = ("locator_not_admitted", str(candidate), None)
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            failure = ("original_unavailable", str(path), None)
            continue
        if digest(raw) == sha:
            return "available", str(path), raw
        failure = ("digest_mismatch", str(path), None)
    return failure


def _bind(raw, proof, side, row, detail):
    capture = json.loads(raw)
    request = capture["request"]
    require(
        side["source"] == PRIMARY_SOURCE
        and capture["sdk_release"] == V100_DRIVER_SDK_RELEASE
        and capture["classification"] == "retained_raw"
        and request["operation"] == "GetKline"
        and type(request["market"]) is int
        and request["market"] == row["market"]
        and request["code"] == row["instrument"]
        and "p0-" + request["id"] == side["batch_id"],
        "tdx_correction_receipt_binding",
    )
    received = receipt_time(capture["received_at"])
    require(
        received == side["received_at"] == receipt_time(proof["received_at"])
        and received <= side["available_at"],
        "tdx_correction_receipt_clock",
    )
    require(
        digest(b64decode(capture["request_wire"], validate=True))
        == proof["request_sha256"]
        and digest(b64decode(capture["response_wire"], validate=True))
        == proof["wire_sha256"]
        and projection_digest(capture["source_projection"])
        == proof["projection_sha256"],
        "tdx_correction_receipt_digests",
    )
    decoded = decode_daily_receipt(capture)
    matches = []
    for index, item in enumerate(decoded):
        bar = native_bar(row["market"], row["instrument"], item["value"])
        if bar.trading_day == row["trading_day"]:
            require(bar.value_digest == side["value_digest"], "tdx_correction_values")
            stored = detail.get(side["role"] + "_values")
            require(
                stored is None or tuple(stored) == bar.values, "tdx_correction_values"
            )
            matches.append(index)
    require(len(matches) == 1, "tdx_correction_business_row_missing_or_ambiguous")
    index = matches[0]
    return dict(
        json_pointer=f"/source_projection/List/{index}",
        receipt_file_byte_range=[0, len(raw)],
        receipt_received_at=capture["received_at"],
        receipt_requested_at=capture["requested_at"],
        **wire_row_selector(capture, raw, decoded, index),
    )


def _original(side, row, detail, archive_roots):
    evidence = detail.get(side["role"] + "_evidence")
    side["request_evidence"] = evidence
    if side["source"] == ARCHIVE_SOURCE:
        original = archive_original(
            row=row,
            evidence=evidence,
            source=side["source"],
            batch_id=side["batch_id"],
            value_digest=side["value_digest"],
            role=side["role"],
        )
        side["evidence_state"] = original["record_binding"]
        original["binding_state"] = original["record_binding"]
        return original
    proof = evidence[0] if isinstance(evidence, list) and len(evidence) == 1 else {}
    sha = proof.get("line_sha256") if isinstance(proof, dict) else None
    original = dict(
        backend="local",
        locator=None,
        sha256=sha,
        role=side["role"],
        representation="tdx_receipt",
        selector=dict(
            source=side["source"],
            batch_id=side["batch_id"],
            value_digest=side["value_digest"],
            request_index=proof.get("request_index")
            if isinstance(proof, dict)
            else None,
        ),
    )
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        state = "request_evidence_missing"
    elif side["source"] != PRIMARY_SOURCE:
        state = "provider_binding_not_supported"
    else:
        state, locator, raw = _receipt(side["batch_id"], sha, archive_roots)
        original["locator"] = locator
        if raw is not None:
            try:
                selector = _bind(raw, proof, side, row, detail)
            except ContractError as error:
                state = error.args[0]
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                struct.error,
                zlib.error,
            ):
                state = "original_format_invalid"
            else:
                state = "bound"
                original["selector"].update(selector)
            if state != "bound":
                # The bytes exist, but cannot be attributed to this business row.
                # Keep the candidate locator without letting generic hash-only
                # evidence_report verification present it as a proven original.
                original["selector"]["candidate_locator"] = locator
                original["locator"] = None
    side["evidence_state"] = state
    original["binding_state"] = state
    return original


def lookup_stock_correction(
    conn, *, exchange, code, day, cutoff, revision=None, archive_roots=()
):
    """Return all changed fields of one visible correction, or ``None``.

    Revision is the new batch ID (or source/batch ID). The newest eligible
    correction is the default; pinning never relaxes the product cutoff. Both
    source publications are required by daily_corrections_at, including its
    existing irrevocable publication semantics. The caller owns the repeatable
    read, read-only transaction; no connection, provider or writer is created.
    Publication IDs are the publication table's actual composite keys; there is
    no separate publication UUID in this product.
    Byte ranges are zero-based, half-open in the named file/wire/decoded body.
    """
    require(exchange in MARKETS.values(), "stock_exchange_invalid")
    require(
        isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code), "instrument_invalid"
    )
    require(type(day) is date, "day_invalid")
    cutoff = receipt_time(cutoff)
    require(
        revision is None or isinstance(revision, str) and revision, "revision_invalid"
    )
    market = next(m for m, name in MARKETS.items() if name == exchange)
    with conn.cursor(row_factory=dict_row) as cursor:
        fields = _pick(
            cursor, dict(market=market, code=code, day=day, cutoff=cutoff), revision
        )
        if not fields:
            return None
        row = fields[0]
        detail = (
            cursor.execute(
                _DETAIL,
                dict(
                    source=row["new_source"],
                    batch=row["new_batch_id"],
                    market=market,
                    code=code,
                    day=day,
                    period=row["period"],
                    basis=row["basis"],
                ),
            ).fetchone()
            or {}
        )
    sides, originals = {}, []
    for role in ("old", "new"):
        side = dict(
            role=role,
            source=row[role + "_source"],
            batch_id=row[role + "_batch_id"],
            publication_id=dict(
                source=row[role + "_source"], batch_id=row[role + "_batch_id"]
            ),
            value_digest=row[role + "_digest"],
            received_at=row[role + "_received_at"],
            changed_at=row[role + "_changed_at"],
            available_at=row[role + "_available_at"],
            batch_observed_at=detail.get(role + "_batch_observed_at"),
            batch_admitted_at=detail.get(role + "_batch_admitted_at"),
            batch_digest=detail.get(role + "_batch_digest"),
            values=dict(zip(_FIELDS, detail[role + "_values"], strict=True))
            if detail.get(role + "_values") is not None
            else None,
        )
        originals.append(_original(side, row, detail, archive_roots))
        sides[role] = side
    return dict(
        asset=DATASET_ID,
        key=dict(exchange=exchange, market=market, code=code, day=day),
        revision=row["new_batch_id"],
        publication_id=sides["new"]["publication_id"],
        batch_id=row["new_batch_id"],
        observed_at=sides["new"]["batch_observed_at"],
        received_at=row["new_received_at"],
        available_at=row["available_at"],
        period=row["period"],
        basis=row["basis"],
        reason=row["reason"],
        changes=[
            {k: field[k] for k in ("field", "old_value", "new_value", "unit")}
            for field in fields
        ],
        units={
            field: "hand" if field == "volume" else "0.001 CNY" for field in _FIELDS
        },
        **sides,
        originals=originals,
    )
