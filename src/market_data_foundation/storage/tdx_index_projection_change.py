"""Opt-in evidence at the real index projection transaction boundary.

This observes Store.publish, including coverage/read-through and zero-release
decisions. It does not qualify historical inputs or enable a weekly default.
"""


from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import digest, instant, require
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.runtime.release_resources import release_root

MIGRATION = (
    release_root()
    / "db/tdx_kline_visibility/004_index_projection_change.sql"
)


def bind(connection, schema, *, enabled=False):
    """Atomically attach to both existing projection publication tables."""
    require(enabled is True, "index_projection_tracking_opt_in_required")
    validate_schema(schema)
    with connection.transaction():
        require(
            connection.execute("SHOW track_commit_timestamp").fetchone() == ("on",),
            "index_projection_commit_clock_required",
        )
        for name in (
            "index_kline_release",
            "index_kline_ingest",
            "index_kline_bar",
            "index_kline_empty",
        ):
            require(
                connection.execute(
                    "SELECT to_regclass(%s)", (schema + "." + name,)
                ).fetchone()[0]
                is not None,
                "index_projection_required",
            )
            connection.execute(
                sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(
                    sql.Identifier(schema, name)
                )
            )
        connection.execute(
            MIGRATION.read_text().replace(
                "__SCHEMA__", sql.Identifier(schema).as_string(connection)
            )
        )


def seal(connection, schema):
    """Persist physical clocks before PG ages out the transaction metadata."""
    validate_schema(schema)
    require(
        connection.info.transaction_status == TransactionStatus.IDLE,
        "index_projection_postcommit_observation_required",
    )
    with connection.transaction():
        connection.execute(
            sql.SQL("""
                UPDATE {} SET committed_at=pg_xact_commit_timestamp(xmin),
                    observed_at=clock_timestamp()
                WHERE committed_at IS NULL
                  AND pg_xact_commit_timestamp(xmin) IS NOT NULL
            """).format(sql.Identifier(schema, "index_projection_change"))
        )


def snapshot(connection, schema, cutoff):
    """A point-in-time token; missing clocks fail closed, never imply coverage."""
    validate_schema(schema)
    instant(cutoff)
    with connection.cursor(row_factory=dict_row) as cur:
        cur.execute(
            sql.SQL("""
                SELECT event_id,publication_id,source_version,route,decision,
                    greatest(declared_at,coalesce(committed_at,
                        CASE WHEN current_setting('track_commit_timestamp')='on'
                             THEN pg_xact_commit_timestamp(xmin) END)) visible_at,
                    coalesce(committed_at,
                        CASE WHEN current_setting('track_commit_timestamp')='on'
                             THEN pg_xact_commit_timestamp(xmin) END) commit_at
                FROM {} WHERE declared_at<=%s ORDER BY event_id COLLATE "C"
            """).format(sql.Identifier(schema, "index_projection_change")),
            (cutoff,),
        )
        rows = cur.fetchall()
    require(
        all(row["commit_at"] is not None for row in rows),
        "index_projection_commit_unknown",
    )
    events = [
        {
            key: value.isoformat() if hasattr(value, "isoformat") else value
            for key, value in row.items()
        }
        for row in rows
        if row["visible_at"] <= cutoff
    ]
    return dict(
        family="index",
        status="incremental_projection_only",
        complete=False,
        change_token=digest(encoded(events)),
        events=events,
    )
