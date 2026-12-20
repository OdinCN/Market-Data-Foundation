"""Explicit stock weekly projection over an isolated canonical ledger."""

import re

from psycopg import sql
from psycopg.pq import TransactionStatus

from market_data_foundation.canonical.model import require
from market_data_foundation.runtime.release_resources import release_root
from market_data_foundation.storage import tdx_kline_visibility

SQL_DIR = release_root() / "db/tdx_stock_weekly"
FAMILY = "stock-weekly"
PUBLIC_SIGNATURE = (
    "mdf_stock.weekly_at(timestamptz,integer,text,date,date,text,integer,integer)"
)
BINDING = re.compile(
    r'\bFROM\s+"?([a-z_][a-z0-9_]{0,62})"?\."?'
    r'(stock_weekly_facts_at|weekly_facts_at)"?\s*\(',
    flags=re.IGNORECASE,
)

# Column types from the retained projection consumed by #78 stock lineage.
_TABLES = {
    "records": "kind:text identity:text revision:text payload:text",
    "contents": "version_identity:text digest:text payload:bytea",
    "publications": (
        "identity:text occurrence:text version_identity:text decision_at:timestamptz "
        "payload:text"
    ),
    "weekly_release": (
        "family:text version_identity:text content_digest:text "
        "provenance:jsonb row_count:int8"
    ),
    "weekly_bar": (
        "family:text version_identity:text ordinal:int8 market:int2 instrument:text "
        "trading_day:date week_start:date week_end:date source_native_day:date "
        "received_at:timestamptz is_final:bool open:int8 high:int8 low:int8 close:int8 "
        "volume:int8 amount:int8 categories:_text extra:json"
    ),
    "weekly_publication": (
        "family:text version_identity:text publication_id:text decision_at:timestamptz "
        "usable_at:timestamptz usable_iso:text"
    ),
    "kline_commit_evidence": (
        "family:text version_id:text committed_at:timestamptz "
        "independently_observed_at:timestamptz"
    ),
    "stock_weekly_publication": "family:text version_identity:text publication_id:text",
}


def _check_tables(conn, schema):
    rows = conn.execute(
        """
        SELECT c.relname,c.relkind,c.relowner=current_user::regrole,
               coalesce(jsonb_object_agg(a.attname,t.typname)
                   FILTER (WHERE t.oid IS NOT NULL),'{}')
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_catalog.pg_attribute a
               ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
        LEFT JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
        WHERE n.nspname=%s AND c.relname=ANY(%s)
        GROUP BY c.relname,c.relkind,c.relowner
        """,
        (schema, list(_TABLES)),
    ).fetchall()
    found = {name for name, _, _, _ in rows}
    require(
        {"records", "contents", "publications"} <= found,
        "stock_weekly_canonical_tables_required",
    )
    for name, kind, owned, columns in rows:
        require(
            owned and kind == "r",
            "stock_weekly_table_owner_or_kind",
        )
        require(
            columns == dict(pair.split(":") for pair in _TABLES[name].split()),
            "stock_weekly_table_shape",
        )
    retained = {"weekly_release", "weekly_bar", "weekly_publication"}.intersection(
        found
    )
    require(
        len(retained) in (0, 3),
        "stock_weekly_retained_tables_incomplete",
    )
    return bool(retained)


def install(ledger):
    """Keep provisioned release rows and ACLs. A fresh reader is owner-only."""
    conn, schema = ledger.connection, sql.Identifier(ledger.schema)
    require(
        conn.info.transaction_status == TransactionStatus.IDLE,
        "stock_weekly_install_requires_idle_connection",
    )
    with conn.transaction():
        conn.execute("SET LOCAL search_path=pg_catalog")
        conn.execute("SET LOCAL lock_timeout='2s'")
        retained = _check_tables(conn, ledger.schema)
        conn.execute(
            sql.SQL("LOCK TABLE {}.publications IN SHARE ROW EXCLUSIVE MODE").format(
                schema
            )
        )
        existing = conn.execute(
            """SELECT pg_get_functiondef(p.oid),
                      p.proowner=current_user::regrole AND p.prosecdef
                          AND p.provolatile='s',
                      EXISTS (
                          SELECT FROM aclexplode(
                              coalesce(p.proacl,acldefault('f',p.proowner))
                          ) a
                          WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
                      )
               FROM pg_proc p WHERE p.oid=to_regprocedure(%s)""",
            (PUBLIC_SIGNATURE,),
        ).fetchone()
        if existing:
            definition, owned, public_execute = existing
            bindings = BINDING.findall(definition)
            require(
                retained
                and owned
                and not public_execute
                and len(bindings) == 1
                and bindings[0][0] == ledger.schema,
                "stock_weekly_public_binding_mismatch",
            )
            if bindings[0][1] == "weekly_facts_at":
                require(
                    _relation(ledger, "weekly_family") is not None
                    and conn.execute(
                        sql.SQL(
                            "SELECT 1 FROM {}.weekly_family WHERE family='stock'"
                        ).format(schema)
                    ).fetchone()
                    is not None,
                    "stock_weekly_legacy_family_required",
                )
        conn.execute("CREATE SCHEMA IF NOT EXISTS mdf_stock")
        require(
            conn.execute(
                """SELECT nspowner=current_user::regrole FROM pg_namespace
                   WHERE nspname='mdf_stock'"""
            ).fetchone()[0],
            "stock_weekly_public_schema_owner",
        )
        if retained:
            require(
                not conn.execute(
                    sql.SQL("""
                        SELECT EXISTS (
                            SELECT FROM {s}.weekly_publication p
                            JOIN {s}.publications c ON c.identity=p.publication_id
                            WHERE p.family='stock'
                              AND (c.payload::jsonb->'value')
                                  ? 'stock_weekly_commit_required'
                        )""").format(s=schema)
                ).fetchone()[0],
                "stock_weekly_legacy_marker_conflict",
            )
        else:
            require(
                not conn.execute(
                    sql.SQL("""
                        SELECT EXISTS (
                            SELECT FROM {s}.publications p
                            JOIN {s}.records r ON r.identity=p.version_identity
                            WHERE r.kind='DatasetVersion' AND r.revision=''
                              AND r.payload::jsonb#>>%s = %s
                              AND r.payload::jsonb#>>%s = 'r1'
                        )""").format(s=schema),
                    (
                        ["value", "definition", "value", "identity"],
                        "mdf.market.tdx.stock.weekly.native",
                        ["value", "definition", "value", "revision"],
                    ),
                ).fetchone()[0],
                "stock_weekly_retained_tables_required",
            )
        if _relation(ledger, "kline_commit_evidence") is None:
            tdx_kline_visibility.install(conn, ledger.schema)
            conn.execute(
                sql.SQL(
                    "REVOKE ALL ON FUNCTION {}.kline_visible_at(text,text,timestamptz)"
                    " FROM PUBLIC"
                ).format(schema)
            )
        for name in ("001_projection.sql", "002_read.sql", "003_access.sql"):
            conn.execute(
                (SQL_DIR / name)
                .read_text()
                .replace("__SCHEMA__", schema.as_string(conn))
            )


def _relation(ledger, name):
    return ledger.connection.execute(
        "SELECT to_regclass(%s)", (f"{ledger.schema}.{name}",)
    ).fetchone()[0]


def prepare_publish(ledger):
    installed, tracked, definition = ledger.connection.execute(
        """SELECT to_regprocedure(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL,
                  current_setting('track_commit_timestamp')='on',
                  pg_get_functiondef(to_regprocedure(%s))""",
        (
            f"{ledger.schema}.stock_weekly_project(text)",
            f"{ledger.schema}.stock_weekly_visible_publication",
            PUBLIC_SIGNATURE,
        ),
    ).fetchone()
    require(
        installed
        and definition is not None
        and BINDING.findall(definition) == [(ledger.schema, "stock_weekly_facts_at")],
        "stock_weekly_projection_required",
    )
    require(tracked, "tdx_stock_weekly_commit_tracking_required")


def project(ledger, publication):
    ledger.connection.execute(
        sql.SQL("SELECT {}.stock_weekly_project(%s)").format(
            sql.Identifier(ledger.schema)
        ),
        (publication.request.identity,),
    )
    tdx_kline_visibility.register(
        ledger.connection, ledger.schema, FAMILY, publication.request.occurrence
    )


def seal(ledger, publication):
    with ledger.connection.transaction():
        checked = available_at(ledger, publication)
    require(checked is not None, "tdx_stock_weekly_commit_evidence_missing")
    row = tdx_kline_visibility.seal(
        ledger.connection, ledger.schema, FAMILY, publication.request.occurrence
    )
    require(
        row is not None
        and publication.decision_at <= row[0] <= row[1]
        and checked == max(publication.usable_at, row[0]),
        "tdx_stock_weekly_commit_evidence_missing",
    )


def available_at(ledger, publication):
    if _relation(ledger, "stock_weekly_visible_publication") is None:
        return None
    row = ledger.connection.execute(
        sql.SQL("""
            SELECT p.usable_at FROM {s}.stock_weekly_visible_publication p
            JOIN {s}.publications c ON c.identity=p.publication_id
            WHERE p.commit_required AND c.occurrence=%s AND p.publication_id=%s
              AND p.version_identity=%s AND p.logical_usable_at=%s
        """).format(s=sql.Identifier(ledger.schema)),
        (
            publication.request.occurrence,
            publication.request.identity,
            publication.request.version.identity,
            publication.usable_at,
        ),
    ).fetchone()
    return row[0] if row else None
