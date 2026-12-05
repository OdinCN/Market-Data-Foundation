"""Select a published official directory row before reading optional evidence."""

import argparse
import re

import psycopg
from psycopg import sql
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.canonical.postgres import PostgresLedger, validate_schema
from market_data_foundation.historical.index_relational_reader import (
    RelationalIndexCatalogReader,
)
from market_data_foundation.historical.index_roster_contract import DEFINITION
from market_data_foundation.historical.lineage_index_directory_originals import (
    retained_originals,
)
from market_data_foundation.historical.lineage_market_index import _public_schema

_UNAVAILABLE = "tdx_index_directory_snapshot_unavailable"
_MEMBER = """
    SELECT official_id,official_code,official_name,series,index_category,
           return_type,source_url,source_observed_at
    FROM __SCHEMA__.index_primary
    WHERE version_identity=%(version)s AND official_code=%(code)s
      AND (%(official_id)s::text IS NULL OR official_id=%(official_id)s)
    ORDER BY official_id LIMIT 2
"""
_SNAPSHOT = """
    SELECT run_identity,frozen_at,content_sha256,received_at AS batch_received_at,
           artifact_ref
    FROM {s}.index_snapshot WHERE version_identity=%(version)s
"""
_PUBLICATION = """
    SELECT identity,decision,decision_at,usable_at,effective_at
    FROM {s}.index_publication
    WHERE version_identity=%(version)s AND decision_at<=%(cutoff)s
      AND usable_at<=%(cutoff)s
      AND (effective_at IS NULL OR effective_at<=%(cutoff)s)
    ORDER BY decision_at DESC,identity DESC LIMIT 1
"""
_SOURCES = """
    SELECT source_kind,source_ordinal,source_official_id,series,source_code,
           source_name,source_category,source_url,raw_sha256 AS reported_sha256,
           row_locator,received_at,source_observed_at,record
    FROM {s}.index_source_record
    WHERE version_identity=%(version)s AND official_id=%(official_id)s
    ORDER BY source_kind,source_ordinal
"""
_REQUESTS = """
    SELECT source_url,raw_sha256,received_at,artifact_ref
    FROM {s}.index_acquisition_request
    WHERE version_identity=%(version)s AND raw_sha256 IS NOT NULL
      AND received_at IS NOT NULL
      AND request_kind IN ('official_index_requests','official_series_requests')
      AND record->>'http_status'='200'
    ORDER BY request_kind,request_ordinal
"""


def _code(value):
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= 128
        or any(c.isspace() for c in value)
    ):
        raise argparse.ArgumentTypeError("use the exact official directory code")
    return value


def _identity(value):
    if not re.fullmatch(r"series:(?:sse|szse|bse|csi|cni):\S{1,128}", value):
        raise argparse.ArgumentTypeError("use the exact official series identity")
    return value


def _schema(value):
    try:
        return validate_schema(value)
    except ContractError:
        raise argparse.ArgumentTypeError("invalid relational schema") from None


def register_routes(subparsers):
    route = subparsers.add_parser(
        "index-directory", help="retained official index directory row"
    )
    route.add_argument("code", type=_code)
    route.add_argument("--official-id", type=_identity)
    route.add_argument("--revision", help="pin a published directory version")
    route.add_argument(
        "--schema", type=_schema, help="assert the product backing schema"
    )
    route.set_defaults(lineage_lookup=lookup)


def _metadata(conn, schema, version, identity, cutoff):
    # Nested transaction is a savepoint inside the CLI's read-only snapshot.
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        params = dict(version=version, official_id=identity, cutoff=cutoff)

        def fetch(query):
            return cursor.execute(
                sql.SQL(query).format(s=sql.Identifier(schema)), params
            ).fetchall()

        snapshots, publications = fetch(_SNAPSHOT), fetch(_PUBLICATION)
        require(len(snapshots) == 1, "index_directory_snapshot_metadata_missing")
        require(
            len(publications) == 1
            and publications[0]["decision"] in {"publish", "restore"},
            "index_directory_publication_metadata_missing",
        )
        return snapshots[0], publications[0], fetch(_SOURCES), fetch(_REQUESTS)


def lookup(conn, args):
    """No provider, deployment config, directory scan or write is involved."""
    instant(args.as_of)
    _code(args.code)
    if args.official_id is not None:
        _identity(args.official_id)
    require(
        args.revision is None or isinstance(args.revision, str) and args.revision,
        "revision_invalid",
    )
    schema = _public_schema(conn, None)
    require(
        args.schema is None or args.schema == schema,
        "index_directory_product_binding_mismatch",
    )
    reader = RelationalIndexCatalogReader(PostgresLedger(conn, schema))
    try:
        with conn.transaction():
            selected = reader.select(args.as_of, args.revision, projection="summary")
    except ContractError as error:
        if error.args == (_UNAVAILABLE,):
            return None
        raise
    except RaiseException as error:
        if error.diag.message_primary == _UNAVAILABLE:
            return None
        raise
    if selected is None:
        return None
    version = selected["version_identity"]
    require(
        selected["available_at"] <= args.as_of
        and (args.revision is None or version == args.revision),
        "index_directory_selected_version_mismatch",
    )
    rows = reader.fetch(
        _MEMBER, dict(version=version, code=args.code, official_id=args.official_id)
    )
    if not rows:
        return None
    require(len(rows) == 1, "index_directory_code_ambiguous_use_official_id")
    row = rows[0]
    require(
        row["official_code"] == args.code
        and (args.official_id is None or row["official_id"] == args.official_id),
        "index_directory_public_row_mismatch",
    )
    member = {
        k: row[k]
        for k in (
            "official_id",
            "official_code",
            "official_name",
            "series",
            "index_category",
            "return_type",
        )
    }
    fact = dict(
        asset=DEFINITION.identity,
        key=dict(official_code=args.code, official_id=row["official_id"]),
        directory_row=member,
        revision=version,
        available_at=selected["available_at"],
        observed_at=row["source_observed_at"],
        received_at=None,
        batch_id=None,
        publication_id=None,
        publication=None,
        snapshot_summary=None,
        supporting_evidence=[],
        originals=[],
        originals_state="no_original_metadata",
        evidence_gaps=[],
        evidence_diagnostics=[],
    )
    try:
        snapshot, publication, sources, requests = _metadata(
            conn, schema, version, row["official_id"], args.as_of
        )
        fact.update(
            batch_id=snapshot["run_identity"],
            publication_id=publication["identity"],
            publication=publication,
            snapshot_summary=dict(
                sha256=snapshot["content_sha256"],
                digest_basis="canonical_directory_content",
                frozen_at=snapshot["frozen_at"],
                batch_received_at=snapshot["batch_received_at"],
                artifact_ref=snapshot["artifact_ref"],
            ),
        )
        originals, supporting, gaps = retained_originals(
            row,
            sources,
            requests,
            version=version,
            available_at=selected["available_at"],
            archive_roots=args.archive_root,
            verify=args.verify_originals,
        )
        fact.update(originals=originals, supporting_evidence=supporting)
        fact["evidence_gaps"].extend(gaps)
    except psycopg.Error as error:
        fact["evidence_gaps"].append("index_directory_metadata_unavailable")
        fact["evidence_diagnostics"].append(
            dict(exception_class=type(error).__name__, sqlstate=error.sqlstate)
        )
    except ContractError as error:
        fact["evidence_gaps"].append(error.args[0])
    except ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError:
        fact["evidence_gaps"].append("index_directory_metadata_invalid")
    if fact["originals"]:
        fact["originals_state"] = "response_metadata_retained"
    elif not fact["evidence_gaps"]:
        fact["evidence_gaps"].append("index_directory_original_metadata_missing")
    return fact
