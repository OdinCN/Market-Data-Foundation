"""Published ordinary daily facts, with optional evidence isolated by savepoints."""

import re
from datetime import date, datetime
from decimal import Decimal

import psycopg
from psycopg import sql
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.lineage_board_daily_originals import (
    INVALID,
    retained_originals,
)
from market_data_foundation.historical.lineage_market_board import _code, _identity
from market_data_foundation.historical.tdx_board_kline_contract import DEFINITION

_SIGNATURE = "mdf_sector.daily_at(timestamptz,text,date,date,text,text,date)"
# Only this explicit public selection failure means an invisible pinned version.
_INVISIBLE = "sector_snapshot_not_visible"
_PUBLIC = """
    SELECT * FROM mdf_sector.daily_at(
        %(cutoff)s,%(identity)s,%(day)s,%(day)s,NULL,%(revision)s,NULL
    ) LIMIT 2
"""
_STATISTICS = """
    SELECT 1 FROM mdf_sector.members_at(%(cutoff)s,'statistics',NULL,NULL)
    WHERE sector_id=%(native_identity)s OR code=%(code)s
       OR sector_id=%(identity)s LIMIT 1
"""
_DETAIL = """
    SELECT p.value, e.snapshot_id,e.available_at,e.source_observed_at,e.prepared_at,
           e.category,e.source,
           e.original_snapshot_id,e.artifact,e.raw_sha256,
           COALESCE(e.proofs,l.payload->'proofs') AS proofs,
           encode(sha256(convert_to(l.payload::text,'UTF8')),'hex') AS snapshot_sha256,
           ARRAY(SELECT o.ordinal FROM {s}.sector_daily_member o
                 WHERE o.snapshot_id=e.original_snapshot_id AND o.bar_id=m.bar_id
                   AND o.legacy_id=m.legacy_id AND o.trading_day=m.trading_day
                 ORDER BY o.ordinal) AS original_ordinals
    FROM {s}.sector_daily_member m
    JOIN {s}.sector_daily_projection p USING(snapshot_id,ordinal)
    JOIN {s}.sector_daily_release e ON e.snapshot_id=m.evidence_snapshot_id
    LEFT JOIN {s}.live_sectors l ON l.identity=e.original_snapshot_id
    WHERE m.snapshot_id=%(version)s AND m.ordinal=%(ordinal)s
      AND m.legacy_id=%(legacy)s AND m.trading_day=%(day)s
"""
# A job/receipt is supplementary attribution, never a second fact selector.
# No path-derived request IDs or hard-coded storage namespace are involved.
_BATCH = """
    SELECT j.request_id::text AS batch_id,j.job->'provenance' AS provenance
    FROM {s}.live_jobs j
    WHERE j.kind='sector-daily' AND j.job->>'state'='COMPLETE'
      AND j.job->'versions' ? %(version)s
      AND j.job->>'publication_request_id'=j.request_id::text
      AND (j.job->>'new_versions')::integer>0
      AND (j.job#>>'{{provenance,normalized_at}}')::timestamptz=%(available)s
      AND j.job#>>'{{provenance,artifact}}'=%(artifact)s
      AND j.job#>>'{{provenance,raw_sha256}}'=%(sha)s
    UNION ALL
    SELECT r.request_id,r.result->'provenance'
    FROM {s}.sector_daily_receipt r
    WHERE r.result->'versions' ? %(version)s
      AND r.result->>'publication_request_id'=r.request_id
      AND encode(sha256(convert_to(
          '["tdx-board-daily",' || to_json(r.request_id)::text || ','
          || to_json(%(category)s::text)::text || ']', 'UTF8')), 'hex')=%(version)s
"""


def _fetch(conn, query, params, schema=None):
    with conn.cursor(row_factory=dict_row) as cursor:
        if schema is not None:
            query = sql.SQL(query).format(s=sql.Identifier(schema))
        return cursor.execute(query, params).fetchall()


def _schema(conn):
    rows = _fetch(
        conn,
        "SELECT prosrc FROM pg_catalog.pg_proc WHERE oid=to_regprocedure(%s)",
        (_SIGNATURE,),
    )
    bindings = set(
        re.findall(
            r'"?([a-z_][a-z_0-9]*)"?\.sector_daily_release_at\b',
            rows[0]["prosrc"] if len(rows) == 1 else "",
        )
    )
    require(len(bindings) == 1, "board_daily_public_binding_required")
    return validate_schema(bindings.pop())


def _detail(conn, row):
    with conn.transaction():
        schema = _schema(conn)
        rows = _fetch(
            conn,
            _DETAIL,
            dict(
                version=row["snapshot_id"],
                ordinal=row["ordinal"],
                legacy=row["legacy_id"],
                day=row["trading_day"],
            ),
            schema,
        )
        require(len(rows) == 1, "board_daily_metadata_missing_or_ambiguous")
        detail = rows[0]
        value = detail["value"]
        require(
            detail["snapshot_id"] == row["evidence_snapshot_id"]
            and detail["available_at"] == row["evidence_available_at"]
            and detail["source_observed_at"] == row["batch_observed_at"]
            and detail["source"] == row["source"]
            and detail["raw_sha256"] == row["evidence_sha256"]
            and (
                detail["artifact"]
                or "legacy-sector-snapshot:" + detail["original_snapshot_id"]
            )
            == row["evidence_ref"]
            and value["quote_code"] == row["quote_code"]
            and value["sector_id"] == row["legacy_id"]
            and value["trading_day"] == row["trading_day"].isoformat()
            and all(
                value[k] == row[k + "_native"] for k in ("open", "high", "low", "close")
            )
            and all(
                value.get(k + "_native", value.get(k)) == row[k + "_native"]
                for k in ("volume", "amount")
            ),
            "board_daily_metadata_row_mismatch",
        )
        return schema, detail


def lookup_daily(conn, args):
    """The CLI owns one read-only repeatable-read snapshot; no provider is used."""
    instant(args.as_of)
    _code(args.code)
    require(
        type(args.day) is date and date(1990, 1, 1) <= args.day <= date(2100, 12, 31),
        "board_daily_day",
    )
    identity = args.code if args.code.startswith("tdx:") else None
    native = "tdx:board:sh:" + args.code[-6:]
    if args.code.startswith("sh"):
        identity = native
    if args.sector_id is not None:
        _identity(args.sector_id)
        require(identity in (None, args.sector_id), "board_daily_identity_conflict")
        require(args.sector_id[-6:] == args.code[-6:], "board_daily_identity_conflict")
        identity = args.sector_id
    identity = identity or native
    require(
        args.revision is None or isinstance(args.revision, str) and args.revision,
        "revision_invalid",
    )
    params = dict(
        cutoff=args.as_of,
        identity=identity,
        native_identity=native,
        code=args.code[-6:],
        day=args.day,
        revision=args.revision,
    )
    if _fetch(conn, _STATISTICS, params):
        return None
    try:
        with conn.transaction():
            rows = _fetch(conn, _PUBLIC, params)
    except RaiseException as error:
        if args.revision is not None and error.diag.message_primary == _INVISIBLE:
            return None
        raise
    if not rows:
        return None
    require(len(rows) == 1, "board_daily_business_key_ambiguous_use_sector_id")
    row = dict(rows[0])
    for name in ("open", "high", "low", "close", "volume", "amount"):
        value = row[name + "_native"]
        if (
            isinstance(value, Decimal)
            and value.is_finite()
            and value == value.to_integral()
        ):
            row[name + "_native"] = int(value)
    require(
        row["sector_id"] == native
        and identity in (row["sector_id"], row["legacy_id"])
        and row["quote_code"] == "sh" + params["code"]
        and row["trading_day"] == args.day
        and row["available_at"] <= args.as_of
        and row["evidence_available_at"] <= args.as_of
        and (args.revision is None or row["snapshot_id"] == args.revision),
        "board_daily_public_row_mismatch",
    )
    require(
        row["category"] in {"industry", "concept", "style", "region"}
        and re.fullmatch(
            r"tdx:(?:industry|concept|style|region):[a-z0-9_.-]{1,80}:[0-9]{6}",
            row["legacy_id"],
        )
        and row["legacy_id"][-6:] == params["code"],
        "board_daily_ordinary_identity_required",
    )
    fact = dict(
        asset=DEFINITION.identity,
        key=dict(code=row["sector_id"], day=row["trading_day"]),
        business_row=row,
        revision=row["snapshot_id"],
        publication_id=row["evidence_snapshot_id"],
        version_available_at=row["available_at"],
        available_at=row["evidence_available_at"],
        evidence_revision=row["evidence_snapshot_id"],
        observed_at=row["batch_observed_at"],
        received_at=row["bar_received_at"],
        persisted_received_at=row["bar_received_at"],
        received_at_raw=None,
        evidence_frozen_at=None,
        batch_id=None,
        snapshot_summary=None,
        originals=[],
        evidence_gaps=[],
        evidence_diagnostics=[],
        provider_requests=0,
        local_only=True,
    )
    try:
        schema, detail = _detail(conn, row)
        fact["evidence_frozen_at"] = detail["prepared_at"]
        if detail["snapshot_sha256"]:
            fact["snapshot_summary"] = dict(
                revision=detail["original_snapshot_id"],
                sha256=detail["snapshot_sha256"],
                digest_basis="postgres_jsonb_text_utf8",
                row_ordinals=detail["original_ordinals"],
            )
        # Attribution is optional even when the core evidence tables are readable.
        try:
            with conn.transaction():
                batches = _fetch(
                    conn,
                    _BATCH,
                    dict(
                        version=detail["snapshot_id"],
                        available=detail["available_at"],
                        artifact=detail["artifact"],
                        sha=detail["raw_sha256"],
                        category=detail["category"],
                    ),
                    schema,
                )
            unique = {b["batch_id"] for b in batches}
            require(len(unique) <= 1, "board_daily_batch_ambiguous")
            if unique:
                fact["batch_id"] = unique.pop()
            else:
                fact["evidence_gaps"].append("board_daily_batch_identity_missing")
        except psycopg.Error as error:
            fact["evidence_gaps"].append("board_daily_batch_metadata_unavailable")
            fact["evidence_diagnostics"].append(
                dict(
                    exception_class=type(error).__name__,
                    sqlstate=error.sqlstate,
                )
            )
        except INVALID as error:
            fact["evidence_gaps"].append(
                error.args[0]
                if isinstance(error, ContractError)
                else "board_daily_batch_metadata_invalid"
            )
        fact["originals"], gaps = retained_originals(
            row,
            detail,
            roots=args.archive_root,
            verify=args.verify_originals,
        )
        fact["evidence_gaps"].extend(gaps)
        bound = next(
            (o for o in fact["originals"] if o["record_binding"] == "matched"), None
        )
        if bound:
            fact["received_at_raw"] = bound["selector"]["receipt_received_at"]
            if fact["received_at"] is None:
                fact["received_at"] = datetime.fromisoformat(fact["received_at_raw"])
        elif any(o["record_binding"] == "snapshot_only" for o in fact["originals"]):
            fact["batch_id"] = None
    except psycopg.Error as error:
        fact["evidence_gaps"].append("board_daily_metadata_unavailable")
        fact["evidence_diagnostics"].append(
            dict(
                exception_class=type(error).__name__,
                sqlstate=error.sqlstate,
            )
        )
    except INVALID as error:
        fact["evidence_gaps"].append(
            error.args[0]
            if isinstance(error, ContractError)
            else "board_daily_metadata_invalid"
        )
    return fact
