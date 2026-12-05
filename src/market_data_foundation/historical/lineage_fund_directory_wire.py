"""Offline binding of one published fund to its retained GetCode native row."""

import re
import struct
import zlib
from base64 import b64decode
from pathlib import Path

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.lineage_market_fund import _captures, _encoded
from market_data_foundation.historical.lineage_roster import _wire_fields
from market_data_foundation.historical.lineage_roster_wire import roster_page
from market_data_foundation.historical.lineage_stock_weekly_wire import exact_time
from market_data_foundation.historical.record_lineage import bounded_archive_bytes
from market_data_foundation.historical.tdx_roster_verification import receipt_time

_JOB = re.compile(r"tdx-live-etf-list-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
_SHA = re.compile(r"[0-9a-f]{64}")
_BUDGET = 64 * 1024**2


def _paths(provenance, source, job, roots):
    parents = []
    if provenance.get("artifact"):
        parents.append(Path(provenance["artifact"]))
    proofs = (source.get("original") or {}).get("classification_evidence") or {}
    for proof in proofs.values() if isinstance(proofs, dict) else ():
        if isinstance(proof, dict) and proof.get("path"):
            parents.extend(Path(proof["path"]).parents)
    options = [
        p / "raw-batch.json"
        for p in parents
        if p.name == job and p.parent.name == "etf-list"
    ]
    for root in map(Path, roots):
        if root.name == "raw-batch.json":
            options.append(root)
        elif root.name == "official-fund" or root.suffix:
            continue
        elif root.name == job:
            options.append(root / "raw-batch.json")
        elif root.name == "etf-list":
            options.append(root / job / "raw-batch.json")
        else:
            options.append(root / "etf-list" / job / "raw-batch.json")
    return list(dict.fromkeys(options))


def _bind(raw, fact, source, provenance):
    material = source["directory_material"]
    require(
        isinstance(material, str) and _SHA.fullmatch(material),
        "fund_directory_material_invalid",
    )
    pointer = re.fullmatch(
        re.escape(material) + r":/List/(0|[1-9][0-9]*)", source["row_locator"] or ""
    )
    require(pointer is not None, "fund_directory_row_locator_mismatch")
    matches = []
    market = fact["directory_row"]["market"]
    for index, (capture, chunk, offset, location, _) in enumerate(
        _captures(raw, "daily")
    ):
        require(index < 144, "fund_directory_capture_budget")
        if (
            capture.get("operation") == "GetCode"
            and type(capture.get("market")) is int
            and capture["market"] == market
            and digest(_encoded(capture["source_projection"]))
            == source["directory_sha256"]
            and receipt_time(capture["received_at"]) == source["directory_observed_at"]
        ):
            matches.append((capture, chunk, offset, location))
    require(len(matches) == 1, "fund_directory_page_missing_or_ambiguous")
    capture, chunk, offset, location = matches[0]
    entries = capture["source_projection"]["List"]
    number = int(pointer[1])
    require(
        type(capture["source_projection"]["Count"]) is int
        and capture["source_projection"]["Count"] == len(entries) <= 1000
        and 0 <= number < len(entries),
        "fund_directory_page_bounds",
    )
    code, name = (fact["directory_row"][k] for k in ("instrument", "name"))
    require(
        entries[number]["Code"] == code
        and entries[number]["Name"] == name
        and sum(item["Code"] == code for item in entries) == 1,
        "fund_directory_member_mismatch",
    )
    require(
        capture["success"] is True
        and type(capture["request_wire_writes"]) is int
        and capture["request_wire_writes"] == 1
        and type(capture["count"]) is int
        and capture["count"] == 1000
        and capture["peer"] == provenance["peer"]
        and isinstance(provenance["peer"], str)
        and bool(provenance["peer"])
        and type(capture["start"]) is int
        and 0 <= capture["start"] <= 65535,
        "fund_directory_request_identity",
    )
    require(
        exact_time(capture["requested_at"])
        <= exact_time(capture["received_at"])
        <= exact_time(fact["available_at"].isoformat()),
        "fund_directory_receipt_clock",
    )
    sent, wire = (
        b64decode(capture[k], validate=True) for k in ("request_wire", "response_wire")
    )
    body, frame_location = roster_page(
        sent, wire, dict(operation="GetCode", market=market, start=capture["start"])
    )
    require(
        len(body) == 2 + 29 * len(entries)
        and struct.unpack_from("<H", body)[0] == len(entries),
        "fund_directory_wire_page_count",
    )
    native_codes = [
        body[2 + 29 * i : 8 + 29 * i].decode("ascii") for i in range(len(entries))
    ]
    require(
        native_codes == [item["Code"] for item in entries]
        and native_codes.count(code) == 1,
        "fund_directory_native_codes_mismatch",
    )
    start = 2 + 29 * number
    record = body[start : start + 29]
    require(
        record[8:16].split(b"\0", 1)[0].decode("gbk", errors="strict") == name,
        "fund_directory_native_member_mismatch",
    )
    fields = _wire_fields(chunk, capture)
    for field in fields.values():
        field["file_byte_range"] = [offset + n for n in field["file_byte_range"]]
    frame_start, frame_end = frame_location["frame_byte_range"]
    return dict(
        json_pointer=location + f"/source_projection/List/{number}",
        page_index=int(location[1:]),
        member_index=number,
        normalized_row_locator=source["row_locator"],
        projection_sha256=source["directory_sha256"],
        market=market,
        operation="GetCode",
        page_offset=capture["start"],
        receipt_received_at=capture["received_at"],
        receipt_requested_at=capture["requested_at"],
        receipt_sha256=digest(_encoded(capture)),
        receipt_file_byte_range=[offset, offset + len(chunk)],
        request_sha256=digest(sent),
        response_stream_sha256=digest(wire),
        response_frame_sha256=digest(wire[frame_start:frame_end]),
        response_frame_byte_range=[frame_start, frame_end],
        body_encoding=frame_location["body_encoding"],
        decoded_body_byte_range=[start, start + 29],
        native_record_sha256=digest(record),
        code=code,
        tdx_name=name,
        **fields,
    )


def directory_original(fact, source, provenance, *, roots=(), verify=False):
    match = _JOB.fullmatch(fact["revision"])
    sha = provenance.get("raw_sha256")
    if not (match and isinstance(sha, str) and _SHA.fullmatch(sha)):
        return None, "fund_directory_batch_metadata_missing"
    job = match[1]
    paths = _paths(provenance, source, job, roots)
    original = dict(
        backend="local",
        representation="bytes",
        role="tdx_directory_response",
        proves_fields=["market", "instrument", "name"],
        locator=str(paths[0]) if paths else None,
        sha256=sha,
        max_bytes=_BUDGET,
        record_binding="not_checked",
        selector=dict(normalized_material=source["directory_material"], job=job),
    )
    artifact = Path(provenance.get("artifact") or "")
    bound = (
        provenance["job_url"] == "/api/r5/tdx/live-workbench/etf-list/jobs/" + job
        if provenance.get("job_url") is not None
        else artifact.is_absolute()
        and artifact.name == job
        and artifact.parent.name == "etf-list"
    )
    state = "not_checked"
    if fact["batch_id"] != fact["revision"] + "-run" or not bound:
        state = "fund_directory_job_binding_mismatch"
    elif not source["directory_material"]:
        state = "fund_directory_material_missing"
    elif not paths:
        state = "locator_metadata_missing"
    elif verify:
        state = "locator_not_admitted"
        for path in paths:
            status, raw = bounded_archive_bytes(str(path), roots, _BUDGET)
            if raw is None:
                if status != "locator_not_admitted":
                    state = status
                continue
            original["locator"] = str(path)
            if digest(raw) != sha:
                state = "digest_mismatch"
                continue
            try:
                original["selector"].update(_bind(raw, fact, source, provenance))
                state = "matched"
            except ContractError as error:
                state = error.args[0]
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                AttributeError,
                OverflowError,
                RecursionError,
                struct.error,
                zlib.error,
            ):
                state = "fund_directory_original_invalid"
            break
    original["record_binding"] = state
    return original, state
