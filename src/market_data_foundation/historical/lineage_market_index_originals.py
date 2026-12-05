"""Bind retained native index originals to one published row, entirely offline."""

import json
import re
import struct
import zlib
from base64 import b64decode, b64encode
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.index_kline import SHANGHAI, SID, monday
from market_data_foundation.historical.lineage_index_daily_wire import (
    EXHQ_UNITS,
    FIELDS,
    STANDARD_PRICE_ONLY,
    STANDARD_UNITS,
    decode_capture,
)
from market_data_foundation.historical.lineage_stock_weekly_wire import exact_time
from market_data_foundation.historical.record_lineage import admitted_archive_path
from market_data_foundation.historical.tdx_p0_source import frames

_BUDGET = 32 * 1024**2
_INVALID = (
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    AttributeError,
    OverflowError,
    struct.error,
    zlib.error,
)
_SDK = "2a9000681f5a9896ea98e4de8bc4904f1dce78ba"


def _route(row):
    sid = row["security_id"]
    require(SID.fullmatch(sid) is not None, "index_original_route")
    parts = sid.split(":")
    if parts[0] == "index":
        return "standard", int(parts[1]), None, parts[2]
    market, category = int(parts[1]), int(parts[2])
    require(0 <= market <= 255, "index_original_market")
    return "exhq", market, category, parts[3]


def _read(path, roots):
    path = admitted_archive_path(path, roots)
    require(path is not None, "archive_root_not_admitted")
    # Never open a device, FIFO or directory. Resolve every companion separately.
    require(path.is_file(), "index_original_regular_file_required")
    require(path.stat().st_size <= _BUDGET, "index_original_budget")
    return path.read_bytes()


def _original(path, sha=None, **selector):
    return dict(
        backend="local",
        locator=str(path),
        sha256=sha,
        representation="bytes",
        role="source",
        record_binding="not_checked",
        selector=selector,
    )


def _bind(row, decoded, route, event):
    received = decoded["received_at"]
    require(
        row["observed_at"] is not None
        and received == row["observed_at"]
        and received <= row["available_at"]
        and exact_time(decoded["receipt_received_at"])
        <= exact_time(row["available_at"].isoformat())
        and row["source_available_at"] <= row["available_at"],
        "index_original_observation_clock",
    )
    if event is not None:
        require(
            decoded["receipt_received_at"] == event["observation"]["observed_at"],
            "index_original_event_clock",
        )
    # Index ingestion uses Python fromisoformat (microsecond truncation), not
    # the rounding performed by PostgreSQL text casts. Keep the raw clock too.
    if row["period"] == "1w":
        slots = [monday(day) for day in decoded["days"]]
        require(len(set(slots)) == len(slots), "index_original_duplicate_week_slot")
        require(monday(row["source_date"]) == row["slot"], "index_original_week_slot")
        end = row["week_end"]
        require(
            end is None
            or type(end) is date
            and monday(end) == row["slot"]
            and row["source_date"] <= end,
            "index_original_week_end",
        )
    else:
        require(row["source_date"] == row["slot"], "index_original_daily_slot")
        end = row["source_date"]
    candidates = [
        i for i, day in enumerate(decoded["days"]) if day == row["source_date"]
    ]
    require(len(candidates) == 1, "index_original_source_date")
    index = candidates[0]
    value, units = decoded["rows"][index], row["units"]
    require(
        units in {STANDARD_UNITS, STANDARD_PRICE_ONLY, EXHQ_UNITS},
        "index_original_units",
    )
    require((route[0] == "exhq") == (units == EXHQ_UNITS), "index_original_unit_route")
    for field in FIELDS:
        native = value.get(field, value.get(field.capitalize()))
        qualified = field in FIELDS[:4] or units == STANDARD_UNITS
        actual = Decimal(str(native)) if qualified and native is not None else None
        if actual is not None and route[0] == "standard" and field != "volume":
            actual /= 1000
        require(row[field] == actual, "index_original_values")
    if row["is_complete"] is not None:
        require(end is not None, "index_original_completion_calendar_missing")
        closed = datetime.combine(end, time(15, 5), SHANGHAI)
        require(
            type(row["is_complete"]) is bool
            and row["is_complete"]
            == (row["source_date"] == end and closed <= received),
            "index_original_completion",
        )
    if row["source_version"].startswith("read-through:"):
        request = decoded["request"]
        require(
            row["source_version"]
            == f"read-through:{request['start']}:{request['count']}",
            "index_original_read_through_request",
        )
    return index


def _encoded(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def _capture(row, capture, route, file_sha, event):
    require(row["period"] in {"1d", "1w"}, "index_original_period")
    decoded = decode_capture(
        capture, route, expected_period=5 if row["period"] == "1w" else 9
    )
    bases = dict(
        response_wire=decoded["response_sha256"],
        encoded_capture=digest(_encoded(capture)),
        archive_file=file_sha,
    )
    require(row["evidence_sha256"] in bases.values(), "index_original_published_digest")
    index = _bind(row, decoded, route, event)
    selector = {
        k: decoded[k]
        for k in (
            "receipt_received_at",
            "request_sha256",
            "response_sha256",
            "frame_byte_range",
            "body_encoding",
        )
    }
    selector.update(
        period=row["period"],
        native_row_index=index,
        source_date=row["source_date"],
        decoded_body_byte_range=decoded["row_byte_ranges"][index],
        frame_header_bytes=16,
        frame_coordinate="decoded_response_wire",
        value_fields=list(FIELDS),
        published_digest=row["evidence_sha256"],
        published_digest_basis=[
            k for k, v in bases.items() if v == row["evidence_sha256"]
        ],
        request=decoded["request"],
    )
    return selector, decoded["received_at"]


def _stream_capture(row, route, raw, stdout, origin):
    """Adapt retained TCP chunks + SDK stdout; all inputs are archived files."""
    require(origin["sdk"] == _SDK and origin["exit"] == 0, "index_stream_sdk")
    started, completed = exact_time(origin["started"]), exact_time(origin["mdftime"])
    events = [
        (n, json.loads(line))
        for n, line in enumerate(raw.splitlines(), 1)
        if line.strip()
    ]
    require(0 < len(events) <= 20000, "index_stream_event_budget")
    streams = {k: bytearray() for k in ("request", "response")}
    spans = {k: [] for k in streams}
    for line, item in events:
        require(started <= exact_time(item["at"]) <= completed, "index_stream_clock")
        data = b64decode(item["data"], validate=True)
        require(len(data) == item["bytes"], "index_stream_chunk_size")
        direction = item["direction"]
        if spans[direction]:
            require(
                exact_time(spans[direction][-1][3]) <= exact_time(item["at"]),
                "index_stream_clock_order",
            )
        start = len(streams[direction])
        streams[direction].extend(data)
        spans[direction].append((start, start + len(data), line, item["at"]))
        require(len(streams[item["direction"]]) <= _BUDGET, "index_stream_budget")
    requests, responses = (
        frames(bytes(streams["request"])),
        frames(bytes(streams["response"]), True),
    )
    require(
        len({r[1:5] for r in requests}) == len(requests), "index_stream_request_ids"
    )
    require(
        len({r[5:9] for r in responses}) == len(responses), "index_stream_response_ids"
    )
    candidates = [r for r in responses if digest(r) == row["evidence_sha256"]]
    require(len(candidates) == 1, "index_stream_response_digest")
    response = candidates[0]
    queries = [r for r in requests if r[1:5] == response[5:9]]
    require(len(queries) == 1, "index_stream_request_identity")
    query = queries[0]
    channel, market, _, code = route
    require(
        len(query) == (38 if channel == "standard" else 32),
        "index_stream_request_shape",
    )
    offset = 20 if channel == "standard" else 22
    if channel == "standard":
        period, flag, request_start, count = struct.unpack_from("<HHHH", query, offset)
    else:
        period, flag, request_start, count = struct.unpack_from("<HHIH", query, offset)
    expected = 5 if row["period"] == "1w" else 9
    require(period == expected and flag == 1, "index_stream_period")
    operation = "GetIndex" if channel == "standard" else "ExBars"
    label = operation + ("Week" if expected == 5 else "Day")
    projections = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    projections = [
        p for p in projections if p["operation"] == label and not p.get("error")
    ]
    require(len(projections) == 1, "index_stream_projection_unique")
    projection = projections[0]
    locations = dict(projection_operation=label)
    selected_chunks = {}
    for direction, parts, selected in (
        ("request", requests, query),
        ("response", responses, response),
    ):
        start = sum(len(part) for part in parts[: parts.index(selected)])
        end = start + len(selected)
        chunks = [s for s in spans[direction] if s[0] < end and start < s[1]]
        selected_chunks[direction] = chunks
        require(
            all(exact_time(s[3]) <= exact_time(projection["at"]) for s in chunks),
            "index_stream_receipt_clock",
        )
        locations[direction + "_stream_byte_range"] = [start, end]
        locations[direction + "_wire_lines"] = [s[2] for s in chunks]
    require(
        exact_time(selected_chunks["request"][-1][3])
        <= exact_time(selected_chunks["response"][0][3]),
        "index_stream_clock_order",
    )
    # This envelope is only an adapter for decoding; the output evidence remains
    # the three real files and their original clocks, never a synthetic receipt.
    capture = dict(
        operation=operation,
        success=True,
        request=dict(
            operation=operation,
            market=market,
            code=code,
            period=expected,
            start=request_start,
            count=count,
        ),
        requested_at=origin["started"],
        received_at=projection["at"],
        completed_at=origin["mdftime"],
        request_wire=b64encode(query).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=projection["result"],
    )
    return capture, locations


def _inspect(row, path, fragment, roots, route, event):
    raw = _read(path, roots)
    original = _original(path, digest(raw), archive_digest_basis="file_bytes")
    companions = []
    try:
        if path.name == "wire.jsonl":
            require(fragment in {"", "quote-response"}, "index_original_fragment")
            stdout_path, origin_path = (
                path.with_name("sdk.stdout"),
                path.with_name("origin.json"),
            )
            stdout, origin_raw = _read(stdout_path, roots), _read(origin_path, roots)
            capture, locations = _stream_capture(
                row, route, raw, stdout, json.loads(origin_raw)
            )
            selector, received = _capture(
                row, capture, route, original["sha256"], event
            )
            selector["stream_response_sha256"] = row["evidence_sha256"]
            selector.update(
                locations,
                frame_coordinate="reassembled_response_stream",
                frame_byte_range=locations["response_stream_byte_range"],
            )
            for p, content in ((stdout_path, stdout), (origin_path, origin_raw)):
                companions.append(
                    dict(
                        _original(
                            p,
                            digest(content),
                            period=row["period"],
                            projection_operation=locations["projection_operation"],
                        ),
                        role="capture_support",
                        record_binding="matched",
                    )
                )
        else:
            captures = []
            if path.suffix == ".jsonl":
                require(
                    not fragment
                    or re.fullmatch(r"line=[1-9][0-9]*;response_wire", fragment),
                    "index_original_fragment",
                )
                offset = 0
                for n, line in enumerate(raw.splitlines(keepends=True), 1):
                    if line.strip() and (
                        not fragment or fragment == f"line={n};response_wire"
                    ):
                        captures.append(
                            (
                                json.loads(line),
                                dict(
                                    line=n, file_byte_range=[offset, offset + len(line)]
                                ),
                            )
                        )
                    offset += len(line)
            else:
                doc = json.loads(raw)
                if isinstance(doc, list):
                    require(
                        not fragment or re.fullmatch(r"/[0-9]+", fragment),
                        "index_original_fragment",
                    )
                    captures = [
                        (c, dict(json_pointer=f"/{n}"))
                        for n, c in enumerate(doc)
                        if not fragment or fragment == f"/{n}"
                    ]
                else:
                    require(not fragment, "index_original_fragment")
                    captures = [(doc, dict(json_pointer=""))]
            matches = []
            failures = []
            for capture, location in captures:
                if not isinstance(capture, dict) or "response_wire" not in capture:
                    continue
                try:
                    selector, received = _capture(
                        row, capture, route, original["sha256"], event
                    )
                except ContractError as error:
                    failures.append(error.args[0])
                    continue
                except _INVALID:
                    continue
                field = (
                    "source_projection"
                    if isinstance(capture["source_projection"], list)
                    else "source_projection/List"
                )
                pointer = location.get("json_pointer", "")
                location["json_pointer"] = (
                    f"{pointer}/{field}/{selector['native_row_index']}"
                )
                matches.append((dict(selector, **location), received))
            require(
                len(matches) == 1,
                failures[0]
                if len(failures) == 1 and not matches
                else "index_original_capture_not_unique",
            )
            selector, received = matches[0]
        original.update(
            record_binding="matched", selector=dict(original["selector"], **selector)
        )
        return [original, *companions], received, []
    except ContractError as error:
        original["record_binding"] = error.args[0]
    except _INVALID:
        original["record_binding"] = "index_original_format_invalid"
    return [original], None, [original["record_binding"]]


def retained_originals(row, *, archive_roots=(), verify=False, event=None):
    locator, _, fragment = row["evidence_ref"].partition("#")
    path = Path(locator)
    original = _original(path, published_digest=row["evidence_sha256"])
    if not path.is_absolute():
        root = event and event.get("evidence_root")
        if not root or not Path(root).is_absolute() or ".." in path.parts:
            original["record_binding"] = "locator_unresolved"
            return [original], ["immutable_archive_root_missing"], None
        path = Path(root) / path
        require_path = admitted_archive_path(path, [root])
        if require_path is None:
            original["record_binding"] = "locator_unresolved"
            return [original], ["immutable_archive_path_outside_root"], None
        original["locator"] = str(path)
    if not verify:
        return [original], [], None
    admitted = admitted_archive_path(path, archive_roots)
    if admitted is None:
        return [original], ["archive_root_not_admitted"], None
    try:
        route = _route(row)
        if admitted.is_dir():
            require(
                route[0] == "standard" and not fragment,
                "index_original_directory_route",
            )
            code = ("sz", "sh", "bj")[route[1]] + route[3]
            paths = []
            for p in admitted.glob(f"{code}-*/capture.jsonl"):
                paths.append(p)
                require(len(paths) <= 64, "index_original_directory_budget")
            require(paths, "index_original_capture_missing")
        else:
            paths = [admitted]
        attempts = [
            _inspect(row, p, fragment, archive_roots, route, event) for p in paths
        ]
        matches = [(o, t, g) for o, t, g in attempts if t is not None]
        if len(matches) == 1:
            originals, received, gaps = matches[0]
            return originals, gaps, received
        originals = [o for group, _, _ in attempts for o in group]
        gaps = [g for _, _, group in attempts for g in group]
        if matches:
            for o in originals:
                o["record_binding"] = "ambiguous"
            gaps = ["original_record_binding_ambiguous"]
        return originals, gaps or ["original_record_not_bound"], None
    except ContractError as error:
        classification = error.args[0]
    except (OSError, RuntimeError, *_INVALID):
        classification = "original_unavailable_or_invalid"
    original["record_binding"] = classification
    return [original], [classification], None
