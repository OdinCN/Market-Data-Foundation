"""Bind public weekly facts to retained acquisitions in the caller's snapshot.

Only mdf_stock.weekly_at selects publications/business rows. Backing relations
and canonical records supplement evidence; failures there never erase a fact.
No provider, archive service, private reader or independent connection is used.
"""

import json
import re
import struct
import zlib
from datetime import date, timedelta
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from market_data_foundation.canonical.codec import loads
from market_data_foundation.canonical.model import (
    AcquisitionOccurrence,
    ContractError,
    DatasetVersion,
    Decision,
    Key,
    Kind,
    Publication,
    digest,
    require,
)
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    decode_stock_weekly_capture,
    exact_time,
    postgres_receipt_time,
)
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    encode_stock_weekly as _encoded,
)
from market_data_foundation.historical.lineage_stock_wire import wire_row_selector
from market_data_foundation.historical.record_lineage import admitted_archive_path
from market_data_foundation.historical.tdx_p0_jobs import MARKETS
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.historical.tdx_roster_verification import receipt_time
from market_data_foundation.historical.tdx_stock_weekly_postgres import (
    PostgresStockWeekly,
)
from market_data_foundation.storage.tdx_stock_weekly_projection import BINDING

ASSET = "mdf.market.tdx.stock.weekly.native"
_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_SHA = re.compile(r"[0-9a-f]{64}")
_INVALID = (ValueError, KeyError, TypeError, AttributeError, struct.error, zlib.error)
_BINDING = """SELECT pg_get_functiondef(
    'mdf_stock.weekly_at(timestamptz,integer,text,date,date,text,integer,integer)'
    ::regprocedure) AS definition"""
_DETAIL = """
    SELECT b.*,p.publication_id,p.decision_at,p.usable_at{clocks},
           cp.payload AS publication_payload
    FROM {s}.weekly_bar b CROSS JOIN LATERAL (
        SELECT * FROM {s}.{visible}
        WHERE family='stock' AND version_identity=b.version_identity
          AND usable_at=%(selected_at)s AND usable_at<=%(cutoff)s
        ORDER BY decision_at,publication_id LIMIT 1
    ) p JOIN {s}.publications cp ON cp.identity=p.publication_id
    WHERE b.family='stock' AND b.version_identity=%(version)s AND b.ordinal=%(ordinal)s
    LIMIT 2
"""
_SOURCE = """
    SELECT earlier.version_identity,earlier.ordinal,p.publication_id,p.usable_at,
           r.content_digest,
           count(*) OVER (PARTITION BY earlier.version_identity,p.publication_id)
             AS row_choices
    FROM {s}.weekly_bar earlier
    JOIN {s}.{visible} p USING(family,version_identity)
    JOIN {s}.weekly_release r USING(family,version_identity)
    WHERE earlier.family='stock' AND earlier.market=%(market)s
      AND earlier.instrument=%(instrument)s AND earlier.trading_day=%(day)s
      AND earlier.source_native_day=%(source_day)s
      AND earlier.week_start=%(week_start)s AND earlier.week_end=%(week_end)s
      AND earlier.received_at=%(received_at)s
      AND earlier.extra::jsonb=%(extra)s::jsonb
      AND (earlier.open,earlier.high,earlier.low,earlier.close,
           earlier.volume,earlier.amount)=(%(open)s,%(high)s,%(low)s,%(close)s,
                                         %(volume)s,%(amount)s)
      AND p.usable_at<=%(selected_at)s {source_gate}
    ORDER BY p.usable_at,earlier.version_identity COLLATE "C",
             p.decision_at,p.publication_id LIMIT 1
"""


def _schema(cursor):
    definition = cursor.execute(_BINDING).fetchone()["definition"]
    matches = BINDING.findall(definition)
    require(len(matches) == 1, "stock_weekly_binding_not_unique")
    schema, function = matches[0]
    return sql.Identifier(schema), function == "stock_weekly_facts_at"


def _record(cursor, schema, key, cls):
    rows = cursor.execute(
        sql.SQL("""SELECT payload FROM {s}.records
                   WHERE kind=%s AND identity=%s AND revision=%s""").format(s=schema),
        (key.kind.value, key.identity, key.revision),
    ).fetchall()
    require(len(rows) == 1, "stock_weekly_canonical_record_missing_or_ambiguous")
    value = loads(rows[0]["payload"])
    require(isinstance(value, cls) and value.key == key, "stock_weekly_record_identity")
    return value


def _metadata(conn, row, cutoff, evidence):
    # A savepoint contains SQL permission/schema failures inside the existing
    # repeatable-read read-only transaction. It does not choose another snapshot.
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        schema, checked = _schema(cursor)
        if checked:
            checked = cursor.execute(
                "SELECT has_table_privilege(%s, 'SELECT') AS admitted",
                (schema.as_string() + ".stock_weekly_visible_publication",),
            ).fetchone()["admitted"]
        visible = sql.SQL(
            "stock_weekly_visible_publication" if checked else "weekly_publication"
        )
        rows = cursor.execute(
            sql.SQL(_DETAIL).format(
                s=schema,
                visible=visible,
                clocks=sql.SQL(
                    ",p.logical_usable_at,p.commit_required" if checked else ""
                ),
            ),
            dict(
                cutoff=cutoff,
                selected_at=row["snapshot_available_at"],
                version=row["version_identity"],
                ordinal=row["ordinal"],
            ),
        ).fetchall()
        require(len(rows) == 1, "stock_weekly_metadata_missing_or_ambiguous")
        detail = rows[0]
        publication = loads(detail["publication_payload"])
        marked = detail.get("commit_required", False)
        logical = detail.get("logical_usable_at", detail["usable_at"])
        require(
            isinstance(publication, Publication)
            and publication.key == Key(Kind.PUBLICATION, detail["publication_id"])
            and publication.request.version
            == Key(Kind.VERSION, row["version_identity"])
            and publication.request.decision in (Decision.PUBLISH, Decision.RESTORE)
            and publication.decision_at == detail["decision_at"] <= cutoff
            and publication.stock_weekly_commit_required is marked
            and publication.usable_at == logical
            and publication.usable_at
            <= detail["usable_at"]
            == row["snapshot_available_at"]
            <= cutoff
            and (
                publication.request.effective_at is None
                or publication.request.effective_at <= cutoff
            ),
            "stock_weekly_publication_identity",
        )
        detail["publication"] = dict(
            decision=publication.request.decision,
            decision_at=publication.decision_at,
            usable_at=publication.usable_at,
            effective_at=publication.request.effective_at,
        )
        if marked:
            detail["publication"]["checked_available_at"] = detail["usable_at"]
        require(
            all(detail[k] == row[k] for k in ("market", "instrument", "trading_day"))
            and all(detail[k] == row[k + "_native"] for k in _FIELDS)
            and detail["source_native_day"] == row["source_trading_day"]
            and detail["received_at"] == row["received_at"]
            and detail["week_start"] == row["week_start"]
            and detail["week_end"] == row["week_end"],
            "stock_weekly_metadata_row_mismatch",
        )
        extra = detail["extra"]
        require(
            extra["raw_sha256"] == row["raw_sha256"]
            and extra["received_at"] == row["received_at_raw"],
            "stock_weekly_metadata_receipt_mismatch",
        )
        evidence["detail"] = detail
        source = cursor.execute(
            sql.SQL(_SOURCE).format(
                s=schema,
                visible=visible,
                source_gate=sql.SQL(
                    "AND earlier.is_final IS NOT DISTINCT FROM %(is_final)s"
                    if marked
                    else "AND NOT p.commit_required"
                    if checked
                    else ""
                ),
            ),
            dict(
                market=row["market"],
                instrument=row["instrument"],
                day=row["trading_day"],
                source_day=row["source_trading_day"],
                week_start=row["week_start"],
                week_end=row["week_end"],
                received_at=row["received_at"],
                is_final=row["is_final"],
                extra=json.dumps(extra),
                selected_at=row["snapshot_available_at"],
                **{k: row[k + "_native"] for k in _FIELDS},
            ),
        ).fetchone()
        require(source is not None, "stock_weekly_source_publication_missing")
        require(source["row_choices"] == 1, "stock_weekly_source_row_ambiguous")
        require(
            source["usable_at"] == row["first_available_at"],
            "stock_weekly_source_publication_clock",
        )
        evidence["source"] = source
        version = _record(
            cursor,
            schema,
            Key(Kind.VERSION, source["version_identity"]),
            DatasetVersion,
        )
        require(
            version.definition == Key(Kind.DEFINITION, ASSET, "r1")
            and version.mapping == "stock-weekly"
            and version.content_digest == source["content_digest"]
            and len(version.acquisitions) == 1,
            "stock_weekly_acquisition_evidence_missing",
        )
        acquisition = _record(
            cursor, schema, version.acquisitions[0], AcquisitionOccurrence
        )
        require(
            acquisition.run == version.run
            and acquisition.binding == version.binding
            and acquisition.mapping == version.mapping
            and acquisition.terminal_result == "success"
            and acquisition.external_receipt,
            "stock_weekly_acquisition_identity",
        )
    return acquisition


def _read(path, roots):
    require(bool(roots), "archive_roots_required")
    admitted = admitted_archive_path(path, roots)
    require(admitted is not None, "locator_not_admitted")
    try:
        require(admitted.is_file(), "original_unavailable")
        return admitted.read_bytes()
    except OSError:
        raise ContractError("original_unavailable") from None


def _bind(raw, row, extra):
    matches, offset = [], 0
    for number, line in enumerate(raw.splitlines(keepends=True)):
        capture = json.loads(line)
        if digest(_encoded(capture)) == row["raw_sha256"]:
            matches.append((number, offset, line.rstrip(b"\r\n"), capture))
        offset += len(line)
    require(len(matches) == 1, "stock_weekly_capture_missing_or_ambiguous")
    number, offset, line, capture = matches[0]
    require(
        capture["received_at"] == row["received_at_raw"] == extra["received_at"]
        and postgres_receipt_time(capture["received_at"]) == row["received_at"]
        and exact_time(capture["received_at"])
        <= exact_time(row["first_available_at"].isoformat()),
        "stock_weekly_receipt_clock",
    )
    decoded = decode_stock_weekly_capture(
        capture,
        row["market"],
        row["instrument"],
        extra["source_request_offset"],
        extra["source_count"],
    )
    source_day = row["source_trading_day"]
    require(source_day is not None, "stock_weekly_source_day_missing")
    # A unique source date alone is insufficient if two native rows belong to
    # the same week. Bind the sole trading-week row, then its exact native date.
    indices = [
        i
        for i, item in enumerate(decoded)
        if row["week_start"]
        <= date.fromisoformat(item["value"]["Time"][:10])
        <= row["week_end"]
    ]
    require(len(indices) == 1, "stock_weekly_business_row_missing_or_ambiguous")
    index = indices[0]
    require(
        decoded[index]["value"]["Time"][:10] == source_day.isoformat()
        and row["week_start"] <= source_day <= row["week_end"]
        and row["trading_day"] == row["week_end"]
        and all(
            type(row[k + "_native"]) is int
            and decoded[index]["value"][k.title()] == row[k + "_native"]
            for k in _FIELDS
        ),
        "stock_weekly_business_values",
    )
    selector = wire_row_selector(capture, line, decoded, index)
    for value in selector.values():
        value["file_byte_range"] = [v + offset for v in value["file_byte_range"]]
    return dict(
        jsonl_line=number,
        json_pointer=f"/source_projection/List/{index}",
        receipt_file_byte_range=[offset, offset + len(line)],
        receipt_sha256=row["raw_sha256"],
        receipt_digest_basis="canonical_capture_json_utf8",
        receipt_requested_at=capture["requested_at"],
        receipt_received_at=capture["received_at"],
        request={
            k: capture[k]
            for k in ("operation", "market", "code", "period", "start", "count")
        },
        **selector,
    )


def _original(original, row, extra, acquisition, roots):
    start, count = extra.get("source_request_offset"), extra.get("source_count")
    require(type(start) is int and 0 <= start <= 65535, "stock_weekly_request_offset")
    require(type(count) is int and 1 <= count <= 800, "stock_weekly_request_count")
    code = ("sz", "sh", "bj")[row["market"]] + row["instrument"]
    folder = Path(acquisition.external_receipt) / f"{code}-{start}-main"
    path, checkpoint = folder / "capture.jsonl", folder / "complete.json"
    original["locator"] = str(path)
    receipt = _read(checkpoint, roots)
    metadata = json.loads(receipt)
    sha = metadata["raw_sha256"]
    require(
        isinstance(sha, str) and _SHA.fullmatch(sha), "stock_weekly_file_digest_missing"
    )
    original["sha256"] = sha
    require(
        metadata["mode"] == "stock-week-scope"
        and metadata["arguments"] == [str(start), str(count), code],
        "stock_weekly_checkpoint_identity",
    )
    original["selector"].update(
        checkpoint=str(checkpoint), checkpoint_sha256=digest(receipt)
    )
    raw = _read(path, roots)
    require(digest(raw) == sha, "digest_mismatch")
    original["selector"].update(_bind(raw, row, extra))


def lookup_stock_weekly(
    conn, *, exchange, code, day, cutoff, revision=None, archive_roots=()
):
    """Public publication gates are authoritative; supplement failures are gaps."""
    require(exchange in MARKETS.values(), "stock_exchange_invalid")
    market = next(m for m, name in MARKETS.items() if name == exchange)
    require(isinstance(code, str) and a_share(market, code), "instrument_invalid")
    require(
        type(day) is date and date(1990, 1, 1) <= day <= date(2100, 12, 31),
        "day_invalid",
    )
    cutoff = receipt_time(cutoff)
    require(
        revision is None or isinstance(revision, str) and revision, "revision_invalid"
    )
    reader = PostgresStockWeekly(conn, "mdf_stock")
    try:
        selected = reader.version(cutoff, revision)
        if selected is None:
            return None
        data = reader.bars(
            cutoff,
            selected,
            market,
            code,
            day,
            day,
            latest=False,
            order="desc",
            offset=0,
            limit=2,
        )
        if not data["rows"]:
            return None
        require(
            data["total"] == len(data["rows"]) == 1,
            "stock_weekly_business_row_ambiguous",
        )
        row = dict(data["rows"][0])
        for key in ("trading_day", "week_start", "week_end", "source_trading_day"):
            if isinstance(row.get(key), str):
                row[key] = date.fromisoformat(row[key])
        for key in ("received_at", "first_available_at", "snapshot_available_at"):
            if isinstance(row.get(key), str):
                row[key] = receipt_time(row[key])
        require(
            row["version_identity"] == selected
            and row["market"] == market
            and row["instrument"] == code
            and day - timedelta(days=day.weekday()) == row["week_start"],
            "stock_weekly_public_row_mismatch",
        )
    except psycopg.Error:
        raise ContractError("stock_weekly_public_read_unavailable") from None
    except ContractError:
        raise
    except _INVALID:
        raise ContractError("stock_weekly_public_row_invalid") from None
    original = dict(
        backend="local",
        locator=None,
        sha256=None,
        role="provider_response",
        representation="bytes",
        record_binding="not_checked",
        selector=dict(version_identity=selected, ordinal=row["ordinal"]),
    )
    evidence, acquisition = {}, None
    try:
        acquisition = _metadata(conn, row, cutoff, evidence)
        _original(
            original, row, evidence["detail"]["extra"], acquisition, archive_roots
        )
    except ContractError as error:
        state = error.args[0]
    except psycopg.Error:
        state = "stock_weekly_metadata_unavailable"
    except _INVALID:
        state = "original_format_invalid"
    else:
        state = "matched"
    detail, source = evidence.get("detail", {}), evidence.get("source", {})
    original["record_binding"] = state
    return dict(
        asset=ASSET,
        key=dict(market=market, instrument=code, day=row["trading_day"], period="1w"),
        business_row=row,
        revision=selected,
        publication_id=detail.get("publication_id"),
        publication=detail.get("publication"),
        evidence_revision=source.get("version_identity"),
        evidence_publication_id=source.get("publication_id"),
        evidence_ordinal=source.get("ordinal"),
        batch_id=acquisition.request_identity if acquisition else None,
        observed_at=acquisition.obtained_at if acquisition else None,
        received_at=row["received_at"],
        received_at_raw=row["received_at_raw"],
        available_at=row["first_available_at"],
        version_available_at=row["snapshot_available_at"],
        source_event_time=None,
        snapshot_summary=dict(content_digest=row["content_digest"]),
        evidence_gaps=[] if state == "matched" else [state],
        originals=[original],
    )
