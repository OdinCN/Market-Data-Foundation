"""Commit visibility shared by native K-line producers and readers."""


from psycopg import sql
from psycopg.pq import TransactionStatus

from market_data_foundation.canonical.model import require
from market_data_foundation.runtime.release_resources import release_root

_SQL = (
    release_root()
    / "db"
    / "tdx_kline_visibility"
    / "001_commit_evidence.sql"
)


def install(connection, schema):
    connection.execute(
        _SQL.read_text().replace(
            "__SCHEMA__", sql.Identifier(schema).as_string(connection)
        )
    )


def register(connection, schema, family, version_id):
    """Register a strict version atomically with its data and release."""
    require(
        connection.info.transaction_status == TransactionStatus.INTRANS,
        "tdx_kline_visibility_requires_publication_transaction",
    )
    connection.execute(
        sql.SQL("INSERT INTO {} (family,version_id) VALUES (%s,%s)").format(
            sql.Identifier(schema, "kline_commit_evidence")
        ),
        (family, version_id),
    )


def seal(connection, schema, family, version_id):
    """Persist database COMMIT evidence observed outside the publication."""
    require(
        connection.info.transaction_status == TransactionStatus.IDLE,
        "tdx_kline_visibility_requires_postcommit_observation",
    )
    table = sql.Identifier(schema, "kline_commit_evidence")
    with connection.transaction():
        row = connection.execute(
            sql.SQL("""
                WITH observation AS MATERIALIZED (
                    SELECT CASE WHEN current_setting('track_commit_timestamp')='on'
                                THEN pg_xact_commit_timestamp(xmin) END AS committed,
                           clock_timestamp() AS observed
                    FROM {t}
                    WHERE (family,version_id)=(%s,%s) AND committed_at IS NULL
                )
                UPDATE {t} e
                SET committed_at=o.committed, independently_observed_at=o.observed
                FROM observation o
                WHERE (e.family,e.version_id)=(%s,%s) AND e.committed_at IS NULL
                  AND o.committed <= o.observed
                RETURNING e.committed_at,e.independently_observed_at
            """).format(t=table),
            (family, version_id, family, version_id),
        ).fetchone()
        if row is None:
            row = connection.execute(
                sql.SQL("""
                    SELECT committed_at,independently_observed_at FROM {}
                    WHERE (family,version_id)=(%s,%s) AND committed_at IS NOT NULL
                """).format(table),
                (family, version_id),
            ).fetchone()
    return row
