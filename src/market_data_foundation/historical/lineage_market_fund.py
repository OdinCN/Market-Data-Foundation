"""Read public ETF facts, then bind retained Type9/Type5 evidence offline.

The caller owns the read-only repeatable-read transaction. Supplementary SQL
runs in savepoints: losing metadata permissions must not erase a public fact.
"""

import argparse
import json
import re
import struct
import zlib
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg import sql
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import (
    ContractError,
    digest,
    instant,
    require,
)
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    decode_stock_weekly_capture,
    exact_time,
    postgres_receipt_time,
)
from market_data_foundation.historical.lineage_stock_wire import (
    decode_daily_receipt,
    wire_row_selector,
)
from market_data_foundation.historical.record_lineage import bounded_archive_bytes

ROUTES = frozenset({"fund-bars"})
_VALUES = ("open", "high", "low", "close", "volume", "amount")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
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
_PUBLIC = """
    SELECT * FROM mdf_fund.{function}(
        cutoff=>%(cutoff)s,start_day=>%(day)s,end_day=>%(day)s,
        selected_market=>%(market)s,code=>%(code)s,pinned=>%(revision)s
    ) LIMIT 2
"""
_DAILY_DETAIL = """
    SELECT b.*,v.provenance,v.content_digest,
           CASE WHEN b.volume_native IS NOT NULL OR b.extra::jsonb ? 'volume_native'
                THEN b.volume_native ELSE b.volume END AS selected_volume,
           CASE WHEN b.amount_native IS NOT NULL OR b.extra::jsonb ? 'amount_native'
                THEN b.amount_native ELSE b.amount END AS selected_amount
    FROM {s}.etf_daily_bar b JOIN {s}.etf_daily_version v USING(version_identity)
    WHERE b.version_identity=%(version)s AND b.security_id=%(security)s
      AND b.market=%(market)s AND b.instrument=%(code)s AND b.trading_day=%(day)s
    ORDER BY b.ordinal DESC LIMIT 1
"""
_WEEKLY_DETAIL = """
    SELECT b.*,v.content_digest,
           convert_from(c.payload,'UTF8')::jsonb->'provenance' AS provenance,
           b.volume AS selected_volume,b.amount AS selected_amount
    FROM {s}.weekly_bar b JOIN {s}.weekly_release v USING(family,version_identity)
    JOIN {s}.contents c ON c.version_identity=b.version_identity
    WHERE b.family='etf' AND b.version_identity=%(version)s
      AND b.market=%(market)s AND b.instrument=%(code)s AND b.trading_day=%(day)s
    LIMIT 2
"""
_PUBLICATION = """
    SELECT identity,decision_at,
           (payload::jsonb#>>'{{value,usable_at,value}}')::timestamptz AS usable_at,
           payload::jsonb#>>'{{value,request,value,decision,value}}' AS decision,
           (payload::jsonb#>>'{{value,request,value,effective_at,value}}')::timestamptz
             AS effective_at
    FROM {s}.publications
    WHERE version_identity=%(version)s AND decision_at<=%(cutoff)s
      AND (%(publication_id)s::text IS NULL OR identity=%(publication_id)s)
      AND (%(available_at)s::timestamptz IS NULL
        OR (payload::jsonb#>>'{{value,usable_at,value}}')::timestamptz
            =%(available_at)s)
      AND (%(available_at)s::timestamptz IS NULL OR
           payload::jsonb#>>'{{value,request,value,decision,value}}'
               IN ('publish','restore'))
      AND (payload::jsonb#>>'{{value,usable_at,value}}')::timestamptz<=%(cutoff)s
      AND ((payload::jsonb#>>'{{value,request,value,effective_at,value}}') IS NULL
        OR (payload::jsonb#>>'{{value,request,value,effective_at,value}}')::timestamptz
             <=%(cutoff)s)
    ORDER BY decision_at DESC,identity DESC LIMIT 1
"""
_VERSION = """
    SELECT payload::jsonb#>>'{{value,run,value,identity}}' AS batch_id,
           payload::jsonb#>>'{{value,frozen_at,value}}' AS frozen_at
    FROM {s}.records
    WHERE kind='DatasetVersion' AND identity=%s AND revision=''
"""
# Only an identical persisted receipt identity allows tracing a carried week.
# Equal prices alone, mutable jobs and current heads are never source evidence.
_SOURCES = """
    SELECT b.version_identity,b.ordinal,v.content_digest,
           convert_from(c.payload,'UTF8')::jsonb->'provenance' AS provenance,
           p.usable_at AS available_at,p.publication_id
    FROM {s}.weekly_bar b JOIN {s}.weekly_release v USING(family,version_identity)
    JOIN {s}.contents c ON c.version_identity=b.version_identity
    JOIN {s}.weekly_publication p USING(family,version_identity)
    WHERE b.family='etf' AND b.market=%(market)s AND b.instrument=%(code)s
      AND b.trading_day=%(day)s AND b.source_native_day=%(source_day)s
      AND b.week_start=%(week_start)s AND b.week_end=%(week_end)s
      AND b.received_at=%(received_at)s AND b.is_final IS NOT DISTINCT FROM %(is_final)s
      AND b.extra::jsonb=%(extra)s::jsonb
      AND (b.open,b.high,b.low,b.close,b.volume,b.amount)=
          (%(open)s,%(high)s,%(low)s,%(close)s,%(volume)s,%(amount)s)
      AND p.usable_at=%(first_available_at)s
      AND p.decision_at<=%(first_available_at)s
    ORDER BY p.publication_id,b.ordinal
    LIMIT 2
"""


def register_routes(subparsers, *, day_type):
    route = subparsers.add_parser("fund-bars", help="retained native SH/SZ ETF bar")
    route.add_argument("period", choices=("daily", "weekly"))
    route.add_argument("exchange", type=str.upper, choices=("SH", "SZ"))
    route.add_argument("code", type=_code)
    route.add_argument("day", type=day_type, help="exact day, or any day in ISO week")
    route.add_argument("--revision", help="pin an eligible serving version")
    route.set_defaults(lineage_lookup=lookup)


def _code(value):
    if not re.fullmatch(r"[0-9]{6}", value):
        raise argparse.ArgumentTypeError("fund code must contain six digits")
    return value


def _statement(query, schema):
    return sql.SQL(query).format(s=sql.Identifier(schema))


def _publication(
    cursor, schema, version, cutoff, *, publication_id=None, available_at=None
):
    return cursor.execute(
        _statement(_PUBLICATION, schema),
        dict(
            version=version,
            cutoff=cutoff,
            publication_id=publication_id,
            available_at=available_at,
        ),
    ).fetchone()


def _metadata(conn, row, period, cutoff, evidence):
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        bindings = cursor.execute(
            "SELECT canonical_schema FROM mdf_fund.binding"
        ).fetchall()
        require(len(bindings) == 1, "fund_lineage_binding_not_unique")
        schema = validate_schema(bindings[0]["canonical_schema"])
        evidence["schema"] = schema
        publication = _publication(cursor, schema, row["version_identity"], cutoff)
        require(publication is not None, "fund_lineage_publication_evidence_missing")
        evidence["publication_state"] = publication
        if publication["decision"] not in ("publish", "restore"):
            return
        selected = _publication(
            cursor,
            schema,
            row["version_identity"],
            cutoff,
            publication_id=row.get("publication_id"),
            available_at=row["available_at"],
        )
        require(
            selected is not None and selected["decision"] in ("publish", "restore"),
            "fund_lineage_selected_publication_missing",
        )
        evidence["publication"] = selected
        details = cursor.execute(
            _statement(_DAILY_DETAIL if period == "daily" else _WEEKLY_DETAIL, schema),
            dict(
                version=row["version_identity"],
                security=row.get("security_id"),
                market=row["market"],
                code=row["instrument"],
                day=row["trading_day"],
            ),
        ).fetchall()
        require(len(details) == 1, "fund_lineage_metadata_missing_or_ambiguous")
        detail = details[0]
        require(
            all(
                detail[k] == row[k]
                for k in (
                    "version_identity",
                    "market",
                    "instrument",
                    "trading_day",
                    "content_digest",
                )
            )
            and all(detail[k] == row[k + "_native"] for k in _VALUES[:4])
            and all(detail["selected_" + k] == row[k + "_native"] for k in _VALUES[4:]),
            "fund_lineage_metadata_row_mismatch",
        )
        if period == "weekly":
            require(
                all(
                    detail[k] == row[k]
                    for k in (
                        "week_start",
                        "week_end",
                        "source_native_day",
                        "received_at",
                        "is_final",
                    )
                )
                and detail["extra"].get("received_at") == row["received_at_raw"],
                "fund_lineage_metadata_receipt_mismatch",
            )
        else:
            require(
                detail["security_id"] == row["security_id"], "fund_lineage_security_id"
            )
        evidence["detail"] = detail


def _encoded(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "fund_original_duplicate_json_key")
        result[key] = value
    return result


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique_pairs)


def _read(path, roots, maximum=_BUDGET):
    state, raw = bounded_archive_bytes(str(path), roots, maximum)
    require(raw is not None, state)
    return raw


def _captures(raw, period):
    if period == "weekly":
        offset = 0
        for number, line in enumerate(raw.splitlines(keepends=True), 1):
            chunk = line.rstrip(b"\r\n")
            yield _json(chunk), chunk, offset, "", number
            offset += len(line)
        return
    # Decode actual object spans, including pretty/legacy JSON, rather than
    # searching for reserialized bytes (which loses duplicate-file locations).
    text = raw.decode("utf-8")
    require(isinstance(_json(raw), list), "fund_original_batch_shape")
    decoder = json.JSONDecoder(object_pairs_hook=_unique_pairs)
    position = text.index("[") + 1
    index = previous_end = byte_end = 0
    while True:
        while text[position].isspace():
            position += 1
        if text[position] == "]":
            return
        start = position
        capture, position = decoder.raw_decode(text, position)
        chunk = text[start:position].encode("utf-8")
        byte_start = byte_end + len(text[previous_end:start].encode("utf-8"))
        yield capture, chunk, byte_start, f"/{index}", None
        previous_end, byte_end = position, byte_start + len(chunk)
        index += 1
        while text[position].isspace():
            position += 1
        if text[position] == ",":
            position += 1


def _receipt_identity(capture, row, period, provenance):
    sha = digest(_encoded(capture))
    extra = row["extra"]
    if period == "weekly":
        require(
            sha == extra["raw_sha256"]
            and capture["received_at"] == extra["received_at"]
            and capture["start"] == extra["source_request_offset"]
            and capture["count"] == extra["source_count"],
            "fund_receipt_identity",
        )
    else:
        keys = (
            "operation",
            "code",
            "market",
            "start",
            "count",
            "requested_at",
            "received_at",
        )
        proofs = [
            p
            for p in provenance.get("requests", [])
            if isinstance(p, dict)
            and p.get("raw_sha256") == sha
            and all(
                type(p.get(k)) is type(capture.get(k)) and p.get(k) == capture.get(k)
                for k in keys
            )
            and type(p.get("period", 9)) is int
            and p.get("period", 9) == capture.get("period", 9)
        ]
        require(len(proofs) == 1, "fund_daily_request_evidence_missing_or_ambiguous")
        require(
            all(
                extra.get(k) is None or extra[k] == v
                for k, v in (
                    ("raw_sha256", sha),
                    ("received_at", capture["received_at"]),
                )
            ),
            "fund_daily_persisted_receipt_mismatch",
        )
    return sha


def _bind(original, raw, row, source, period):
    matches = []
    code = ("sz", "sh")[row["market"]] + row["instrument"]
    extra = row["extra"]
    for capture, chunk, offset, pointer, number in _captures(raw, period):
        if not isinstance(capture, dict) or capture.get("code") != code:
            continue
        # Weekly receipt SHA is the persisted identity; unrelated requests in
        # the same file must not be selected by date or equal projected values.
        if period == "weekly" and digest(_encoded(capture)) != extra["raw_sha256"]:
            continue
        require(
            capture["success"] is True
            and capture["operation"] == "GetKline"
            and type(capture["market"]) is int
            and capture["market"] == row["market"]
            and type(capture.get("period", 9)) is int
            and capture.get("period", 9) == (9 if period == "daily" else 5)
            and type(capture["start"]) is int
            and 0 <= capture["start"] <= 65535
            and type(capture["count"]) is int
            and 1 <= capture["count"] <= 800
            and type(capture.get("request_wire_writes", 1)) is int
            and capture.get("request_wire_writes", 1) == 1,
            "fund_receipt_request_identity",
        )
        sha = _receipt_identity(capture, row, period, source["provenance"])
        started, received = (
            exact_time(capture[k]) for k in ("requested_at", "received_at")
        )
        require(
            started <= received <= exact_time(source["available_at"].isoformat()),
            "fund_receipt_publication_clock",
        )
        if "completed_at" in capture:
            require(
                received
                <= exact_time(capture["completed_at"])
                <= exact_time(source["available_at"].isoformat()),
                "fund_receipt_completion_clock",
            )
        if period == "daily":
            request = {k: capture[k] for k in ("operation", "market", "start", "count")}
            decoded = decode_daily_receipt(
                dict(capture, request=dict(request, code=row["instrument"], period=9))
            )
        else:
            require(
                capture["received_at"] == row["received_at_raw"]
                and postgres_receipt_time(capture["received_at"]) == row["received_at"]
                and received <= exact_time(row["first_available_at"].isoformat()),
                "fund_weekly_receipt_clock",
            )
            decoded = decode_stock_weekly_capture(
                capture,
                row["market"],
                row["instrument"],
                extra["source_request_offset"],
                extra["source_count"],
            )
        days = [date.fromisoformat(v["value"]["Time"][:10]) for v in decoded]
        slots = (
            days
            if period == "daily"
            else [d - timedelta(days=d.weekday()) for d in days]
        )
        require(len(slots) == len(set(slots)), "fund_receipt_duplicate_row")
        source_day = (
            row["trading_day"] if period == "daily" else row["source_native_day"]
        )
        indices = [i for i, day in enumerate(days) if day == source_day]
        if not indices:
            continue
        require(len(indices) == 1, "fund_receipt_business_row_ambiguous")
        index = indices[0]
        require(
            all(
                type(row[k + "_native"]) is int
                and decoded[index]["value"][k.title()] == row[k + "_native"]
                for k in _VALUES
            ),
            "fund_receipt_business_values",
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
            == ("0.001 CNY", "lot", "0.001 CNY"),
            "fund_receipt_native_units",
        )
        if period == "weekly":
            require(
                row["week_start"] <= source_day <= row["week_end"]
                and row["week_start"]
                == source_day - timedelta(days=source_day.weekday())
                and row["week_start"]
                == row["week_end"] - timedelta(days=row["week_end"].weekday())
                and row["trading_day"] in (source_day, row["week_end"]),
                "fund_weekly_source_day",
            )
            if row["is_final"] is not None:
                closed = datetime.combine(
                    row["week_end"], time(15, 5), ZoneInfo("Asia/Shanghai")
                )
                require(
                    type(row["is_final"]) is bool
                    and row["is_final"]
                    == (
                        source_day == row["week_end"]
                        and received >= exact_time(closed.isoformat())
                    ),
                    "fund_weekly_completion",
                )
        wires = wire_row_selector(capture, chunk, decoded, index)
        for value in wires.values():
            value["file_byte_range"] = [v + offset for v in value["file_byte_range"]]
        selector = dict(
            json_pointer=pointer + f"/source_projection/List/{index}",
            native_row_index=index,
            receipt_file_byte_range=[offset, offset + len(chunk)],
            receipt_sha256=sha,
            receipt_digest_basis="tdx_sorted_compact_json_utf8",
            receipt_requested_at=capture["requested_at"],
            receipt_received_at=capture["received_at"],
            request={
                k: capture.get(k, 9)
                for k in ("operation", "market", "code", "period", "start", "count")
            },
            **wires,
        )
        if number is not None:
            selector["jsonl_line"] = number
        matches.append(selector)
    require(
        len(matches) == 1,
        "receipt_ambiguous" if matches else "business_record_not_bound",
    )
    original["selector"].update(matches[0])


def _originals(row, source, period, roots, *, verify):
    originals = []
    try:
        provenance = source.get("provenance") or {}
        artifact = provenance.get("artifact")
        require(
            isinstance(artifact, str) and Path(artifact).is_absolute(),
            "retained_original_locator_missing",
        )
        path = Path(artifact)
        extra = row["extra"]
        selector = {}
        weekly = period == "weekly"
        if weekly:
            require(
                _SHA.fullmatch(str(extra.get("raw_sha256", "")))
                and type(extra.get("source_request_offset")) is int
                and 0 <= extra["source_request_offset"] <= 65535
                and type(extra.get("source_count")) is int
                and 1 <= extra["source_count"] <= 800
                and isinstance(extra.get("received_at"), str),
                "persisted_receipt_identity_missing",
            )
            code = ("sz", "sh")[row["market"]] + row["instrument"]
            offset, count = extra["source_request_offset"], extra["source_count"]
            path /= f"{code}-{offset}-main/capture.jsonl"
            checkpoint = path.with_name("complete.json")
            selector.update(
                checkpoint=str(checkpoint),
                receipt_sha256=extra["raw_sha256"],
                receipt_digest_basis="tdx_sorted_compact_json_utf8",
                receipt_received_at=extra["received_at"],
            )
            sha = None
        else:
            path /= "raw-batch.json"
            sha = provenance.get("raw_sha256")
        original = dict(
            backend="local",
            locator=str(path),
            sha256=sha,
            representation="bytes",
            max_bytes=_BUDGET,
            role="provider_response",
            record_binding="not_checked",
            selector=selector,
        )
        originals.append(original)
        if weekly and verify:
            marker = _read(checkpoint, roots, 64 * 1024)
            completed = _json(marker)
            require(
                completed["mode"] == "etf-week-scope"
                and completed["arguments"] == [str(offset), str(count), code],
                "fund_capture_checkpoint_identity",
            )
            sha = original["sha256"] = completed["raw_sha256"]
            selector["checkpoint_sha256"] = digest(marker)
        if not weekly or verify:
            require(
                isinstance(sha, str) and _SHA.fullmatch(sha),
                "persisted_original_digest_missing",
            )
        if not verify:
            return originals, []
        raw = _read(path, roots)
        require(digest(raw) == sha, "original_digest_mismatch")
        _bind(original, raw, row, dict(source, provenance=provenance), period)
        original["record_binding"] = "matched"
        return originals, []
    except ContractError as error:
        gap = error.args[0]
    except _INVALID:
        gap = "original_format_invalid"
    if originals:
        originals[0]["record_binding"] = gap
    return originals, [gap]


def _weekly_source(conn, schema, row):
    require(
        _SHA.fullmatch(str(row["extra"].get("raw_sha256", ""))),
        "persisted_receipt_identity_missing",
    )
    first = row["first_available_at"]
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        matches = cursor.execute(
            _statement(_SOURCES, schema),
            dict(
                first_available_at=first,
                market=row["market"],
                code=row["instrument"],
                day=row["trading_day"],
                source_day=row["source_native_day"],
                week_start=row["week_start"],
                week_end=row["week_end"],
                received_at=row["received_at"],
                is_final=row["is_final"],
                extra=json.dumps(row["extra"]),
                **{k: row[k + "_native"] for k in _VALUES},
            ),
        ).fetchall()
        require(
            len(matches) == 1,
            "fund_source_row_ambiguous"
            if matches
            else "fund_source_publication_evidence_missing",
        )
        source = matches[0]
        publication = _publication(
            cursor,
            schema,
            source["version_identity"],
            first,
            publication_id=source["publication_id"],
            available_at=first,
        )
        require(
            publication is not None
            and publication["decision"] == "publish"
            and source["available_at"] == first,
            "fund_source_publication_evidence_missing",
        )
    return source, publication


def _version(conn, schema, version):
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(_statement(_VERSION, schema), (version,)).fetchone() or {}


def lookup(conn, args):
    """Select only through public SQL, then supplement the selected identity."""
    require(
        args.asset in ROUTES and args.period in ("daily", "weekly"),
        "fund_lineage_route",
    )
    require(args.exchange in ("SH", "SZ"), "fund_lineage_exchange")
    require(
        isinstance(args.code, str) and re.fullmatch(r"[0-9]{6}", args.code),
        "fund_lineage_code",
    )
    require(
        type(args.day) is date and date(1990, 1, 1) <= args.day <= date(2100, 12, 31),
        "fund_lineage_day",
    )
    instant(args.as_of)
    require(
        args.revision is None or isinstance(args.revision, str) and args.revision,
        "revision_invalid",
    )
    params = dict(
        cutoff=args.as_of,
        day=args.day,
        market={"SZ": 0, "SH": 1}[args.exchange],
        code=args.code,
        revision=args.revision,
    )
    try:
        with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(
                sql.SQL(_PUBLIC).format(
                    function=sql.Identifier(f"etf_{args.period}_at")
                ),
                params,
            ).fetchall()
    except RaiseException as error:
        if (
            args.revision is not None
            and error.diag.message_primary == "tdx_etf_version_unavailable"
        ):
            return None
        raise  # Preserve PostgreSQL's original error class, SQLSTATE and diagnostics.
    if not rows:
        return None
    require(len(rows) == 1, "fund_lineage_business_key_ambiguous")
    row = dict(rows[0])
    weekly = args.period == "weekly"
    require(
        row["market"] == params["market"]
        and row["instrument"] == args.code
        and row["available_at"] <= args.as_of
        and (args.revision is None or row["version_identity"] == args.revision)
        and (
            row["week_start"] == args.day - timedelta(days=args.day.weekday())
            if weekly
            else row["trading_day"] == args.day
        ),
        "fund_lineage_public_row_mismatch",
    )
    evidence, gaps, diagnostics = {}, [], []
    originals, source, metadata, selected_metadata = [], None, {}, {}
    try:
        _metadata(conn, row, args.period, args.as_of, evidence)
        if evidence["publication_state"]["decision"] not in ("publish", "restore"):
            return None
        detail = evidence["detail"]
        row_with_evidence = dict(row, extra=detail["extra"])
        first = row.get("first_available_at")
        if weekly:
            require(
                first is not None and first <= row["available_at"],
                "fund_source_publication_clock_mismatch",
            )
        if weekly and first < row["available_at"]:
            source, evidence["source_publication"] = _weekly_source(
                conn, evidence["schema"], row_with_evidence
            )
        else:
            source = dict(
                row, provenance=detail["provenance"], ordinal=detail["ordinal"]
            )
        originals, gaps = _originals(
            row_with_evidence,
            source,
            args.period,
            args.archive_root,
            verify=args.verify_originals,
        )
        metadata = _version(conn, evidence["schema"], source["version_identity"])
        selected_metadata = (
            metadata
            if source["version_identity"] == row["version_identity"]
            else _version(conn, evidence["schema"], row["version_identity"])
        )
        if not metadata.get("batch_id"):
            gaps.append("canonical_batch_identity_missing")
    except psycopg.Error as error:
        gaps.append("fund_lineage_metadata_unavailable")
        diagnostics.append(
            dict(exception_class=type(error).__name__, sqlstate=error.sqlstate)
        )
    except ContractError as error:
        gaps.append(error.args[0])
    except _INVALID:
        gaps.append("fund_lineage_metadata_invalid")
    if weekly and source and source["available_at"] != row["first_available_at"]:
        state = "fund_source_publication_evidence_missing"
        if state not in gaps:
            gaps.append(state)
        for original in originals:
            if original["record_binding"] == "matched":
                original["record_binding"] = state
    bound = bool(originals) and originals[0]["record_binding"] == "matched"
    selector = originals[0]["selector"] if bound else {}
    return dict(
        asset=f"mdf.market.tdx.etf.{args.period}.native",
        key=dict(
            exchange=args.exchange,
            market=row["market"],
            instrument=row["instrument"],
            **(
                {"week_start": row["week_start"]}
                if weekly
                else {"day": row["trading_day"]}
            ),
        ),
        business_row={
            key: row[key]
            for key in (
                "market",
                "instrument",
                "trading_day",
                *[v + "_native" for v in _VALUES],
                "native_price_unit",
                "native_volume_unit",
                "native_amount_unit",
                *(
                    ("week_start", "week_end", "source_native_day", "is_final")
                    if weekly
                    else ()
                ),
            )
        },
        revision=row["version_identity"],
        publication_id=row.get("publication_id")
        or evidence.get("publication", {}).get("identity"),
        publication=evidence.get("publication"),
        publication_state=evidence.get("publication_state"),
        version_available_at=row["available_at"],
        evidence_revision=source["version_identity"] if source else None,
        evidence_publication=evidence.get(
            "source_publication", evidence.get("publication")
        )
        if source
        else None,
        evidence_ordinal=source["ordinal"] if source else None,
        available_at=row.get("first_available_at", row["available_at"]),
        first_available_at=row.get("first_available_at"),
        evidence_available_at=source["available_at"] if source else None,
        batch_id=metadata.get("batch_id") if bound else None,
        version_batch_id=selected_metadata.get("batch_id"),
        evidence_frozen_at=metadata.get("frozen_at"),
        observed_at=None,
        received_at=(
            row["received_at"]
            if weekly
            else datetime.fromisoformat(selector["receipt_received_at"])
        )
        if bound
        else None,
        received_at_raw=selector.get("receipt_received_at"),
        snapshot_summary=dict(
            sha256=row["content_digest"],
            digest_basis="canonical_published_content",
            row_ordinal=evidence.get("detail", {}).get("ordinal"),
        ),
        supporting_evidence=dict(
            schema=evidence.get("schema"),
            source_row_extra=evidence.get("detail", {}).get("extra"),
        ),
        evidence_gaps=gaps,
        evidence_diagnostics=diagnostics,
        originals=originals,
    )
