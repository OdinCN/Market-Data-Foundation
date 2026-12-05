"""Single ordinary board directory fact through the existing public selector."""

import argparse
import re
from pathlib import Path

import psycopg
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.lineage_board_directory_originals import (
    retained_originals,
)
from market_data_foundation.historical.tdx_board_roster_contract import DEFINITION
from market_data_foundation.historical.tdx_board_roster_postgres import (
    BoardCatalogReader,
)

_SIGNATURE = "mdf_sector.members_at(timestamptz,text,date,text)"
_UNAVAILABLE = "sector_snapshot_not_visible"
_IDENTITY = re.compile(
    r"tdx:board:sh:[0-9]{6}|"
    r"tdx:(?:industry|concept|style|region):[a-z0-9_.-]{1,80}:[0-9]{6}"
)
_MEMBER = """
    SELECT i.sector_id,i.code AS native_code,i.legacy_id,i.name,i.category,
           i.taxonomy,i.level,i.quote_code,i.quote_state
    FROM {s}.board_item i
    WHERE i.version_id=%(version)s AND i.code=%(code)s
      AND (%(identity)s::text IS NULL
           OR i.sector_id=%(identity)s OR i.legacy_id=%(identity)s)
    ORDER BY i.sector_id LIMIT 2
"""
_DETAIL = """
    SELECT i.evidence,
           ARRAY(SELECT m.view_name FROM {s}.board_view_member m
                 WHERE (m.version_id,m.code)=(i.version_id,i.code)
                 ORDER BY m.view_name) AS memberships,
           to_jsonb(n)-'version_id' AS node
    FROM {s}.board_item i
    LEFT JOIN {s}.board_node n
      ON (n.version_id,n.taxonomy,n.ref)=(i.version_id,i.taxonomy,i.node_ref)
    WHERE i.version_id=%(version)s AND i.sector_id=%(identity)s
"""
_CONTEXT = """
    SELECT d.identity AS publication_id,d.decision,d.decided_at,d.usable_at,
           d.effective_at,c.digest AS content_digest,
           convert_from(c.payload,'UTF8')::jsonb->'provenance' AS provenance,
           convert_from(c.payload,'UTF8')::jsonb->'originals' AS originals,
           convert_from(c.payload,'UTF8')::jsonb#>'{{board_catalog,archive_members}}'
               AS archive_members,
           convert_from(c.payload,'UTF8')::jsonb#>>'{{board_catalog,archive_sha256}}'
               AS archive_sha256
    FROM {s}.board_decision d JOIN {s}.contents c ON c.version_identity=d.version_id
    WHERE d.version_id=%(version)s AND d.decided_at<=%(cutoff)s
      AND d.usable_at<=%(cutoff)s
      AND (d.effective_at IS NULL OR d.effective_at<=%(cutoff)s)
    ORDER BY d.decided_at DESC,d.identity DESC LIMIT 1
"""
_ORIGINALS = """
    SELECT locator,sha256 FROM {s}.board_original
    WHERE version_id=%(version)s ORDER BY locator
"""


def _identity(value):
    if not isinstance(value, str) or not _IDENTITY.fullmatch(value):
        raise argparse.ArgumentTypeError("use the exact ordinary board business ID")
    return value


def _code(value):
    if isinstance(value, str) and re.fullmatch(r"(?:sh)?[0-9]{6}", value):
        return value
    return _identity(value)


def register_routes(subparsers, *, day_type):
    route = subparsers.add_parser("board-record", help=__doc__)
    families = route.add_subparsers(dest="board_family", required=True)
    directory = families.add_parser("directory", help="ordinary board directory row")
    directory.add_argument("code", type=_code)
    directory.add_argument(
        "--sector-id", type=_identity, help="disambiguate a bare code"
    )
    directory.add_argument("--revision", help="pin an existing directory version")
    directory.set_defaults(lineage_lookup=lookup)
    from market_data_foundation.historical.lineage_board_daily import lookup_daily

    daily = families.add_parser("daily", help="ordinary board native daily row")
    daily.add_argument("code", type=_code)
    daily.add_argument("day", type=day_type)
    daily.add_argument("--sector-id", type=_identity, help="restrict an exact identity")
    daily.add_argument("--revision", help="pin an existing daily version")
    daily.set_defaults(lineage_lookup=lookup_daily)
    from market_data_foundation.historical.lineage_market_board_weekly import (
        register_route,
    )

    register_route(families)


def _schema(conn):
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT prosrc FROM pg_catalog.pg_proc WHERE oid=to_regprocedure(%s)",
            (_SIGNATURE,),
        ).fetchone()
    bindings = set(
        re.findall(r'"?([a-z_][a-z_0-9]*)"?\.board_release_at\b', row["prosrc"])
        if row
        else ()
    )
    require(len(bindings) == 1, "board_directory_public_binding_required")
    return validate_schema(bindings.pop())


def _metadata(conn, reader, version, identity, cutoff):
    # The CLI owns the repeatable-read, read-only transaction. Optional evidence
    # cannot abort it or erase the independently selected business row.
    with conn.transaction():
        params = dict(version=version, identity=identity, cutoff=cutoff)
        detail = reader.fetch(_DETAIL, params)
        context = reader.fetch(_CONTEXT, params)
        require(len(detail) == 1, "board_directory_detail_metadata_missing")
        require(
            len(context) == 1 and context[0]["decision"] in {"publish", "restore"},
            "board_directory_publication_metadata_missing",
        )
        return detail[0], context[0], reader.fetch(_ORIGINALS, params)


def lookup(conn, args):
    """Select once; enrich that version and identity without opening an upstream."""
    instant(args.as_of)
    _code(args.code)
    identity = args.code if args.code.startswith("tdx:") else None
    if args.code.startswith("sh"):
        identity = "tdx:board:sh:" + args.code[-6:]
    if args.sector_id is not None:
        _identity(args.sector_id)
        require(
            identity is None or identity == args.sector_id,
            "board_directory_identity_conflict",
        )
        identity = args.sector_id
    require(
        args.revision is None or isinstance(args.revision, str) and args.revision,
        "revision_invalid",
    )
    reader = BoardCatalogReader(conn, _schema(conn), args.as_of)
    try:
        with conn.transaction():
            release, _ = reader.release(args.as_of, snapshot_id=args.revision)
    except ContractError as error:
        if args.revision is not None and error.args == (_UNAVAILABLE,):
            return None
        raise
    except RaiseException as error:
        if args.revision is not None and error.diag.message_primary == _UNAVAILABLE:
            return None
        raise
    if release is None:
        return None
    version = release["version_id"]
    require(
        release["available_at"] <= args.as_of
        and (args.revision is None or version == args.revision),
        "board_directory_selected_version_mismatch",
    )
    code = args.code[-6:]
    rows = reader.fetch(_MEMBER, dict(version=version, code=code, identity=identity))
    if not rows:
        return None
    require(len(rows) == 1, "board_directory_code_ambiguous_use_sector_id")
    member = rows[0]
    require(
        member["native_code"] == code
        and (
            identity is None or identity in (member["sector_id"], member["legacy_id"])
        ),
        "board_directory_public_row_mismatch",
    )
    require(
        member["category"] in {"industry", "concept", "style", "region"}
        and member["taxonomy"] != "statistics",
        "board_directory_ordinary_identity_required",
    )
    fact = dict(
        asset=DEFINITION.identity,
        key=dict(code=member["sector_id"]),
        directory_row=dict(member),
        revision=version,
        available_at=release["available_at"],
        received_at=release["received_at"],
        observed_at=release["source_at"],
        batch_id=None,
        publication_id=None,
        publication_details=None,
        snapshot_summary=None,
        originals=[],
        evidence_gaps=[],
        evidence_diagnostics=[],
        provider_requests=0,
        local_only=True,
    )
    try:
        detail, context, originals = _metadata(
            conn, reader, version, member["sector_id"], args.as_of
        )
        fact["directory_row"].update(detail)
        provenance = context["provenance"] or {}
        artifact = provenance.get("artifact")
        fact.update(
            batch_id=Path(artifact).name if artifact else None,
            publication_id=context["publication_id"],
            publication_details={
                k: context[k]
                for k in (
                    "publication_id",
                    "decision",
                    "decided_at",
                    "usable_at",
                    "effective_at",
                )
            },
            snapshot_summary=dict(
                sha256=context["content_digest"],
                digest_basis="canonical_directory_content",
            ),
        )
        fact["originals"], gaps = retained_originals(
            fact["directory_row"],
            release,
            context,
            originals,
            archive_roots=args.archive_root,
            verify=args.verify_originals,
        )
        fact["evidence_gaps"].extend(gaps)
    except psycopg.Error as error:
        fact["evidence_gaps"].append("board_directory_metadata_unavailable")
        fact["evidence_diagnostics"].append(
            dict(exception_class=type(error).__name__, sqlstate=error.sqlstate)
        )
    except ContractError as error:
        fact["evidence_gaps"].append(error.args[0])
    except ValueError, TypeError, KeyError, AttributeError, OverflowError:
        fact["evidence_gaps"].append("board_directory_metadata_invalid")
    return fact
