"""Single published ordinary board week, with optional bounded local evidence."""

import argparse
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
    ContractError,
    Key,
    Kind,
    Publication,
    digest,
    instant,
    require,
)
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.lineage_market_board_weekly_wire import (
    REQUEST_FIELDS,
    VALUES,
    bind_capture,
    validate_request,
)
from market_data_foundation.historical.lineage_market_fund import _encoded
from market_data_foundation.historical.record_lineage import bounded_archive_bytes
from market_data_foundation.historical.tdx_board_kline import CATEGORIES
from market_data_foundation.historical.tdx_board_kline_postgres import (
    PostgresBoardKlineStore,
)
from market_data_foundation.historical.tdx_roster_verification import receipt_time

ASSET = "mdf.market.tdx.sector.weekly.native"
_SIGNATURE = (
    "mdf_sector.weekly_at(timestamptz,text,date,date,text,text,integer,integer)"
)
_BUDGET = 32 * 1024**2
_EVENTS = 512
_SHA = re.compile(r"[0-9a-f]{64}")
_INVALID = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
    struct.error,
    zlib.error,
)
_STATE = """
    SELECT identity,version_identity,decision_at,payload AS publication_payload,
           payload::jsonb#>>'{{value,request,value,decision,value}}' AS decision,
           (payload::jsonb#>>'{{value,usable_at,value}}')::timestamptz AS usable_at,
           (payload::jsonb#>>'{{value,request,value,effective_at,value}}')::timestamptz
             AS effective_at
    FROM {s}.publications
    WHERE version_identity=%(version)s AND decision_at<=%(cutoff)s
      AND (payload::jsonb#>>'{{value,usable_at,value}}')::timestamptz<=%(cutoff)s
      AND ((payload::jsonb#>>'{{value,request,value,effective_at,value}}') IS NULL
        OR (payload::jsonb#>>'{{value,request,value,effective_at,value}}')::timestamptz
          <=%(cutoff)s)
    ORDER BY decision_at DESC,identity DESC LIMIT 1
"""
# The installed weekly projection retains publish history. Canonical decisions
# supply withdrawal/restore gates, never business rows or an unpublished head.
_VISIBLE = """
    SELECT p.version_identity
    FROM {s}.weekly_publication p CROSS JOIN LATERAL ({state}) a
    WHERE p.family='sector' AND p.usable_at<=%(cutoff)s
      AND p.decision_at<=%(cutoff)s AND a.decision IN ('publish','restore')
    ORDER BY p.usable_at DESC,p.version_identity COLLATE "C" DESC,
             p.decision_at,p.publication_id LIMIT 1
"""
_DETAIL = """
    SELECT b.*,v.content_digest,c.digest AS stored_content_digest,
           convert_from(c.payload,'UTF8')::jsonb->'provenance' AS provenance
    FROM {s}.weekly_bar b JOIN {s}.weekly_release v USING(family,version_identity)
    JOIN {s}.contents c ON c.version_identity=b.version_identity
    WHERE b.family='sector' AND b.version_identity=%(version)s
      AND b.ordinal=%(ordinal)s LIMIT 2
"""
_PUBLICATION = """
    SELECT p.publication_id,p.decision_at,p.usable_at
    FROM {s}.weekly_publication p
    WHERE p.family='sector' AND p.version_identity=%(version)s
      AND p.usable_at=%(available)s AND p.usable_at<=%(cutoff)s
      AND p.decision_at<=%(cutoff)s
    ORDER BY p.decision_at,p.publication_id LIMIT 1
"""
_SOURCES = """
    SELECT b.version_identity,b.ordinal,p.publication_id,p.usable_at,
           v.content_digest,c.digest AS stored_content_digest,
           convert_from(c.payload,'UTF8')::jsonb->'provenance' AS provenance,
           convert_from(c.payload,'UTF8')::jsonb->'originals' AS originals
    FROM {s}.weekly_bar b JOIN {s}.weekly_release v USING(family,version_identity)
    JOIN {s}.contents c ON c.version_identity=b.version_identity
    JOIN {s}.weekly_publication p
      ON p.family=b.family AND p.version_identity=b.version_identity
    WHERE b.family='sector' AND b.market=1 AND b.instrument=%(code)s
      AND b.trading_day=%(day)s AND b.week_start=%(week_start)s
      AND b.week_end=%(week_end)s AND b.source_native_day=%(source_day)s
      AND b.received_at=%(received_at)s
      AND b.is_final IS NOT DISTINCT FROM %(is_final)s
      AND b.categories=%(categories)s AND b.extra::jsonb=%(extra)s::jsonb
      AND (b.open,b.high,b.low,b.close,b.volume,b.amount)=
          (%(open)s,%(high)s,%(low)s,%(close)s,%(volume)s,%(amount)s)
      AND p.usable_at=%(first)s AND p.decision_at<=%(first)s
    ORDER BY p.version_identity COLLATE "C",p.decision_at,p.publication_id,b.ordinal
    LIMIT 2
"""


def _identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"tdx:board:sh:[0-9]{6}", value):
        raise argparse.ArgumentTypeError("use the exact native ordinary board ID")
    return value


def _code(value):
    if isinstance(value, str) and re.fullmatch(r"(?:sh)?[0-9]{6}", value):
        return value
    return _identity(value)


def _day(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value and date(1990, 1, 1) <= parsed <= date(
            2100, 12, 31
        ):
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("DATE must be YYYY-MM-DD between 1990 and 2100")


def register_route(families):
    weekly = families.add_parser("weekly", help="ordinary board native weekly row")
    weekly.add_argument("code", type=_code)
    weekly.add_argument("day", type=_day, help="any DATE in the native ISO week")
    weekly.add_argument("--sector-id", type=_identity)
    weekly.add_argument("--revision", help="pin a visible weekly publication version")
    weekly.set_defaults(lineage_lookup=lookup)


def _statement(query, schema):
    return sql.SQL(query).format(s=sql.Identifier(schema))


def _schema(cursor):
    row = cursor.execute(
        "SELECT prosrc FROM pg_catalog.pg_proc WHERE oid=to_regprocedure(%s)",
        (_SIGNATURE,),
    ).fetchone()
    bindings = set(
        re.findall(
            r'"?([a-z_][a-z_0-9]*)"?\."?weekly_facts_at"?\s*\(',
            row["prosrc"] if row else "",
        )
    )
    require(len(bindings) == 1, "board_weekly_public_binding_required")
    return validate_schema(bindings.pop())


def _publication(cursor, schema, version, cutoff, *, missing_ok=False):
    row = cursor.execute(
        _statement(_STATE, schema), dict(version=version, cutoff=cutoff)
    ).fetchone()
    if row is None and missing_ok:
        return None
    require(row is not None, "board_weekly_publication_metadata_missing")
    publication = loads(row.pop("publication_payload"))
    require(
        isinstance(publication, Publication)
        and publication.key == Key(Kind.PUBLICATION, row["identity"])
        and publication.request.version == Key(Kind.VERSION, version)
        and publication.request.decision == row["decision"]
        and publication.request.effective_at == row["effective_at"]
        and publication.decision_at == row["decision_at"]
        and publication.usable_at == row["usable_at"],
        "board_weekly_publication_identity_mismatch",
    )
    require(
        row["version_identity"] == version
        and row["decision_at"] <= cutoff
        and row["usable_at"] <= cutoff
        and (row["effective_at"] is None or row["effective_at"] <= cutoff),
        "board_weekly_publication_clock_mismatch",
    )
    return row


def _metadata(conn, row, cutoff, evidence):
    # The outer CLI owns the read-only repeatable-read snapshot. A failed
    # supplement rolls back only this savepoint, preserving the selected fact.
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        schema = _schema(cursor)
        state = _publication(
            cursor, schema, row["version_identity"], cutoff, missing_ok=True
        )
        if state is None:
            present = cursor.execute(
                _statement(
                    "SELECT 1 FROM {s}.publications "
                    "WHERE version_identity=%(version)s LIMIT 1",
                    schema,
                ),
                dict(version=row["version_identity"]),
            ).fetchone()
            require(present is not None, "board_weekly_publication_metadata_missing")
            # Publication history is present, but no decision has crossed all
            # three clocks. Do not confuse that boundary with lost metadata.
            evidence["publication_state"] = dict(decision="not_yet_visible")
            return
        evidence["publication_state"] = state
        if state["decision"] not in ("publish", "restore"):
            return
        params = dict(
            version=row["version_identity"], ordinal=row["ordinal"], cutoff=cutoff
        )
        selected = cursor.execute(
            _statement(_PUBLICATION, schema),
            dict(params, available=row["snapshot_available_at"]),
        ).fetchone()
        require(selected is not None, "board_weekly_selected_publication_missing")
        selected_state = _publication(
            cursor, schema, row["version_identity"], row["snapshot_available_at"]
        )
        require(
            selected_state["decision"] in ("publish", "restore")
            and selected_state["identity"] == selected["publication_id"]
            and selected_state["decision_at"] == selected["decision_at"]
            and selected_state["usable_at"] == selected["usable_at"],
            "board_weekly_selected_publication_mismatch",
        )
        evidence["publication"] = selected_state
        details = cursor.execute(_statement(_DETAIL, schema), params).fetchall()
        require(len(details) == 1, "board_weekly_detail_missing_or_ambiguous")
        detail = details[0]
        require(
            type(row["source_native_day"]) is date
            and row["week_start"] <= row["source_native_day"] <= row["week_end"]
            and row["week_end"] < row["week_start"] + timedelta(days=7)
            and row["trading_day"] == row["week_end"]
            and (row["is_final"] is None or type(row["is_final"]) is bool),
            "board_weekly_native_week_metadata_invalid",
        )
        require(
            detail["market"] == 1
            and detail["instrument"] == row["quote_code"][2:]
            and detail["version_identity"] == row["version_identity"]
            and detail["ordinal"] == row["ordinal"]
            and all(
                detail[k] == row[k]
                for k in (
                    "trading_day",
                    "week_start",
                    "week_end",
                    "source_native_day",
                    "received_at",
                    "is_final",
                    "categories",
                )
            )
            and all(detail[k] == row[k + "_native"] for k in VALUES)
            and detail["content_digest"]
            == detail["stored_content_digest"]
            == row["content_digest"]
            and detail["extra"]["raw_sha256"] == row["raw_sha256"]
            and detail["extra"]["received_at"] == row["received_at_raw"],
            "board_weekly_detail_mismatch",
        )
        evidence["detail"] = detail
        sources = cursor.execute(
            _statement(_SOURCES, schema),
            dict(
                code=detail["instrument"],
                day=row["trading_day"],
                week_start=row["week_start"],
                week_end=row["week_end"],
                source_day=row["source_native_day"],
                received_at=row["received_at"],
                is_final=row["is_final"],
                categories=row["categories"],
                extra=json.dumps(detail["extra"]),
                first=row["first_available_at"],
                **{k: row[k + "_native"] for k in VALUES},
            ),
        ).fetchall()
        require(len(sources) == 1, "board_weekly_source_missing_or_ambiguous")
        source = sources[0]
        require(
            source["usable_at"] == row["first_available_at"]
            and source["content_digest"] == source["stored_content_digest"],
            "board_weekly_source_clock_or_digest_mismatch",
        )
        publication = _publication(
            cursor, schema, source["version_identity"], row["first_available_at"]
        )
        require(
            publication["decision"] == "publish"
            and publication["identity"] == source["publication_id"]
            and publication["usable_at"] == row["first_available_at"],
            "board_weekly_source_publication_mismatch",
        )
        evidence.update(source=source, source_publication=publication)


def _visible_version(conn, cutoff):
    # Once withdrawal is established, selection errors must not return the
    # known withdrawn row. Business rows still come from the public reader.
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        schema = _schema(cursor)
        visible = _VISIBLE.replace(
            "{state}", _STATE.replace("%(version)s", "p.version_identity")
        )
        row = cursor.execute(
            _statement(visible, schema), dict(cutoff=cutoff)
        ).fetchone()
        return row["version_identity"] if row else None


def _read(path, roots, budget):
    state, raw = bounded_archive_bytes(str(path), roots, budget)
    require(raw is not None, state)
    return raw


def _json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "board_weekly_duplicate_json_key")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique)


def _originals(row, detail, source, roots, *, verify):
    originals = []
    try:
        extra, provenance = detail["extra"], source["provenance"] or {}
        start, count = extra["source_request_offset"], extra["source_count"]
        require(
            type(start) is int
            and 0 <= start <= 65535
            and type(count) is int
            and 1 <= count <= 800,
            "board_weekly_persisted_request_invalid",
        )
        require(
            isinstance(row["raw_sha256"], str) and _SHA.fullmatch(row["raw_sha256"]),
            "board_weekly_persisted_receipt_digest_missing",
        )
        artifact = provenance.get("artifact")
        require(
            isinstance(artifact, str)
            and Path(artifact).is_absolute()
            and ".." not in Path(artifact).parts,
            "board_weekly_persisted_locator_missing",
        )
        artifact = Path(artifact)
        require(
            source["version_identity"] == "tdx-live-sector-weekly-" + artifact.name,
            "board_weekly_archive_version_mismatch",
        )
        path = artifact / f"{row['quote_code']}-{start}-main" / "capture.jsonl"
        # Only this source publication's persisted artifact is used. The file
        # digest is independent of both content and canonical receipt digests.
        persisted = source.get("originals") or {}
        require(isinstance(persisted, dict), "board_weekly_original_metadata_invalid")
        sha = persisted.get(str(path))
        if persisted:
            require(
                isinstance(sha, str) and _SHA.fullmatch(sha),
                "board_weekly_original_locator_mismatch",
            )
        requests = provenance.get("requests")
        require(
            isinstance(requests, list) and 0 < len(requests) <= 100000,
            "board_weekly_request_metadata_missing",
        )
        matches = [
            (i, r)
            for i, r in enumerate(requests)
            if r.get("code") == row["quote_code"]
            and r.get("start") == start
            and r.get("count") == count
            and r.get("received_at") == row["received_at_raw"]
        ]
        require(len(matches) == 1, "board_weekly_request_metadata_missing_or_ambiguous")
        ordinal, request = matches[0]
        require(
            all(k in request for k in REQUEST_FIELDS),
            "board_weekly_request_metadata_missing",
        )
        if "raw_sha256" in request:
            require(
                request["raw_sha256"] == row["raw_sha256"],
                "board_weekly_persisted_request_mismatch",
            )
        original = dict(
            backend="local",
            locator=str(path),
            sha256=sha,
            role="tdx_board_weekly_response",
            representation="bytes",
            max_bytes=_BUDGET,
            record_binding="not_checked",
            selector=dict(
                sector_id=row["sector_id"],
                market=1,
                native_code=row["quote_code"][2:],
                selected_version=row["version_identity"],
                selected_ordinal=row["ordinal"],
                source_version=source["version_identity"],
                source_ordinal=source["ordinal"],
                locator_basis="source_publication_artifact_and_persisted_request_scope",
                artifact=str(artifact),
                persisted_request_ordinal=ordinal,
                persisted_receipt_sha256=row["raw_sha256"],
                persisted_receipt_digest_basis="canonical_json_utf8",
                persisted_request={k: request[k] for k in REQUEST_FIELDS},
                file_digest_basis="persisted_original"
                if sha
                else "not_available_without_archive_read",
            ),
        )
        originals.append(original)
        validate_request(request, row, extra)
        if not verify:
            return originals, []
        checkpoint = path.with_name("complete.json")
        marker = _read(checkpoint, roots, 64 * 1024)
        complete = _json(marker)
        require(
            complete["mode"] == "board-week-scope"
            and complete["arguments"] == [str(start), str(count), row["quote_code"]],
            "board_weekly_checkpoint_identity_mismatch",
        )
        file_sha = complete["raw_sha256"]
        require(
            isinstance(file_sha, str) and _SHA.fullmatch(file_sha),
            "board_weekly_file_digest_missing",
        )
        require(
            sha is None or sha == file_sha, "board_weekly_checkpoint_digest_mismatch"
        )
        if provenance.get("driver_sha256") is not None:
            require(
                complete["driver"] == provenance["driver_sha256"],
                "board_weekly_checkpoint_driver_mismatch",
            )
        original["sha256"] = file_sha
        raw = _read(path, roots, _BUDGET)
        actual_sha = digest(raw)
        original["selector"]["read_sha256"] = actual_sha
        require(actual_sha == file_sha, "digest_mismatch")
        original["selector"].update(
            checkpoint=str(checkpoint),
            checkpoint_sha256=digest(marker),
            file_digest_basis="checkpoint_and_read_bytes",
        )
        matches, offset = [], 0
        lines = raw.splitlines(keepends=True)
        require(len(lines) <= _EVENTS, "board_weekly_capture_work_budget")
        for number, line in enumerate(lines, 1):
            chunk = line.rstrip(b"\r\n")
            capture = _json(chunk)
            if digest(_encoded(capture)) == row["raw_sha256"]:
                matches.append((number, offset, line, chunk, capture))
            offset += len(line)
        require(len(matches) == 1, "board_weekly_capture_missing_or_ambiguous")
        number, offset, line, chunk, capture = matches[0]
        require(
            isinstance(provenance.get("peer"), str)
            and capture["peer"] == provenance["peer"],
            "board_weekly_source_peer_mismatch",
        )
        selector = bind_capture(capture, chunk, row, extra, request)
        for field in selector["wire"].values():
            field["file_byte_range"] = [offset + v for v in field["file_byte_range"]]
        original["selector"].update(
            selector,
            line_number=number,
            receipt_file_byte_range=[offset, offset + len(line)],
            receipt_json_byte_range=[offset, offset + len(chunk)],
            receipt_sha256=digest(chunk),
        )
        original["record_binding"] = "matched"
        return originals, []
    except ContractError as error:
        gap = error.args[0]
    except _INVALID:
        gap = "board_weekly_original_format_invalid"
    if originals:
        originals[0]["record_binding"] = gap
    return originals, [gap]


def _public_row(store, params, revision, day):
    try:
        selected = store.selected_version(params, revision)
    except ContractError as error:
        if revision is not None and error.args == (
            "tdx_board_kline_version_unavailable",
        ):
            return None, None
        raise
    if selected is None:
        return None, None
    data = store.bars(
        dict(params, version=selected),
        start=day,
        end=day,
        offset=0,
        limit=2,
        order="desc",
    )
    if not data["rows"]:
        return selected, None
    require(
        data["total"] == len(data["rows"]) == 1, "board_weekly_business_row_ambiguous"
    )
    row = dict(data["rows"][0])
    for k in ("trading_day", "week_start", "week_end", "source_native_day"):
        if isinstance(row.get(k), str):
            row[k] = date.fromisoformat(row[k])
    for k in ("received_at", "first_available_at", "snapshot_available_at"):
        if isinstance(row.get(k), str):
            row[k] = receipt_time(row[k])
    require(
        row["version_identity"] == selected
        and (revision is None or selected == revision)
        and row["sector_id"] == params["sector_id"]
        and row["quote_code"] == "sh" + params["sector_id"][-6:]
        and set(row["categories"]) <= set(CATEGORIES)
        and bool(row["categories"])
        and row["week_start"] == day - timedelta(days=day.weekday())
        and row["first_available_at"]
        <= row["snapshot_available_at"]
        <= params["cutoff"],
        "board_weekly_public_row_mismatch",
    )
    return selected, row


def lookup(conn, args):
    """Public selection first; permissions or broken evidence cannot erase it."""
    instant(args.as_of)
    _code(args.code)
    identity = "tdx:board:sh:" + args.code[-6:]
    if args.sector_id is not None:
        _identity(args.sector_id)
        require(args.sector_id == identity, "board_weekly_identity_conflict")
    require(
        type(args.day) is date and date(1990, 1, 1) <= args.day <= date(2100, 12, 31),
        "board_weekly_day_invalid",
    )
    require(
        args.revision is None or isinstance(args.revision, str) and args.revision,
        "revision_invalid",
    )
    store = PostgresBoardKlineStore(conn, "mdf_sector")
    params = dict(
        period="1w", category=None, cutoff=args.as_of, day=None, sector_id=identity
    )
    params["catalog"] = store.catalog(args.as_of, None, None)
    if store.is_statistics(params):
        return None
    selected, row = _public_row(store, params, args.revision, args.day)
    if row is None and args.revision is None and selected is not None:
        # A withdrawn projection can omit a row held by the active version.
        active = _visible_version(conn, args.as_of)
        if active is not None and active != selected:
            _, row = _public_row(store, params, active, args.day)
    if row is None:
        return None
    for attempt in range(2):
        evidence, gaps, diagnostics, originals = {}, [], [], []
        try:
            _metadata(conn, row, args.as_of, evidence)
            if evidence["publication_state"]["decision"] in ("publish", "restore"):
                originals, gaps = _originals(
                    row,
                    evidence["detail"],
                    evidence["source"],
                    args.archive_root,
                    verify=args.verify_originals,
                )
        except psycopg.Error as error:
            gaps.append("board_weekly_metadata_unavailable")
            diagnostics.append(
                dict(exception_class=type(error).__name__, sqlstate=error.sqlstate)
            )
        except ContractError as error:
            gaps.append(error.args[0])
        except _INVALID:
            gaps.append("board_weekly_metadata_invalid")
        state = evidence.get("publication_state")
        if state is None or state["decision"] in ("publish", "restore"):
            break
        if args.revision is not None:
            return None
        require(attempt == 0, "board_weekly_publication_state_mismatch")
        selected = _visible_version(conn, args.as_of)
        if selected is None:
            return None
        _, row = _public_row(store, params, selected, args.day)
        if row is None:
            return None
    source, detail = evidence.get("source", {}), evidence.get("detail", {})
    extra = detail.get("extra", {})
    provenance = source.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    artifact = provenance.get("artifact")
    source_publication = evidence.get("source_publication")
    return dict(
        asset=ASSET,
        key=dict(code=identity, week_start=row["week_start"]),
        requested_date=args.day,
        business_row=row,
        revision=row["version_identity"],
        publication_id=source_publication["identity"] if source_publication else None,
        publication=source_publication,
        selected_publication=evidence.get("publication"),
        publication_state=evidence.get("publication_state"),
        source_revision=source.get("version_identity"),
        source_ordinal=source.get("ordinal"),
        source_publication=source_publication,
        batch_id=Path(artifact).name
        if isinstance(artifact, str) and artifact
        else None,
        observed_at=extra.get("observed_at"),
        source_event_time=extra.get("source_event_time"),
        published_observation={
            k: extra[k]
            for k in (
                "observed_at",
                "batch_observed_at",
                "observation_day",
                "phase",
                "bar_state",
                "is_complete",
                "source",
            )
            if k in extra
        },
        received_at=row["received_at"],
        received_at_raw=row["received_at_raw"],
        available_at=row["first_available_at"],
        version_available_at=row["snapshot_available_at"],
        snapshot_summary=dict(content_digest=row["content_digest"]),
        originals=originals,
        evidence_gaps=gaps,
        evidence_diagnostics=diagnostics,
        provider_requests=0,
        local_only=True,
    )
