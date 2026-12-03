"""Read official daily arrangements and separately cutoff-visible trade proofs."""

import json
import re
import struct
import zlib
from base64 import b64decode
from datetime import UTC, date, datetime
from pathlib import Path

from psycopg import sql
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import digest, instant, require
from market_data_foundation.historical.lineage_stock_wire import (
    decode_daily_receipt,
    wire_row_selector,
)
from market_data_foundation.historical.record_lineage import admitted_archive_path
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.historical.tdx_trading_calendar import (
    exchange_supplement,
    notice_windows,
)
from market_data_foundation.runtime.tdx_watchlist import V100_DRIVER_SDK_RELEASE
from market_data_foundation.storage.tdx_daily_pg import PRIMARY_SOURCE
from market_data_foundation.storage.tdx_p0 import member_scope, visible_versions

ASSET = "mdf.market.ashare.trading-calendar"

_BINDING = """SELECT prosrc FROM pg_catalog.pg_proc
WHERE oid=pg_catalog.to_regprocedure('mdf_calendar.days_at(date,date,timestamptz)')
"""
_DAY = """SELECT d.*,p.holidays,p.evidence
FROM mdf_calendar.days_at(%(day)s,%(day)s,%(schedule_cutoff)s) d
LEFT JOIN {s}.p0_trading_calendar p
  ON (p.year,p.available_at)=(d.publication_year,d.available_at)
WHERE (%(revision)s::timestamptz IS NULL OR d.available_at=%(revision)s)
"""
# The API's history store is the cash-equity store, independent of the annual
# calendar namespace. Reuse its correction-aware, source-qualified selection.
_TRADES = (
    visible_versions("trading_day=%(day)s AND " + member_scope(False))
    + """, positive AS (
    SELECT *,count(*) OVER (PARTITION BY market) AS instruments,
           row_number() OVER (PARTITION BY market ORDER BY instrument) AS ordinal
    FROM versions WHERE volume > 0
)
SELECT v.*,e.evidence AS receipts,e.batch_digest,
       e.last_confirmed_at AS batch_observed_at,e.admitted_at AS batch_admitted_at
FROM positive v
LEFT JOIN mdf_tdx_daily.source_refresh_batches e
  ON (e.source,e.batch_id,e.market,e.instrument) =
     (v.source,v.batch_id,v.market,v.instrument)
 AND e.period='1d' AND e.basis='native_projection'
WHERE v.ordinal=1 ORDER BY v.market
"""
)
_MARKETS = {0: "sz", 1: "sh", 2: "bj"}
_VALUES = {
    "Open": "open",
    "High": "high",
    "Low": "low",
    "Close": "close",
    "Volume": "volume",
    "Amount": "amount",
}


def _clock(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return (
        value if isinstance(value, datetime) and value.utcoffset() is not None else None
    )


def _schema(cursor):
    row = cursor.execute(_BINDING).fetchone()
    # PL/pgSQL table references have no pg_depend table binding. Inspect the
    # installed function body; never assume the production or isolated schema.
    bindings = set(
        re.findall(
            r'\bFROM\s+"?([a-z_][a-z_0-9]*)"?\.p0_trading_calendar\b',
            row["prosrc"] if row else "",
            re.IGNORECASE,
        )
    )
    require(len(bindings) == 1, "calendar_reader_binding_not_unique")
    schema = bindings.pop()
    require(
        schema == "mdf_tdx_daily"
        or re.fullmatch(r"mdf_tdx_p0_test_[a-f0-9]{12}", schema),
        "calendar_reader_binding_invalid",
    )
    return schema


def _read(locator, roots):
    if not isinstance(locator, (str, Path)):
        return "metadata_missing", None
    path = admitted_archive_path(locator, roots)
    if path is None:
        return "locator_not_admitted", None
    try:
        if not path.is_file():
            return "original_unavailable", None
        return "available", path.read_bytes()
    except OSError:
        return "original_unavailable", None


def _notice(proof, *, role, pointer, row, roots):
    selector = dict(
        evidence_json_pointer=pointer,
        day=row["day"],
        publication_year=row["publication_year"],
        source_url=proof.get("url"),
        received_at=_clock(proof.get("received_at")),
        published_on=proof.get("published_on"),
        windows=proof.get("windows", proof.get("holiday_windows")),
        applicability=(
            dict(
                year=row["publication_year"],
                spill_dates=[
                    d
                    for d in row.get("holidays") or []
                    if d.year < row["publication_year"]
                ],
            )
            if role == "annual_notice"
            else dict(windows=proof.get("windows"), basis="amendment_windows")
        ),
        projection="notice_windows+year_sessions+calendar_with_supplements",
    )
    received = selector["received_at"]
    if received is not None and received > row["available_at"]:
        status, raw = "receipt_after_publication", None
    else:
        status, raw = _read(proof.get("path"), roots)
    if raw is not None:
        selector["file_byte_range"] = [0, len(raw)]
        if digest(raw) != proof.get("sha256"):
            status = "digest_mismatch"
        else:
            try:
                if role == "annual_notice":
                    parsed = {
                        name: [d.isoformat() for d in window]
                        for name, window in notice_windows(
                            raw,
                            row["publication_year"],
                            exchange=row["source"] == "sse_annual_notice",
                        ).items()
                    }
                    status = (
                        "matched"
                        if parsed == proof.get("holiday_windows")
                        else "projection_mismatch"
                    )
                else:
                    parsed = exchange_supplement(
                        raw, row["publication_year"], proof["url"]
                    )
                    status = (
                        "matched"
                        if all(proof.get(k) == v for k, v in parsed.items())
                        else "projection_mismatch"
                    )
            except KeyError, ValueError, TypeError, UnicodeError:
                status = "original_format_invalid"
    selector["record_check"] = status
    return dict(
        backend="local",
        locator=proof.get("path"),
        sha256=proof.get("sha256"),
        role=role,
        record_binding=status,
        representation="bytes",
        selector=selector,
    )


def _notices(row, roots):
    proof = row.get("evidence") or {}
    originals = []
    gaps = []
    if any(proof.get(k) for k in ("path", "sha256", "url")):
        originals.append(
            _notice(proof, role="annual_notice", pointer="", row=row, roots=roots)
        )
    else:
        gaps.append(dict(role="annual_notice", state="no_original_metadata"))
    # Keep every applied amendment as a dependency of the annual projection,
    # with its actual windows, rather than claiming each applies to this day.
    applied = dict.fromkeys(proof.get("applied_supplements") or ())
    described = set()
    for index, supplement in enumerate(proof.get("supplements") or ()):
        if isinstance(supplement, dict) and supplement.get("url") in applied:
            described.add(supplement["url"])
            originals.append(
                _notice(
                    supplement,
                    role="exchange_supplement",
                    pointer=f"/supplements/{index}",
                    row=row,
                    roots=roots,
                )
            )
    gaps.extend(
        dict(role="exchange_supplement", state="no_original_metadata", source_url=url)
        for url in applied
        if url not in described
    )
    return originals, gaps


def _retained_receipts(witnesses, roots):
    """Find only ledger-digested stock receipts under explicitly admitted roots."""
    wanted = {
        p.get("line_sha256")
        for witness in witnesses
        for p in witness.get("receipts") or []
        if isinstance(p, dict)
        and isinstance(p.get("line_sha256"), str)
        and re.fullmatch(r"[a-f0-9]{64}", p["line_sha256"])
    }
    names = {
        w["batch_id"][3:] + ".json"
        for w in witnesses
        if re.fullmatch(r"p0-[a-f0-9]{32}", w.get("batch_id") or "")
    }
    found = {}
    if not wanted:
        return found
    for root in roots:
        try:
            root = Path(root).resolve()
        except OSError, RuntimeError:
            continue
        paths = (
            [root]
            if root.is_file()
            else (path for name in names for path in root.rglob(name))
        )
        for path in paths:
            admitted = admitted_archive_path(path, roots)
            if admitted is None:
                continue
            try:
                if not admitted.is_file() or admitted.stat().st_size > 2**23:
                    continue
                raw = admitted.read_bytes()
            except OSError:
                continue
            sha = digest(raw)
            if sha in wanted:
                found[sha] = (str(admitted), raw)
                if wanted <= found.keys():
                    return found
    return found


def _trade_original(witness, proof, retained):
    sha = proof.get("line_sha256")
    original = retained.get(sha) if isinstance(sha, str) else None
    if original is None:
        return None
    locator, raw = original
    try:
        receipt = json.loads(raw)
        request = receipt["request"]
        require(
            witness["source"] == PRIMARY_SOURCE
            and receipt["classification"] == "retained_raw"
            and receipt.get("sdk_release", V100_DRIVER_SDK_RELEASE)
            == V100_DRIVER_SDK_RELEASE
            and request["operation"] == "GetKline"
            and request.get("period", 9) == 9
            and witness["batch_id"] == "p0-" + request["id"]
            and (request["market"], request["code"])
            == (witness["market"], witness["instrument"])
            and _clock(receipt["received_at"]) == witness["received_at"]
            and _clock(proof["received_at"]) == witness["received_at"]
            and witness["received_at"] <= witness["available_at"],
            "calendar_trade_receipt_binding",
        )
        require(
            digest(b64decode(receipt["request_wire"], validate=True))
            == proof["request_sha256"]
            and digest(b64decode(receipt["response_wire"], validate=True))
            == proof["wire_sha256"]
            and digest(encoded(receipt["source_projection"]))
            == proof["projection_sha256"],
            "calendar_trade_receipt_digest",
        )
        # The Type9 reader independently binds the exact request bytes, bounded
        # response frame, timestamp, and all native values to the projection.
        decoded = decode_daily_receipt(receipt)
        matches = [
            index
            for index, item in enumerate(decoded)
            if date.fromisoformat(item["value"]["Time"][:10]) == witness["trading_day"]
        ]
        require(len(matches) == 1, "calendar_trade_business_row_missing_or_ambiguous")
        (index,) = matches
        bar = decoded[index]["value"]
        require(
            all(bar[key] == witness[column] for key, column in _VALUES.items()),
            "calendar_trade_business_values",
        )
        positions = wire_row_selector(receipt, raw, decoded, index)
        bar_bytes = encoded(receipt["source_projection"]["List"][index])
        start = raw.find(bar_bytes)
        if start >= 0 and raw.find(bar_bytes, start + 1) < 0:
            positions["row_file_byte_range"] = [start, start + len(bar_bytes)]
        return dict(
            backend="local",
            locator=locator,
            sha256=proof["line_sha256"],
            role="positive_trade_witness",
            record_binding="matched",
            representation="bytes",
            selector=dict(
                json_pointer=f"/source_projection/List/{index}",
                file_byte_range=[0, len(raw)],
                request_index=proof.get("request_index"),
                request_id=request.get("id"),
                peer=receipt.get("peer"),
                request_sha256=proof["request_sha256"],
                wire_sha256=proof["wire_sha256"],
                projection_sha256=proof["projection_sha256"],
                received_at=witness["received_at"],
                receipt_received_at=receipt["received_at"],
                source=witness["source"],
                batch_id=witness["batch_id"],
                available_at=witness["available_at"],
                market=witness["market"],
                instrument=witness["instrument"],
                trading_day=witness["trading_day"],
                wire_check="request_response_identity_and_count",
                record_check="matched_business_projection",
                **positions,
            ),
        )
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        IndexError,
        struct.error,
        zlib.error,
    ):
        return None


def lookup_calendar_day(conn, *, day, cutoff, revision=None, archive_roots=()):
    """Trace the installed ``mdf_calendar.days_at`` row, plus API trade evidence.

    The caller owns the REPEATABLE READ READ ONLY transaction. ``revision`` is
    the existing annual ``available_at`` timestamp, normalized to UTC in output;
    the annual primary key is (publication_year, available_at), not a UUID.
    Pinning replays the schedule at that instant, while trade evidence remains
    bounded by ``cutoff`` and is reported separately.
    An unpublished year with visible trades retains its observed-only status.
    Byte ranges are zero-based, half-open in the retained file's byte space.
    No job/recheck identity or time is substituted for a publication or receipt.
    """
    instant(cutoff)
    day = day if type(day) is date else date.fromisoformat(day)
    require(date(1990, 1, 1) <= day <= date(2100, 12, 31), "calendar_range")
    pinned = _clock(revision) if revision is not None else None
    require(revision is None or pinned is not None, "calendar_revision_timestamp")
    if pinned is not None and pinned > cutoff:
        return None
    roots = tuple(archive_roots)
    with conn.cursor(row_factory=dict_row) as cursor:
        schema = _schema(cursor)
        row = cursor.execute(
            sql.SQL(_DAY).format(s=sql.Identifier(schema)),
            dict(
                day=day,
                schedule_cutoff=pinned or cutoff,
                revision=pinned,
            ),
        ).fetchone()
        if row is None or (pinned is not None and row["available_at"] is None):
            return None
        witnesses = cursor.execute(
            _TRADES, dict(day=day, cutoff=cutoff, snapshot=None)
        ).fetchall()
    at = row["available_at"]
    if at is None and not witnesses:
        return None
    originals, notice_gaps = _notices(row, roots) if at is not None else ([], [])
    notice_metadata = bool(originals)
    retained = _retained_receipts(witnesses, roots)
    for witness in witnesses:
        witness["original_state"] = "receipt_not_located"
        witness["retained_receipts"] = []
        for proof in witness.get("receipts") or []:
            if not isinstance(proof, dict):
                continue
            sha = proof.get("line_sha256")
            if isinstance(sha, str) and sha in retained:
                witness["retained_receipts"].append(
                    dict(locator=retained[sha][0], sha256=sha)
                )
                witness["original_state"] = "receipt_binding_unproven"
            original = _trade_original(witness, proof, retained)
            if original:
                originals.append(original)
                witness["original_state"] = "receipt_located"
    counts = {_MARKETS[w["market"]]: w["instruments"] for w in witnesses}
    proof = row.get("evidence") or {}
    return dict(
        asset=ASSET,
        key=dict(day=day),
        revision=at.astimezone(UTC).isoformat(timespec="microseconds") if at else None,
        revision_basis="p0_trading_calendar.available_at",
        publication_id=dict(year=row["publication_year"], available_at=at)
        if at
        else None,
        publication_relation=f"{schema}.p0_trading_calendar",
        batch_id=None,
        observed_at=None,
        received_at=_clock(proof.get("received_at")),
        available_at=at,
        calendar_row={
            k: row[k]
            for k in (
                "day",
                "is_open",
                "reason",
                "evidence_state",
                "publication_year",
                "source",
            )
        },
        schedule_source="mdf_calendar.days_at(date,date,timestamptz)",
        history_source="mdf_tdx_daily published positive-volume cash-equity versions",
        history_as_of=cutoff,
        history_state=(
            "CONFIRMED_OPEN"
            if row["is_open"] is True
            else "PLANNED_CLOSED_WITH_TRADES"
            if row["is_open"] is False
            else "OBSERVED_OPEN_NO_PLAN"
        )
        if counts
        else "UNVERIFIED",
        markets_with_positive_volume=counts,
        trade_witnesses=witnesses,
        evidence_gaps=(
            notice_gaps
            + [
                dict(
                    role="positive_trade_witness",
                    market=w["market"],
                    instrument=w["instrument"],
                    batch_id=w["batch_id"],
                    state=w["original_state"],
                )
                for w in witnesses
                if w["original_state"] != "receipt_located"
            ]
        ),
        annual_evidence=proof,
        originals_state="notice_metadata_retained"
        if notice_metadata
        else "no_original_metadata"
        if at is not None
        else "no_schedule_publication",
        originals=originals,
    )
