"""Read-only, point-in-time lineage for the product's A-share roster.

The caller owns the connection and its REPEATABLE READ READ ONLY transaction.
Directory observation, exchange census date and listing intervals are separate
facts. Missing originals never erase a retained member or candidate.
"""

import json
import re
import struct
import zlib
from base64 import b64decode
from datetime import date
from io import BytesIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from psycopg.rows import dict_row
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from market_data_foundation.canonical.model import digest, instant, require
from market_data_foundation.historical import tdx_roster
from market_data_foundation.historical.lineage_roster_wire import (
    beijing_directory_archive,
    roster_page,
)
from market_data_foundation.historical.record_lineage import admitted_archive_path
from market_data_foundation.historical.tdx_p0_roster import (
    MappingTable,
    a_share,
    bse_page,
    lifecycle,
    xlsx_rows,
)
from market_data_foundation.historical.tdx_roster_verification import (
    SOURCE_BINDING,
    receipt_time,
)

_MARKETS = {"SH": 1, "SZ": 0, "BJ": 2}
_MAX_BJ_DIRECTORY = 2 * 1024 * 1024
# Keep the ranking identical to PgStore.universe. The shared product reader
# currently fetches every member; this adapter pushes the exact key into SQL.
_DIRECTORY_DAY = """CASE
    WHEN details->>'directory_refreshed_at' IS NOT NULL THEN
      ((details->>'directory_refreshed_at')::timestamptz
       AT TIME ZONE 'Asia/Shanghai')::date
    WHEN details->>'valid_through' IS NULL
      AND details->>'roster_kind' IS DISTINCT FROM 'exchange_lifecycle' THEN
      (observed_at AT TIME ZONE 'Asia/Shanghai')::date END"""
_MEMBER = """
    SELECT market,instrument,name,evidence,'member' AS row_kind,
           NULL::bigint AS candidate_index
    FROM mdf_tdx_daily.p0_members
    WHERE snapshot_id=%(snapshot)s AND market=%(market)s AND instrument=%(code)s
    UNION ALL
    SELECT (m->>'market')::integer,m->>'instrument',m->>'name',m->'evidence',
           k.kind,n-1
    FROM mdf_tdx_daily.p0_universes p
    CROSS JOIN (VALUES ('directory_only_candidates'),
                       ('directory_missing_candidates')) k(kind)
    CROSS JOIN LATERAL jsonb_array_elements(p.details->k.kind)
      WITH ORDINALITY AS candidates(m,n)
    WHERE p.snapshot_id=%(snapshot)s AND (m->>'market')::integer=%(market)s
      AND m->>'instrument'=%(code)s
    ORDER BY row_kind
"""


def _mapping(value):
    return value if isinstance(value, dict) else {}


class _RosterReader:
    def __init__(self, conn, market, code):
        self.conn, self.market, self.code = conn, market, code

    def universe(self, snapshot_id=None, as_of=None, *, day, prefer_directory=False):
        order = _DIRECTORY_DAY + " DESC NULLS LAST," if prefer_directory else ""
        scope = (
            f"AND (%(revision)s::text IS NOT NULL OR {_DIRECTORY_DAY} IS NULL "
            f"OR {_DIRECTORY_DAY} <= %(day)s::date)"
            if prefer_directory
            else ""
        )
        with self.conn.cursor(row_factory=dict_row) as cursor:
            snapshot = cursor.execute(
                f"""SELECT snapshot_id,observed_at,available_at,
                    details-'directory_only_candidates'-'directory_missing_candidates'
                      AS details
                    FROM mdf_tdx_daily.p0_universes
                    WHERE available_at <= %(cutoff)s
                      AND (%(revision)s::text IS NULL OR snapshot_id=%(revision)s)
                      AND (%(revision)s::text IS NOT NULL OR
                        (SELECT count(*)=3 AND bool_and(s->>'state'='COMPLETE')
                         FROM jsonb_array_elements(details->'markets') s))
                      {scope}
                    ORDER BY {order}
                      (details->>'valid_through'=%(day)s::text) DESC NULLS LAST,
                      (details->>'roster_kind'='exchange_lifecycle') DESC NULLS LAST,
                      available_at DESC LIMIT 1""",
                dict(cutoff=as_of, revision=snapshot_id, day=day.isoformat()),
            ).fetchone()
            if snapshot is None:
                return None
            rows = cursor.execute(
                _MEMBER,
                dict(
                    snapshot=snapshot["snapshot_id"], market=self.market, code=self.code
                ),
            ).fetchall()
        snapshot["members"] = [r for r in rows if r["row_kind"] == "member"]
        snapshot["candidates"] = [r for r in rows if r["row_kind"] != "member"]
        return snapshot


def _wire_fields(raw, value):
    positions = {}
    for key in ("request_wire", "response_wire"):
        encoded = value[key]
        wire = b64decode(encoded, validate=True)
        matches = list(re.finditer(rb'"' + key.encode() + rb'"\s*:\s*"', raw))
        require(len(matches) == 1, "roster_wire_field_ambiguous")
        start = matches[0].end()
        require(
            raw[start : start + len(encoded)] == encoded.encode(), "roster_wire_json"
        )
        positions[key] = dict(
            encoding="base64",
            file_byte_range=[start, start + len(encoded)],
            sha256=digest(wire),
        )
    return positions


def _beijing_directory_row(value, code, rows, enumeration):
    archive = beijing_directory_archive(
        b64decode(value["request_wire"], validate=True),
        b64decode(value["response_wire"], validate=True),
    )
    with ZipFile(BytesIO(archive)) as source:
        entries = [e for e in source.infolist() if e.filename == "tdxbjmore.cfg"]
        require(
            len(entries) == 1
            and 0 < entries[0].file_size <= _MAX_BJ_DIRECTORY
            and not entries[0].flag_bits & 1,
            "roster_bj_entry",
        )
        with source.open(entries[0]) as stream:
            data = stream.read(_MAX_BJ_DIRECTORY + 1)
        require(len(data) == entries[0].file_size, "roster_bj_entry_size")
    expected = {r["Code"]: r["Name"] for r in rows}
    require(len(expected) == len(rows), "roster_bj_projection_duplicate")
    members, offset, location = {}, 0, None
    for number, line in enumerate(data.splitlines(keepends=True), 1):
        parts = line.decode("gb18030").strip().split("|")
        if len(parts) >= 4 and parts[1]:
            require(
                parts[0] == "44" and parts[2] == "2" and parts[1] not in members,
                "roster_bj_member_scope",
            )
            members[parts[1]] = parts[3]
            if parts[1] == code:
                location = dict(
                    zip_entry="tdxbjmore.cfg",
                    line=number,
                    decoded_entry_byte_range=[offset, offset + len(line)],
                )
        offset += len(line)
    require(members == expected, "roster_bj_wire_projection")
    require((location is None) == enumeration, "roster_bj_membership")
    return location or dict(zip_entry="tdxbjmore.cfg", covered_records=len(members))


def _native_row(
    raw,
    member,
    *,
    ceiling,
    expected_received=None,
    expected_name=None,
    enumeration=False,
):
    value = json.loads(raw)
    request, projection = value["request"], value["source_projection"]
    require(
        type(request["market"]) is int and request["market"] == member["market"],
        "roster_receipt_market",
    )
    received = value["received_at"]
    received_at = receipt_time(received)
    require(received_at <= ceiling, "roster_receipt_after_publication")
    if value.get("requested_at") is not None:
        require(
            receipt_time(value["requested_at"]) <= received_at,
            "roster_receipt_clock",
        )
    if expected_received is not None:
        require(
            receipt_time(received) == receipt_time(expected_received),
            "roster_receipt_clock",
        )
    rows = projection.get("List") or []
    selected = [i for i, row in enumerate(rows) if row["Code"] == member["instrument"]]
    if enumeration:
        require(not selected, "roster_absence_contradicted")
    else:
        require(len(selected) == 1, "roster_receipt_row_missing_or_ambiguous")
    index = selected[0] if selected else None
    if expected_name is not None and index is not None:
        require(rows[index]["Name"] == expected_name, "roster_receipt_name")
    fields = _wire_fields(raw, value)
    if request["operation"] == "GetBJDirectory":
        require(request["market"] == 2, "roster_bj_request")
        location = _beijing_directory_row(
            value, member["instrument"], rows, enumeration
        )
        return dict(
            json_pointer="/source_projection"
            if enumeration
            else f"/source_projection/List/{index}",
            receipt_received_at=received,
            request=request,
            **fields,
            row_location_state="enumeration_page" if enumeration else "located",
            wire_locations=[location],
            wire_location_basis="zhb.zip/tdxbjmore.cfg",
            source_row=None if enumeration else rows[index],
            target_absent_from_page=enumeration,
        )
    body, location = roster_page(
        b64decode(value["request_wire"], validate=True),
        b64decode(value["response_wire"], validate=True),
        request,
    )
    count = struct.unpack_from("<H", body)[0]
    code_page = request["operation"] == "GetCode"
    require(count == projection["Count"], "roster_wire_count")
    if code_page:
        require(
            len(body) == 2 + count * 29 and count == len(rows),
            "roster_wire_rows",
        )
    if enumeration:
        if code_page:
            code = member["instrument"].encode("ascii")
            require(
                all(body[2 + i * 29 : 8 + i * 29] != code for i in range(count)),
                "roster_absence_contradicted",
            )
        return dict(
            json_pointer="/source_projection",
            receipt_received_at=received,
            request=request,
            target_absent_from_page=code_page,
            page_count=count,
            row_location_state="enumeration_page",
            **fields,
        )
    require(code_page, "roster_wire_row_unlocated")
    start = 2 + index * 29
    record = body[start : start + 29]
    require(
        record[:6].decode("ascii") == member["instrument"]
        and record[8:16].split(b"\0")[0].decode("gbk", errors="replace")
        == rows[index]["Name"],
        "roster_wire_identity",
    )
    location["decoded_body_byte_range"] = [start, start + 29]
    return dict(
        json_pointer=f"/source_projection/List/{index}",
        receipt_received_at=received,
        receipt_requested_at=value.get("requested_at"),
        request=request,
        source_row=rows[index],
        wire_location_basis="native_29_byte_record",
        wire_locations=[location],
        **fields,
    )


def _lifecycle_fields(kind, row, proof):
    keys = {
        "sz_current": ("A股上市日期", None),
        "sz_terminated": ("上市日期", "终止上市日期"),
        "sh_main": ("LIST_DATE", "DELIST_DATE"),
        "sh_star": ("LIST_DATE", "DELIST_DATE"),
    }
    columns = keys.get(kind, ("fxssrq", None))
    result = {}
    for name, column in zip(("listing_date", "delist_date"), columns, strict=True):
        if column is None or proof.get(name) is None:
            continue
        value = date.fromisoformat(row[column])
        if kind.startswith("bj_current_page_") and name == "listing_date":
            value = max(date(2021, 11, 15), value)
        require(value.isoformat() == proof[name], "roster_lifecycle_field_mismatch")
        result[name] = value.isoformat()
    return result


def _exchange_row(raw, proof, member):
    kind, code = proof.get("kind", ""), member["instrument"]
    if kind in {"sz_current", "sz_terminated"}:
        rows = xlsx_rows(raw)
        key = "A股代码" if kind == "sz_current" else "证券代码"
        matches = [i for i, row in enumerate(rows) if row.get(key) == code]
        require(len(matches) == 1, "roster_exchange_row_missing_or_ambiguous")
        index = matches[0]
        with ZipFile(BytesIO(raw)) as archive:
            xml = archive.read("xl/worksheets/sheet1.xml")
        # xlsx_rows skips the header but retains worksheet row ordering.
        nodes = list(
            re.finditer(rb"<(?:\w+:)?row\b[^>]*>.*?</(?:\w+:)?row>", xml, re.S)
        )
        node = nodes[index + 1]
        number = re.search(rb'\br="([0-9]+)"', node[0])
        return dict(
            zip_entry="xl/worksheets/sheet1.xml",
            worksheet_row=int(number[1]) if number else None,
            decoded_entry_byte_range=[node.start(), node.end()],
            source_row=rows[index],
            lifecycle_fields=_lifecycle_fields(kind, rows[index], proof),
        )
    if kind in {"sh_main", "sh_star"} or kind.startswith("bj_current_page_"):
        bj = kind.startswith("bj_current_page_")
        rows = bse_page(raw)["content"] if bj else json.loads(raw)["result"]
        key = "xxzqdm" if bj else "A_STOCK_CODE"
        matches = [i for i, row in enumerate(rows) if row.get(key) == code]
        require(len(matches) == 1, "roster_exchange_row_missing_or_ambiguous")
        index = matches[0]
        return dict(
            json_pointer=f"/0/content/{index}" if bj else f"/result/{index}",
            container="jsonp" if bj else "json",
            source_row=rows[index],
            lifecycle_fields=_lifecycle_fields(kind, rows[index], proof),
        )
    if kind == "bj_mapping":
        parser = MappingTable()
        parser.feed(raw.decode())
        matches = [
            i for i, row in enumerate(parser.rows) if len(row) == 5 and row[4] == code
        ]
        require(len(matches) == 1, "roster_exchange_row_missing_or_ambiguous")
        return dict(table_row_index=matches[0], source_row=parser.rows[matches[0]])
    if kind.startswith(("bj_listed_", "bj_terminated_", "sh_terminated_")):
        pages = PdfReader(BytesIO(raw)).pages
        indexes = [i for i, p in enumerate(pages) if code in (p.extract_text() or "")]
        require(bool(indexes), "roster_notice_security_unlocated")
        return dict(pdf_page_indexes=indexes, security_code=code)
    return dict(row_location_state="format_not_supported")


def _original(proof, member, roots, *, role, ceiling):
    original = dict(
        backend="local",
        locator=proof.get("path"),
        sha256=proof.get("sha256"),
        representation="tdx_receipt"
        if role in {"directory", "directory_enumeration"}
        else "bytes",
        role=role,
        received_at=proof.get("received_at"),
        source_kind=proof.get("kind"),
        source_url=proof.get("url"),
        batch_id=proof.get("request_id"),
        record_binding="metadata_missing",
        selector=dict(
            market=member["market"],
            instrument=member["instrument"],
            row_location_state="metadata_missing",
        ),
    )
    locator = original["locator"]
    if not isinstance(locator, str):
        return original
    path = admitted_archive_path(locator, roots)
    if path is None:
        original["selector"]["row_location_state"] = "locator_not_admitted"
        return original
    try:
        if not original["sha256"]:
            return original
        if not path.is_file():
            raise FileNotFoundError(path)
        raw = path.read_bytes()
        if digest(raw) != original["sha256"]:
            original["selector"]["row_location_state"] = "digest_mismatch"
            return original
        if original["received_at"] is not None:
            require(
                receipt_time(original["received_at"]) <= ceiling,
                "roster_receipt_after_publication",
            )
        location = (
            _native_row(
                raw,
                member,
                ceiling=ceiling,
                expected_received=proof.get("observed_at") or proof.get("received_at"),
                expected_name=proof.get("name"),
                enumeration=role == "directory_enumeration",
            )
            if role in {"directory", "directory_enumeration"}
            else _exchange_row(raw, proof, member)
        )
        original["selector"]["row_location_state"] = "located"
        original["selector"].update(location)
        if role in {"directory", "directory_enumeration"}:
            original["received_at"] = location["receipt_received_at"]
    except OSError:
        original["selector"]["row_location_state"] = "original_unavailable"
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        BadZipFile,
        struct.error,
        zlib.error,
        ParseError,
        PyPdfError,
    ):
        original["selector"]["row_location_state"] = "row_unlocated"
    binding = original["selector"]["row_location_state"]
    original["record_binding"] = (
        "matched" if binding in {"located", "enumeration_page"} else binding
    )
    return original


def _complete_absence(pages, market):
    """Cover all offsets of the same market, including the published count."""
    if not pages or any(
        p.get("row_location_state") != "enumeration_page" for p in pages
    ):
        return False
    if market == 2:
        return len(pages) == 1 and pages[0]["request"]["operation"] == "GetBJDirectory"
    counts = [p["page_count"] for p in pages if p["request"]["operation"] == "GetCount"]
    if len(counts) != 1 or len(pages) < 2:
        return False
    offset = 0
    for page in pages:
        request = page["request"]
        if request["operation"] == "GetCount":
            continue
        if request["operation"] != "GetCode" or request["start"] != offset:
            return False
        offset += page["page_count"]
    return offset == counts[0]


def lookup_stock_roster(
    conn, *, exchange, code, cutoff, revision=None, archive_roots=(), day=None
):
    """Select the same default day and releases as the 18768 roster reader.

    ``revision`` pins the lifecycle/member publication, as snapshot_id does in
    the product. The directory publication is selected independently at cutoff.
    Byte ranges are zero-based and half-open in the explicitly named space.
    Receipt clocks retain their original strings (including nanoseconds).
    """
    instant(cutoff)
    require(exchange in _MARKETS, "stock_roster_exchange")
    market = _MARKETS[exchange]
    require(isinstance(code, str) and a_share(market, code), "stock_roster_code")
    store = _RosterReader(conn, market, code)
    snapshot, status, directory = tdx_roster.query_publication(
        store, day=day, as_of=cutoff, snapshot_id=revision, with_directory=True
    )
    if snapshot is None:
        return None
    day = date.fromisoformat(status["requested_day"])
    row_snapshot = snapshot
    member = next(iter(snapshot["members"]), None)
    if (
        member is None
        and directory
        and status["directory_observed_day"] == day.isoformat()
    ):
        member = next(iter(directory["members"] + directory["candidates"]), None)
        row_snapshot = directory
    if member is None:
        return None
    member = dict(member)
    evidence = _mapping(member.get("evidence"))
    official_state = (
        lifecycle(member, day)
        if evidence.get("valid_through")
        or evidence.get("delist_date")
        or (evidence.get("listing_date") and day.isoformat() < evidence["listing_date"])
        else "UNKNOWN"
    )
    directory_member = next(
        iter(
            (directory or {}).get("members", [])
            + (directory or {}).get("candidates", [])
        ),
        None,
    )
    directory_evidence = (
        _mapping((directory_member or {}).get("evidence"))
        if status["same_day_directory"]
        else {}
    )
    proof = _mapping(directory_evidence.get("directory_verification"))
    directory_state = "UNVERIFIED"
    if proof and status["directory_observed_day"] == day.isoformat():
        producer = _mapping(directory["details"].get("producer"))
        try:
            if (
                proof.get("source_binding")
                == producer.get("source_binding")
                == SOURCE_BINDING
                and proof.get("request_id") == producer.get("request_id")
                and proof.get("request_id")
                and (proof.get("market"), proof.get("instrument")) == (market, code)
                and proof.get("state") in {"PRESENT", "ABSENT"}
                and (
                    proof.get("state") == "ABSENT"
                    or all(
                        isinstance(proof.get(k), str) and proof[k]
                        for k in ("path", "sha256", "name")
                    )
                )
                and receipt_time(proof["observed_at"])
                <= min(cutoff, receipt_time(directory["available_at"]))
            ):
                directory_state = proof["state"]
        except ValueError, KeyError, TypeError:
            pass
    originals = []
    for item in (evidence, _mapping(evidence.get("listing_evidence"))):
        if item.get("path") or item.get("sha256"):
            role = (
                "directory"
                if not item.get("kind") and not evidence.get("listing_date")
                else "exchange_lifecycle"
            )
            originals.append(
                _original(
                    item,
                    member,
                    archive_roots,
                    role=role,
                    ceiling=receipt_time(row_snapshot["available_at"]),
                )
            )
    directory_original = proof or (
        directory_evidence if not directory_evidence.get("kind") else {}
    )
    if directory_original and (
        directory_original.get("path") or directory_original.get("sha256")
    ):
        original = _original(
            directory_original,
            member,
            archive_roots,
            role="directory",
            ceiling=receipt_time(directory["available_at"]),
        )
        if not any(
            (o["locator"], o["sha256"], o["role"])
            == (original["locator"], original["sha256"], original["role"])
            for o in originals
        ):
            originals.append(original)
    if proof and proof.get("state") == "ABSENT":
        for scope in (
            _mapping(directory["details"].get("directory_verification")).get(
                "markets", []
            )
            or []
        ):
            if not isinstance(scope, dict):
                continue
            if scope.get("market") != market or scope.get("request_id") != proof.get(
                "request_id"
            ):
                continue
            for page in scope.get("evidence", []) or []:
                if not isinstance(page, dict):
                    continue
                originals.append(
                    _original(
                        dict(page, request_id=scope["request_id"]),
                        member,
                        archive_roots,
                        role="directory_enumeration",
                        ceiling=receipt_time(directory["available_at"]),
                    )
                )
    gaps = []
    if official_state != "UNKNOWN" and not any(
        o["role"] == "exchange_lifecycle" for o in originals
    ):
        gaps.append(dict(role="exchange_lifecycle", state="no_original_metadata"))
    if proof and directory_state == "UNVERIFIED":
        gaps.append(dict(role="directory", state="target_publication_binding_unproven"))
    if directory_state == "ABSENT":
        pages = [
            o["selector"] for o in originals if o["role"] == "directory_enumeration"
        ]
        if not _complete_absence(pages, market):
            gaps.append(
                dict(role="directory_enumeration", state="enumeration_incomplete")
            )
    if directory_state == "PRESENT" and not any(
        o["role"] == "directory" for o in originals
    ):
        gaps.append(dict(role="directory", state="no_original_metadata"))
    return dict(
        asset=tdx_roster.DEFINITION.identity,
        key=dict(exchange=exchange, code=code),
        evidence_gaps=gaps,
        revision=snapshot["snapshot_id"],
        publication_id=row_snapshot["snapshot_id"],
        batch_id=_mapping(row_snapshot["details"].get("producer")).get("request_id"),
        observed_at=row_snapshot["observed_at"],
        received_at=evidence.get("received_at"),
        available_at=row_snapshot["available_at"],
        version_available_at=snapshot["available_at"],
        lifecycle_publication=dict(
            snapshot_id=snapshot["snapshot_id"],
            observed_at=snapshot["observed_at"],
            available_at=snapshot["available_at"],
        ),
        as_of=cutoff,
        requested_day=day,
        directory_row=member,
        business_row_locator=dict(
            relation="mdf_tdx_daily.p0_members"
            if member["row_kind"] == "member"
            else "mdf_tdx_daily.p0_universes",
            snapshot_id=row_snapshot["snapshot_id"],
            market=market,
            instrument=code,
            json_pointer=f"/details/{member['row_kind']}/{member['candidate_index']}"
            if member["row_kind"] != "member"
            else None,
        ),
        membership_state=official_state,
        listing_date=evidence.get("listing_date"),
        delist_date=evidence.get("delist_date"),
        lifecycle_valid_through=evidence.get("valid_through"),
        exchange_census_through=status["valid_through"],
        directory_snapshot_id=status["directory_snapshot_id"],
        directory_observed_day=status["directory_observed_day"],
        directory_observed_at=status["directory_observed_at"],
        directory_available_at=status["directory_available_at"],
        directory_membership_state=directory_state,
        directory_receipt=proof,
        directory_receipt_basis="target_member_metadata_only",
        roster_membership_state="DELISTED_OR_TERMINATED"
        if official_state == "DELISTED_OR_TERMINATED"
        else {"PRESENT": "IN_DIRECTORY", "ABSENT": "NOT_IN_DIRECTORY"}.get(
            directory_state, "UNVERIFIED"
        ),
        supporting_evidence=dict(
            sources=row_snapshot["details"].get("sources", []),
            directory_producer=(directory or {}).get("details", {}).get("producer"),
            provider_snapshot_id=row_snapshot["details"].get("provider_snapshot_id"),
            exchange_refresh=row_snapshot["details"].get("exchange_refresh"),
        ),
        originals_state="response_metadata_retained"
        if originals
        else "no_original_metadata",
        originals=originals,
    )
