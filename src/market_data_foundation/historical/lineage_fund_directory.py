"""Select a public fund fact before reading optional, exact-key evidence.

The caller owns the repeatable-read read-only transaction. No configuration,
provider, schema installation or alternate backing is used by this adapter.
"""

import psycopg
from psycopg import sql
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.fund_roster_contract import DEFINITION
from market_data_foundation.historical.lineage_fund_directory_official import (
    official_originals,
)
from market_data_foundation.historical.lineage_fund_directory_wire import (
    directory_original,
)
from market_data_foundation.historical.lineage_market_fund import _code

_UNAVAILABLE = "tdx_etf_version_unavailable"
_SNAPSHOT = """
    SELECT v.run_identity,v.frozen_at,v.content_digest AS content_sha256,
           v.received_at AS batch_received_at,b.provenance
    FROM mdf_fund.releases v
    LEFT JOIN {s}.fund_snapshot_evidence b USING(version_identity)
    WHERE v.version_identity=%(version)s
"""
_PUBLICATION = """
    SELECT p.identity,p.decision,p.decision_at,p.usable_at,p.effective_at,
           (SELECT min(fp.usable_at) FROM {s}.fund_publication fp
            WHERE fp.version_identity=p.version_identity AND fp.decision='publish'
              AND fp.usable_at<=%(cutoff)s) AS first_published_at
    FROM {s}.fund_publication p
    WHERE p.version_identity=%(version)s AND p.decision_at<=%(cutoff)s
      AND p.usable_at<=%(cutoff)s
      AND (p.effective_at IS NULL OR p.effective_at<=%(cutoff)s)
    ORDER BY p.decision_at DESC,p.identity DESC LIMIT 1
"""
_EVIDENCE = """
    SELECT version_identity,market,instrument,source_id,source_url,raw_sha256,
           source_observed_at,received_at,raw_exchange_type,raw_exchange_subtype,
           directory_material,directory_sha256,directory_observed_at,row_locator,
           original
    FROM {s}.fund_member_evidence
    WHERE version_identity=%(version)s AND market=%(market)s AND instrument=%(code)s
    LIMIT 2
"""


def register_routes(subparsers):
    route = subparsers.add_parser(
        "fund-directory", help="retained SH/SZ exchange fund directory row"
    )
    route.add_argument("exchange", type=str.upper, choices=("SH", "SZ"))
    route.add_argument("code", type=_code)
    route.add_argument("--revision", help="pin an eligible published fund version")
    route.set_defaults(lineage_lookup=lookup)


def _public_fact(conn, args, market):
    # Same release/compatibility contract as PostgresFundStore, with exact-key
    # filtering and without its optional member_evidence read or error masking.
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        releases = cursor.execute(
            "SELECT version_identity,available_at FROM mdf_fund.release_at(%s,%s)",
            (args.as_of, args.revision),
        ).fetchall()
        if not releases:
            return None
        require(len(releases) == 1, "fund_directory_release_ambiguous")
        release = releases[0]
        version = release["version_identity"]
        require(
            release["available_at"] <= args.as_of
            and (args.revision is None or version == args.revision),
            "fund_directory_selected_version_mismatch",
        )
        installed = conn.execute(
            "SELECT to_regprocedure(%s)",
            ("mdf_fund.classified_members_at(timestamp with time zone,text)",),
        ).fetchone()[0]
        function = "classified_members_at" if installed else "members_at"
        rows = cursor.execute(
            sql.SQL(
                "SELECT * FROM mdf_fund.{}(%s,%s) "
                "WHERE market=%s AND instrument=%s LIMIT 2"
            ).format(sql.Identifier(function)),
            (args.as_of, version, market, args.code),
        ).fetchall()
        if not rows:
            return None
        require(len(rows) == 1, "fund_directory_member_ambiguous")
        row = rows[0]
        identity = f"fund:{args.exchange}:{args.code}"
        require(
            (row["market"], row["instrument"]) == (market, args.code)
            and row.get("exchange", args.exchange) == args.exchange
            and row.get("fund_id", identity) == identity
            and row.get("version_identity", version) == version
            and row.get("available_at", release["available_at"])
            == release["available_at"],
            "fund_directory_public_row_mismatch",
        )
        member = {
            k: row[k]
            for k in (
                "market",
                "instrument",
                "security_id",
                "security_type",
                "category",
                "name",
                "full_name",
                "fund_type",
                "fund_type_raw",
                "access_scope",
                "limit_20pct",
                "limit_20pct_status",
                "turnaround_status",
                "tdx_matched",
            )
            if k in row
        }
        member.update(fund_id=identity, exchange=args.exchange)
        return dict(
            asset=DEFINITION.identity,
            key=dict(exchange=args.exchange, instrument=args.code, fund_id=identity),
            directory_row=member,
            revision=version,
            available_at=release["available_at"],
            compatibility=function,
            publication_id=None,
            publication=None,
            batch_id=None,
            observed_at=None,
            received_at=None,
            snapshot_summary=None,
            supporting_evidence=[],
            originals=[],
            originals_state="no_original_metadata",
            evidence_gaps=[],
            evidence_diagnostics=[],
        )


def _metadata(conn, fact, args, market):
    # Binding and all supplementary reads are isolated from the public fact.
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        bindings = cursor.execute(
            "SELECT canonical_schema FROM mdf_fund.binding"
        ).fetchall()
        require(len(bindings) == 1, "fund_directory_binding_not_unique")
        schema = validate_schema(bindings[0]["canonical_schema"])
        params = dict(
            version=fact["revision"], cutoff=args.as_of, market=market, code=args.code
        )

        def fetch(query):
            return cursor.execute(
                sql.SQL(query).format(s=sql.Identifier(schema)), params
            ).fetchall()

        publications = fetch(_PUBLICATION)
        require(
            len(publications) == 1
            and publications[0]["decision"] in ("publish", "restore")
            and publications[0]["first_published_at"] == fact["available_at"],
            "fund_directory_publication_metadata_mismatch",
        )
        fact.update(
            publication=publications[0], publication_id=publications[0]["identity"]
        )
        snapshots = fetch(_SNAPSHOT)
        require(len(snapshots) == 1, "fund_directory_snapshot_metadata_missing")
        snapshot = snapshots[0]
        provenance = snapshot["provenance"] or {}
        fact.update(
            batch_id=snapshot["run_identity"],
            snapshot_summary=dict(
                sha256=snapshot["content_sha256"],
                digest_basis="canonical_directory_content",
                frozen_at=snapshot["frozen_at"],
                batch_received_at=snapshot["batch_received_at"],
                artifact_ref=provenance.get("artifact"),
            ),
        )
        rows = fetch(_EVIDENCE)
        require(len(rows) == 1, "fund_directory_member_metadata_missing_or_ambiguous")
        source = rows[0]
        require(
            (source["version_identity"], source["market"], source["instrument"])
            == (fact["revision"], market, args.code),
            "fund_directory_metadata_key_mismatch",
        )
        fact.update(
            observed_at=source["source_observed_at"], received_at=source["received_at"]
        )
        fact["directory_row"].update(
            raw_exchange_type=source["raw_exchange_type"],
            raw_exchange_subtype=source["raw_exchange_subtype"],
        )
        return source, provenance


def lookup(conn, args):
    instant(args.as_of)
    _code(args.code)
    require(args.exchange in ("SH", "SZ"), "fund_directory_exchange_invalid")
    require(
        args.revision is None or isinstance(args.revision, str) and args.revision,
        "revision_invalid",
    )
    market = {"SH": 1, "SZ": 0}[args.exchange]
    try:
        fact = _public_fact(conn, args, market)
    except ContractError as error:
        if error.args == (_UNAVAILABLE,):
            return None
        raise
    except RaiseException as error:
        if error.diag.message_primary == _UNAVAILABLE:
            return None
        raise
    if fact is None:
        return None
    try:
        source, provenance = _metadata(conn, fact, args, market)
        originals, supporting, gaps = official_originals(
            fact, source, roots=args.archive_root, verify=args.verify_originals
        )
        fact["originals"].extend(originals)
        fact["supporting_evidence"].extend(supporting)
        fact["evidence_gaps"].extend(gaps)
        tdx_evidence = dict(
            material_id=source["directory_material"],
            sha256=source["directory_sha256"],
            observed_at=source["directory_observed_at"],
            row_locator=source["row_locator"],
        )
        state = "not_claimed"
        if fact["directory_row"].get("tdx_matched") is not False or any(
            value is not None for value in tdx_evidence.values()
        ):
            original, state = directory_original(
                fact,
                source,
                provenance,
                roots=args.archive_root,
                verify=args.verify_originals,
            )
            if original is not None:
                fact["originals"].append(original)
        fact["supporting_evidence"].append(
            dict(
                purpose="tdx_directory_match",
                representation="normalized_directory_page",
                original_state=state,
                **tdx_evidence,
            )
        )
        if state not in ("matched", "not_checked", "not_claimed"):
            fact["evidence_gaps"].append(
                dict(role="tdx_directory_response", state=state)
            )
    except psycopg.Error as error:
        fact["evidence_gaps"].append("fund_directory_metadata_unavailable")
        fact["evidence_diagnostics"].append(
            dict(exception_class=type(error).__name__, sqlstate=error.sqlstate)
        )
    except ContractError as error:
        fact["evidence_gaps"].append(error.args[0])
    except ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError:
        fact["evidence_gaps"].append("fund_directory_metadata_invalid")
    if fact["originals"]:
        fact["originals_state"] = "response_metadata_retained"
    return fact
