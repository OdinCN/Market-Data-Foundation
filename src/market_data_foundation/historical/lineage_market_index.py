"""Read-only single-row lineage through the public native index selection."""

import argparse
import re
from datetime import date, datetime

import psycopg
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.canonical.postgres import PostgresLedger, validate_schema
from market_data_foundation.historical.index_kline import IndexKline, monday, public_row
from market_data_foundation.historical.index_kline_store import VISIBLE, Store
from market_data_foundation.historical.lineage_market_index_originals import (
    retained_originals,
)

_OFFICIAL = re.compile(r"(?:series|index):[a-zA-Z0-9]+:[a-zA-Z0-9]+")


def _identity(value):
    if not _OFFICIAL.fullmatch(value):
        raise argparse.ArgumentTypeError("use the exact official_id")
    return value


def register_routes(subparsers, *, day_type):
    route = subparsers.add_parser(
        "index-bars", help="retained official-index native daily or weekly bar"
    )
    route.add_argument("official_id", type=_identity)
    route.add_argument("period", choices=("1d", "1w"))
    route.add_argument("day", type=day_type)
    route.add_argument("--revision", help="pin an exact source_version")
    route.add_argument("--release-id", help="pin an exact observation release")
    route.add_argument(
        "--security-id", help="restrict a route within the admitted official identity"
    )
    route.add_argument(
        "--tdx-index-roster-schema",
        help="public index schema (default: mdf_index.versions binding)",
    )
    route.set_defaults(lineage_lookup=lookup)


def _public_schema(conn, explicit):
    if explicit is not None:
        return validate_schema(explicit)
    with conn.cursor(row_factory=dict_row) as cursor:
        bindings = cursor.execute(
            """SELECT DISTINCT ns.nspname AS canonical_schema
               FROM pg_catalog.pg_rewrite rw
               JOIN pg_catalog.pg_depend dep
                 ON dep.classid='pg_catalog.pg_rewrite'::regclass
                AND dep.objid=rw.oid
                AND dep.refclassid='pg_catalog.pg_class'::regclass
               JOIN pg_catalog.pg_class rel ON rel.oid=dep.refobjid
               JOIN pg_catalog.pg_namespace ns ON ns.oid=rel.relnamespace
               WHERE rw.ev_class=to_regclass('mdf_index.versions')
                 AND rel.relname='index_snapshot'"""
        ).fetchall()
    require(len(bindings) == 1, "index_lineage_public_binding_required")
    return validate_schema(bindings[0]["canonical_schema"])


# The observation pin belongs in the candidate relation, BEFORE DISTINCT ON.
# Preserve the public winner's ordering, withdrawal and coverage gates verbatim.
_PICK = (
    VISIBLE.replace(
        "r.available_at<=%(cutoff)s",
        "r.available_at<=%(cutoff)s "
        "AND (%(release_id)s::text IS NULL OR r.release_id=%(release_id)s)",
    ).format(identity="b.official_id")
    + "SELECT * FROM filtered"
)

_DECISION = """
    SELECT publication_id,source_version,decision_at,visible_at,decision,imported_at
    FROM __SCHEMA__.index_kline_ingest
    WHERE source_version=%(source_version)s AND visible_at<=%(cutoff)s
    ORDER BY decision_at DESC,publication_id DESC LIMIT 1
"""
_EVENT = """
    SELECT event_id,directory_version_identity,received_at,checked_at,
           record->>'evidence_root' evidence_root,
           (record->'observation')-'rows' observation
    FROM __SCHEMA__.index_coverage_event
    WHERE version_identity=%(source_version)s AND official_id=%(official_id)s
      AND security_id=%(security_id)s AND period=%(period)s AND status='bars'
      AND evidence_ref=%(evidence_ref)s
      AND record#>>'{observation,response_sha256}'=%(evidence_sha256)s
    ORDER BY event_id
"""


def _same_observation(event, row):
    try:
        value = datetime.fromisoformat(event["observation"]["observed_at"])
        return value.utcoffset() is not None and value == row["observed_at"]
    except KeyError, ValueError, TypeError:
        return False


def _metadata(conn, store, row, cutoff):
    gaps, publication, event = [], None, None
    # Optional evidence failures stay within savepoints in the caller's snapshot.
    try:
        with conn.transaction():
            decisions = store.execute(conn, _DECISION, dict(row, cutoff=cutoff))
        publication = decisions[0] if decisions else None
    except psycopg.Error:
        gaps.append("source_publication_receipt_unavailable")
    if publication is None and not row["source_version"].startswith("read-through:"):
        gaps.append("source_publication_receipt_missing")
    if row["source_version"].startswith("tdx-index-kline-coverage-"):
        try:
            with conn.transaction():
                events = store.execute(conn, _EVENT, row)
            events = [e for e in events if _same_observation(e, row)]
            if len(events) == 1:
                event = events[0]
            else:
                gaps.append(
                    "source_observation_ambiguous"
                    if events
                    else "source_observation_missing"
                )
        except psycopg.Error:
            gaps.append("source_observation_unavailable")
    return publication, event, gaps


def lookup(conn, args):
    """Caller owns the REPEATABLE READ READ ONLY transaction; no provider exists."""
    instant(args.as_of)
    require(isinstance(args.as_of, datetime), "index_lineage_cutoff")
    require(
        _OFFICIAL.fullmatch(args.official_id) is not None, "index_lineage_official_id"
    )
    require(args.period in {"1d", "1w"}, "index_lineage_period")
    require(
        type(args.day) is date and date(1990, 1, 1) <= args.day <= date(2100, 12, 31),
        "index_lineage_day",
    )
    schema = _public_schema(conn, getattr(args, "tdx_index_roster_schema", None))
    store = Store(schema)
    head = PostgresLedger(conn, schema).server_now()
    reader = IndexKline(conn, store, head)
    state = reader.selection(args.period, None, args.as_of, None, None)
    routes = reader.admitted_identity(state.routes, args.official_id, state.snapshot)
    require(
        all(r["official_id"] == args.official_id for r in routes),
        "index_lineage_official_id_not_exact",
    )
    owners = {}
    for route in state.routes:
        owners.setdefault(route["security_id"], set()).add(route["official_id"])
    require(
        all(owners[r["security_id"]] == {args.official_id} for r in routes),
        "index_lineage_shared_route",
    )
    sid = getattr(args, "security_id", None)
    if sid is not None:
        routes = [r for r in routes if r["security_id"] == sid]
        require(routes, "index_lineage_route_not_admitted")
    if not routes:
        return None
    slot = monday(args.day) if args.period == "1w" else args.day
    params = dict(
        state.read_filters(),
        official_ids=[r["official_id"] for r in routes],
        security_ids=[r["security_id"] for r in routes],
        period=args.period,
        start=slot,
        end=slot,
        latest=False,
        source_version=args.revision,
        release_id=args.release_id,
    )
    rows = store.execute(conn, _PICK, params)
    if not rows:
        return None
    require(len(rows) == 1, "index_lineage_multiple_business_rows")
    row = rows[0]
    publication, event, gaps = _metadata(conn, store, row, state.cutoff)
    originals, original_gaps, received = retained_originals(
        row,
        archive_roots=args.archive_root,
        verify=args.verify_originals,
        event=event,
    )
    gaps.extend(original_gaps)
    if row["observed_at"] is None:
        gaps.append("persisted_received_at_missing")
    official_catalog = state.official_catalog
    if not official_catalog and (
        row["identity_verified_at"] is None
        or row["identity_verified_at"] > state.cutoff
    ):
        gaps.append("official_identity_not_verified_at_cutoff")
    if publication is None and row["source_version"].startswith("read-through:"):
        publication = dict(
            kind="retained_release",
            release_id=row["release_id"],
            visible_at=row["available_at"],
        )
    return dict(
        asset="mdf.market.tdx.index."
        + ("weekly" if args.period == "1w" else "daily")
        + ".native",
        key=dict(official_id=args.official_id, period=args.period, slot=row["slot"]),
        business_row=dict(
            public_row(row),
            **{
                name: row[name]
                for name in ("period", "slot", "source_date", "week_end", "is_complete")
            },
        ),
        revision=row["source_version"],
        source_version=row["source_version"],
        release_id=row["release_id"],
        publication_id=publication.get("publication_id", row["release_id"])
        if publication
        else None,
        publication=publication,
        observation_release=dict(
            release_id=row["release_id"], available_at=row["available_at"]
        ),
        batch_id=row["source_run"],
        observed_at=row["observed_at"],
        received_at=received,
        persisted_received_at=row["observed_at"],
        received_at_raw=next(
            (
                o["selector"].get("receipt_received_at")
                for o in originals
                if o["record_binding"] == "matched"
            ),
            None,
        ),
        source_available_at=row["source_available_at"],
        available_at=row["available_at"],
        as_of=state.cutoff,
        provider_requests=0,
        identity=dict(
            official_id=row["official_id"],
            security_id=row["security_id"],
            catalog_snapshot_id=state.snapshot,
            coverage_snapshot_id=state.coverage,
            identity_snapshot=row["identity_snapshot"],
            identity_verified_at=row["identity_verified_at"],
            qualification="published_catalog_route"
            if official_catalog
            else "audited_legacy_attribution",
            historical_membership="UNKNOWN",
        ),
        source_observation=event,
        evidence_ref=row["evidence_ref"],
        evidence_sha256=row["evidence_sha256"],
        evidence_gaps=sorted(set(gaps)),
        originals=originals,
    )
