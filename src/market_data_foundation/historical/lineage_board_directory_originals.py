"""Bounded retained evidence for a single ordinary board; never replay a batch."""

import re
import stat
import struct
import zlib
from base64 import b64decode
from io import BytesIO
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.lineage_market_fund import _captures, _encoded
from market_data_foundation.historical.lineage_roster import _wire_fields
from market_data_foundation.historical.lineage_roster_wire import (
    beijing_directory_archive,
    roster_page,
)
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    exact_time,
    postgres_receipt_time,
)
from market_data_foundation.historical.record_lineage import bounded_archive_bytes
from market_data_foundation.historical.tdx_p0_source import frames

_CAPTURE_BUDGET = 32 * 1024**2
_ZIP_BUDGET = 2 * 1024**2
_LINES = 32768
_EVENTS = 512
_REQUEST_FIELDS = (
    "operation",
    "code",
    "start",
    "count",
    "market",
    "requested_at",
    "received_at",
)
_SHA = re.compile(r"[0-9a-f]{64}")
_JOB = re.compile(r"tdx-live-sector-list-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
_KINDS = {
    "2": ("industry", "ordinary"),
    "12": ("industry", "research"),
    "4": ("concept", "tdx"),
    "5": ("style", "tdx"),
    "3": ("region", "tdx"),
}
_TAXONOMIES = {"TDXNHY": "ordinary", "TDXRSHY": "research", "TDXXHYFL": "tdx_new"}
_READ_ERRORS = (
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
    BadZipFile,
    RuntimeError,
    NotImplementedError,
)


def _read(original, roots):
    state, raw = bounded_archive_bytes(
        original["locator"], roots, original["max_bytes"]
    )
    require(raw is not None, state)
    require(digest(raw) == original["sha256"], "digest_mismatch")
    return raw


def _metadata(original, release, context):
    locator, sha = original["locator"], original["sha256"]
    require(
        isinstance(locator, str) and isinstance(sha, str) and _SHA.fullmatch(sha),
        "board_directory_original_metadata_invalid",
    )
    require(
        isinstance(context["originals"], dict)
        and context["originals"].get(locator) == sha,
        "board_directory_original_provenance_mismatch",
    )
    match = _JOB.fullmatch(release["version_id"])
    require(match is not None, "board_directory_original_format_unsupported")
    artifact = Path((context["provenance"] or {}).get("artifact") or "")
    require(
        artifact.is_absolute()
        and ".." not in artifact.parts
        and artifact.name == match[1]
        and artifact.parent.name == "sector-list",
        "board_directory_job_binding_mismatch",
    )
    path = Path(locator)
    expected = {
        "tdx_directory_response": artifact / "0" / "capture.jsonl",
        "tdx_classification_archive": artifact / "zhb.zip",
    }.get(original["role"])
    require(expected is not None, "board_directory_original_format_unsupported")
    require(
        path == expected and ".." not in path.parts,
        "board_directory_original_path_drift",
    )
    require(
        release["received_at"] is not None
        and release["received_at"] <= release["available_at"],
        "board_directory_release_clock_mismatch",
    )
    original["selector"].update(job=match[1], artifact=str(artifact))


def _capture(raw, member, release, context):
    code, evidence = member["native_code"], member["evidence"]
    require(
        member["sector_id"] == "tdx:board:sh:" + code
        and member["quote_code"] == "sh" + code
        and member["quote_state"] == "NATIVE_CODE",
        "board_directory_route_mismatch",
    )
    requests = (context["provenance"] or {}).get("requests")
    require(
        isinstance(requests, list) and 0 < len(requests) <= _EVENTS,
        "board_directory_request_metadata_missing",
    )
    persisted = {r["raw_sha256"]: r for r in requests}
    require(
        len(persisted) == len(requests), "board_directory_request_metadata_ambiguous"
    )
    seen = set()
    events, matches, archives = [], [], []
    for index, (capture, chunk, offset, _, number) in enumerate(
        _captures(raw, "weekly")
    ):
        require(index < _EVENTS, "board_directory_capture_work_budget")
        require(
            isinstance(capture, dict)
            and capture.get("operation")
            in {
                "connect",
                "GetConfigFile",
                "GetClassifiedBoard",
                "GetCount",
                "GetCode",
            },
            "board_directory_capture_format_unsupported",
        )
        if capture.get("operation") == "connect":
            continue
        sha = digest(_encoded(capture))
        receipt = persisted.get(sha)
        require(
            sha not in seen
            and receipt is not None
            and all(
                type(receipt[k]) is type(capture[k]) and receipt[k] == capture[k]
                for k in _REQUEST_FIELDS
            ),
            "board_directory_persisted_receipt_mismatch",
        )
        seen.add(sha)
        require(capture["success"] is True, "board_directory_capture_incomplete")
        require(
            exact_time(capture["requested_at"])
            <= exact_time(capture["received_at"])
            <= exact_time(release["available_at"].isoformat()),
            "board_directory_receipt_clock_mismatch",
        )
        events.append(capture)
        if capture["operation"] == "GetConfigFile":
            archives.append(capture)
        if capture["operation"] != "GetCode":
            continue
        projection = capture["source_projection"]
        rows = projection["List"]
        require(
            isinstance(rows, list)
            and type(projection["Count"]) is int
            and projection["Count"] == len(rows) <= 1000,
            "board_directory_page_bounds",
        )
        for i, row in enumerate(rows):
            # A name is never a selector. A duplicate code, including on another
            # market, is a conflict to diagnose rather than silently discard.
            if row["Code"] == code:
                matches.append((capture, chunk, offset, number, i, row))
    require(events, "board_directory_capture_missing")
    require(seen == set(persisted), "board_directory_capture_incomplete")
    peers = {c["peer"] for c in events}
    peer = (context["provenance"] or {}).get("peer")
    require(
        len(peers) == 1
        and bool(next(iter(peers)))
        and isinstance(peer, str)
        and peers == {peer},
        "board_directory_peer_mismatch",
    )
    last = max(events, key=lambda c: exact_time(c["received_at"]))
    require(
        postgres_receipt_time(last["received_at"]) == release["received_at"],
        "board_directory_batch_clock_mismatch",
    )
    require(len(archives) == 1, "board_directory_archive_capture_ambiguous")
    archive = archives[0]
    require(
        archive["code"] == "zhb.zip"
        and type(archive["market"]) is int
        and archive["market"] == 0
        and archive["start"] == archive["count"] == 0
        and archive["period"] == 9
        and type(archive["request_wire_writes"]) is int
        and archive["request_wire_writes"]
        == len(frames(b64decode(archive["request_wire"], validate=True))),
        "board_directory_archive_capture_mismatch",
    )
    projected = b64decode(archive["source_projection"], validate=True)
    require(
        0 < len(projected) <= _ZIP_BUDGET
        and digest(projected) == context["archive_sha256"]
        and beijing_directory_archive(
            b64decode(archive["request_wire"], validate=True),
            b64decode(archive["response_wire"], validate=True),
        )
        == projected,
        "board_directory_archive_capture_mismatch",
    )
    require(len(matches) == 1, "board_directory_code_missing_or_ambiguous")
    capture, chunk, offset, number, i, row = matches[0]
    canonical_sha = digest(_encoded(capture))
    require(
        type(capture["market"]) is int
        and capture["market"] == 1
        and capture["code"] == ""
        and capture["period"] == 9
        and type(capture["start"]) is int
        and 0 <= capture["start"] <= 65535
        and type(capture["count"]) is int
        and capture["count"] == 1000
        and type(capture["request_wire_writes"]) is int
        and capture["request_wire_writes"] == 1,
        "board_directory_request_mismatch",
    )
    require(
        isinstance(row["Name"], str)
        and row["Name"].strip() == evidence["directory_name"],
        "board_directory_name_mismatch",
    )
    body, frame = roster_page(
        b64decode(capture["request_wire"], validate=True),
        b64decode(capture["response_wire"], validate=True),
        dict(operation="GetCode", market=1, start=capture["start"]),
    )
    rows = capture["source_projection"]["List"]
    require(
        len(body) == 2 + 29 * len(rows)
        and struct.unpack_from("<H", body)[0] == len(rows),
        "board_directory_wire_count_mismatch",
    )
    native_codes = [
        body[2 + 29 * n : 8 + 29 * n].decode("ascii") for n in range(len(rows))
    ]
    require(
        native_codes == [r["Code"] for r in rows] and native_codes.count(code) == 1,
        "board_directory_wire_codes_mismatch",
    )
    start = 2 + 29 * i
    native = body[start : start + 29]
    require(
        native[8:16].split(b"\0", 1)[0].decode("gbk").strip() == row["Name"].strip(),
        "board_directory_wire_name_mismatch",
    )
    wire = _wire_fields(chunk, capture)
    for field in wire.values():
        field["file_byte_range"] = [offset + v for v in field["file_byte_range"]]
    end = offset + len(chunk)
    # Keep both actual JSON bytes and the complete JSONL line (including CR/LF).
    while end < len(raw) and raw[end : end + 1] in (b"\r", b"\n"):
        end += 1
    return dict(
        line_number=number,
        receipt_file_byte_range=[offset, end],
        receipt_json_byte_range=[offset, offset + len(chunk)],
        receipt_sha256=digest(chunk),
        persisted_receipt_sha256=canonical_sha,
        persisted_receipt_digest_basis="canonical_json",
        persisted_request_ordinal=next(
            n for n, r in enumerate(requests) if r["raw_sha256"] == canonical_sha
        ),
        json_pointer=f"/source_projection/List/{i}",
        code_json_pointer=f"/source_projection/List/{i}/Code",
        name_json_pointer=f"/source_projection/List/{i}/Name",
        business_row_locator=f"board_item/{release['version_id']}/{member['sector_id']}",
        market=1,
        quote_code=member["quote_code"],
        quote_state=member["quote_state"],
        operation="GetCode",
        page_offset=capture["start"],
        native_code=code,
        directory_name=row["Name"],
        requested_at_raw=capture["requested_at"],
        received_at_raw=capture["received_at"],
        batch_received_at_raw=last["received_at"],
        decoded_body_byte_range=[start, start + 29],
        native_record_sha256=digest(native),
        wire=wire,
        **frame,
    )


def _member_bytes(archive, name):
    infos = archive.infolist()
    require(len(infos) <= 256, "board_directory_zip_work_budget")
    names = [i.filename for i in infos]
    require(len(set(names)) == len(names), "board_directory_zip_duplicate_member")
    require(
        all(
            not PurePosixPath(n).is_absolute()
            and ".." not in PurePosixPath(n).parts
            and "\\" not in n
            and "\0" not in n
            for n in names
        ),
        "board_directory_zip_path_drift",
    )
    require(name in names, "board_directory_zip_member_missing")
    info = archive.getinfo(name)
    mode = info.external_attr >> 16
    require(
        info.filename == name
        and not info.is_dir()
        and not info.flag_bits & 1
        and (stat.S_IFMT(mode) in (0, stat.S_IFREG))
        and info.compress_type in (ZIP_STORED, ZIP_DEFLATED)
        and 0 < info.file_size <= _ZIP_BUDGET,
        "board_directory_zip_member_invalid",
    )
    with archive.open(info) as stream:
        data = stream.read(_ZIP_BUDGET + 1)
    require(len(data) == info.file_size, "board_directory_zip_member_size")
    return data


def _lines(data):
    lines = data.splitlines(keepends=True)
    require(len(lines) <= _LINES, "board_directory_config_work_budget")
    offset = 0
    for number, line in enumerate(lines, 1):
        require(len(line) <= 4096, "board_directory_config_line_budget")
        yield (
            number,
            line.decode("gb18030").rstrip("\r\n"),
            [offset, offset + len(line)],
        )
        offset += len(line)


def _classification(raw, member, context):
    require(
        digest(raw) == context["archive_sha256"], "board_directory_archive_sha_mismatch"
    )
    with ZipFile(BytesIO(raw)) as archive:
        config = _member_bytes(archive, "tdxzs3.cfg")
        nodes_raw = (
            _member_bytes(archive, "incon.dat")
            if member["category"] == "industry"
            else None
        )
    hashes = context["archive_members"]
    require(
        isinstance(hashes, dict)
        and hashes.get("tdxzs3.cfg") == digest(config)
        and (nodes_raw is None or hashes.get("incon.dat") == digest(nodes_raw)),
        "board_directory_archive_member_sha_mismatch",
    )
    candidates = []
    for number, line, span in _lines(config):
        fields = line.split("|")
        if len(fields) >= 2 and fields[1] == member["native_code"]:
            candidates.append((number, fields, span))
    require(len(candidates) == 1, "board_directory_config_code_missing_or_ambiguous")
    number, fields, span = candidates[0]
    require(len(fields) == 6, "board_directory_config_format_unsupported")
    name, code, kind, subtype, flag, ref = fields
    evidence = member["evidence"]
    require(
        name == member["name"]
        and code == member["native_code"]
        and _KINDS.get(kind) == (member["category"], member["taxonomy"])
        and evidence["source_type"] == kind
        and evidence["source_subtype"] == subtype
        and evidence["source_flag"] == flag
        and evidence["source_ref"] == ref
        and evidence["config_line"] == number,
        "board_directory_config_row_mismatch",
    )
    namespace = {"ordinary": "tdxhy.tdx", "research": "tdxhy.sw"}.get(
        member["taxonomy"], "tdx"
    )
    require(
        member["sector_id"] == "tdx:board:sh:" + code
        and member["legacy_id"] == f"tdx:{member['category']}:{namespace}:{code}",
        "board_directory_config_identity_mismatch",
    )
    selector = dict(
        config_file="tdxzs3.cfg",
        config_line=number,
        config_text="|".join(fields),
        config_byte_range=span,
        config_member_sha256=digest(config),
        source_ref=ref,
        native_code=code,
        category=member["category"],
        taxonomy=member["taxonomy"],
    )
    if nodes_raw is None:
        require(
            member["node"] is None and member["level"] is None,
            "board_directory_node_mismatch",
        )
        return selector
    nodes, locations, taxonomy = {}, {}, None
    for n, line, node_span in _lines(nodes_raw):
        if line.startswith("#"):
            taxonomy = _TAXONOMIES.get(line[1:])
        elif taxonomy == member["taxonomy"] and "|" in line:
            node_ref, node_name = line.split("|", 1)
            require(
                re.fullmatch(r"[TXH](?:[0-9]{2}){1,3}", node_ref)
                and node_ref not in nodes
                and node_name,
                "board_directory_node_format_invalid",
            )
            nodes[node_ref] = dict(
                taxonomy=taxonomy,
                ref=node_ref,
                name=node_name,
                parent=node_ref[:-2] if len(node_ref) > 3 else None,
                level=(len(node_ref) - 1) // 2,
                line=n,
            )
            locations[node_ref] = node_span
    node = nodes.get(ref)
    require(
        node is not None
        and node == member["node"]
        and node["level"] == member["level"],
        "board_directory_node_mismatch",
    )
    parent = node["parent"]
    require(parent is None or parent in nodes, "board_directory_parent_missing")
    selector.update(
        node_file="incon.dat",
        node_line=node["line"],
        node_byte_range=locations[ref],
        node_member_sha256=digest(nodes_raw),
        node=node,
        parent_node=nodes.get(parent),
        parent_byte_range=locations.get(parent),
    )
    return selector


def retained_originals(
    member, release, context, metadata, *, archive_roots=(), verify=False
):
    originals, gaps, roles = [], [], []
    for row in metadata:
        locator = row.get("locator")
        name = Path(locator).name if isinstance(locator, str) else None
        role = {
            "capture.jsonl": "tdx_directory_response",
            "zhb.zip": "tdx_classification_archive",
        }.get(name, "unsupported_original")
        roles.append(role)
        original = dict(
            backend="local",
            representation="bytes",
            role=role,
            locator=locator,
            sha256=row.get("sha256"),
            record_binding="not_checked",
            max_bytes=_CAPTURE_BUDGET
            if role == "tdx_directory_response"
            else _ZIP_BUDGET,
            proves_fields=(
                ["native_code", "directory_name", "quote_code", "quote_state", "market"]
                if role == "tdx_directory_response"
                else [
                    "native_code",
                    "name",
                    "category",
                    "taxonomy",
                    "level",
                    "source_ref",
                    "node",
                ]
                if role == "tdx_classification_archive"
                else []
            ),
            selector=dict(
                version_id=release["version_id"], sector_id=member["sector_id"]
            ),
        )
        originals.append(original)
        try:
            _metadata(original, release, context)
            if not verify:
                continue
            raw = _read(original, archive_roots)
            selected = (
                _capture(raw, member, release, context)
                if role == "tdx_directory_response"
                else _classification(raw, member, context)
            )
            original["selector"].update(selected)
            original["record_binding"] = "matched"
        except ContractError as error:
            original["record_binding"] = error.args[0]
        except _READ_ERRORS:
            original["record_binding"] = "board_directory_original_invalid"
        if original["record_binding"] not in {"matched", "not_checked"}:
            gaps.append(original["record_binding"])
    for role in ("tdx_directory_response", "tdx_classification_archive"):
        if roles.count(role) != 1:
            gaps.append(role + "_metadata_missing_or_ambiguous")
            for original in originals:
                if original["role"] == role:
                    original["record_binding"] = "board_directory_original_ambiguous"
    matched = {
        original["role"]: original["selector"]
        for original in originals
        if original["record_binding"] == "matched"
    }
    wire = matched.get("tdx_directory_response")
    classification = matched.get("tdx_classification_archive")
    if wire is not None and classification is not None:
        classification["batch_received_at_raw"] = wire["batch_received_at_raw"]
    return originals, list(dict.fromkeys(gaps))
