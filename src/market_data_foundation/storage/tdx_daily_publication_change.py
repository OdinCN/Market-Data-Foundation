"""Opt-in canonical ETF/index daily lifecycle commit evidence.

This is an incremental writer hook, not a declaration that an existing reader
projection is synchronized or that all historic writers have been fenced.
"""


from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import (
    Decision,
    Key,
    Kind,
    digest,
    instant,
    require,
)
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.runtime.release_resources import release_root

DEFINITIONS = {
    "etf": Key(Kind.DEFINITION, "mdf.market.tdx.etf.daily.native", "r1"),
    "index": Key(Kind.DEFINITION, "mdf.market.tdx.index.daily.native", "r1"),
}
_SQL = (
    release_root()
    / "db/tdx_kline_visibility/002_daily_publication_change.sql"
)


def install(connection, schema):
    validate_schema(schema)
    connection.execute(
        _SQL.read_text().replace(
            "__SCHEMA__", sql.Identifier(schema).as_string(connection)
        )
    )


class DailyPublicationTracker:
    """Use only on the explicitly reviewed formal daily ledger connection.

    Corrections are new immutable versions published by the existing writer;
    withdrawals/restores reference the original version. No values are rewritten.
    Missing commit metadata fails closed and retries keep the original occurrence.
    """

    def __init__(self, *, families=("etf", "index")):
        require(
            isinstance(families, tuple)
            and bool(families)
            and set(families) <= DEFINITIONS.keys(),
            "daily_tracking_family",
        )
        self.families = families

    def family(self, ledger, publication):
        version = ledger.get(publication.request.version)
        return next(
            (
                family
                for family, key in DEFINITIONS.items()
                if family in self.families and version.definition == key
            ),
            None,
        )

    def record(self, ledger, publication, *, created):
        family = self.family(ledger, publication)
        if family is None:
            return
        conn = ledger.connection
        require(
            conn.info.transaction_status == TransactionStatus.INTRANS,
            "daily_tracking_publication_transaction_required",
        )
        require(
            conn.execute("SHOW track_commit_timestamp").fetchone() == ("on",),
            "daily_tracking_commit_clock_required",
        )
        request = publication.request
        require(
            request.decision in {Decision.PUBLISH, Decision.WITHDRAW, Decision.RESTORE},
            "daily_tracking_decision_unsupported",
        )
        version = ledger.get(request.version)
        expected = (
            family,
            request.identity,
            request.occurrence,
            version.identity,
            version.content_digest,
            request.decision.value,
            publication.decision_at,
            publication.usable_at,
            request.effective_at,
        )
        table = sql.Identifier(ledger.schema, "daily_publication_change")
        columns = sql.SQL(
            "family,publication_id,occurrence,version_id,content_digest,decision,"
            "decision_at,usable_at,effective_at"
        )
        if created:
            conn.execute(
                sql.SQL(
                    "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT DO NOTHING"
                ).format(table, columns, sql.SQL(",").join([sql.Placeholder()] * 9)),
                expected,
            )
        row = conn.execute(
            sql.SQL("SELECT {} FROM {} WHERE publication_id=%s").format(columns, table),
            (request.identity,),
        ).fetchone()
        require(row == expected, "daily_tracking_existing_publication_unregistered")

    def seal(self, ledger, publication):
        conn = ledger.connection
        require(
            conn.info.transaction_status == TransactionStatus.IDLE,
            "daily_tracking_postcommit_observation_required",
        )
        table = sql.Identifier(ledger.schema, "daily_publication_change")
        with conn.transaction():
            if self.family(ledger, publication) is None:
                return
            conn.execute(
                sql.SQL("""
                    UPDATE {t} SET committed_at=pg_xact_commit_timestamp(xmin),
                        independently_observed_at=clock_timestamp()
                    WHERE publication_id=%s AND committed_at IS NULL
                        AND pg_xact_commit_timestamp(xmin) IS NOT NULL
                """).format(t=table),
                (publication.request.identity,),
            )
            row = conn.execute(
                sql.SQL("SELECT committed_at FROM {} WHERE publication_id=%s").format(
                    table
                ),
                (publication.request.identity,),
            ).fetchone()
            require(
                row is not None and row[0] is not None, "daily_tracking_commit_unknown"
            )


def snapshot(connection, schema, family, cutoff):
    """A deterministic change token over decisions actually committed by cutoff.

    Includes each occurrence, so same-version withdraw/restore changes the token.
    An incremental token alone never enables a default weekly materialization.
    """
    validate_schema(schema)
    require(family in DEFINITIONS, "daily_tracking_family")
    instant(cutoff)
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            sql.SQL("""
                SELECT publication_id,occurrence,version_id,content_digest,decision,
                    greatest(usable_at,coalesce(effective_at,usable_at),
                        coalesce(committed_at,
                            CASE WHEN current_setting('track_commit_timestamp')='on'
                                 THEN pg_xact_commit_timestamp(xmin) END)) visible_at,
                    coalesce(committed_at,
                        CASE WHEN current_setting('track_commit_timestamp')='on'
                             THEN pg_xact_commit_timestamp(xmin) END) commit_at
                FROM {} WHERE family=%s AND decision_at<=%s
                ORDER BY publication_id COLLATE "C"
            """).format(sql.Identifier(schema, "daily_publication_change")),
            (family, cutoff),
        )
        rows = cursor.fetchall()
    require(
        all(row["commit_at"] is not None for row in rows),
        "daily_tracking_commit_unknown",
    )
    events = [
        {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in row.items()}
        for row in rows
        if row["visible_at"] <= cutoff
    ]
    return dict(
        family=family,
        status="incremental_only",
        complete=False,
        change_token=digest(encoded(events)),
        events=events,
    )
