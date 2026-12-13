"""Use the existing live-workbench PG journal without copying old records."""

from uuid import UUID

from psycopg import sql
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_etf_list_publication import KIND
from market_data_foundation.historical.tdx_workbench_read import (
    WorkbenchReadUnavailable,
)


class PostgresEtfJournal:
    """Explicit adapter to pre-provisioned live_jobs/heads/strategies tables.

    The factory supplies a fenced scope for every operation. No table is created,
    no old job is imported or normalized, and other kinds are never updated.
    """

    def __init__(self, ledger_scope):
        self.scope = ledger_scope
        with self.scope() as ledger:
            for name in ("live_jobs", "live_heads", "live_strategies"):
                require(
                    ledger.connection.execute(
                        "SELECT to_regclass(%s)", (ledger.schema + "." + name,)
                    ).fetchone()[0]
                    is not None,
                    "tdx_etf_pg_journal_not_provisioned",
                )

    def read(self, identity):
        with self.scope() as ledger:
            row = ledger.connection.execute(
                sql.SQL("SELECT job FROM {} WHERE kind=%s AND request_id=%s").format(
                    sql.Identifier(ledger.schema, "live_jobs")
                ),
                (KIND, UUID(identity)),
            ).fetchone()
        if row is None:
            raise WorkbenchReadUnavailable("job_not_found", 404)
        return row[0]

    def identities(self):
        with self.scope() as ledger:
            rows = ledger.connection.execute(
                sql.SQL(
                    "SELECT request_id FROM {} WHERE kind=%s "
                    "ORDER BY job->>'created_at',request_id LIMIT 10001"
                ).format(sql.Identifier(ledger.schema, "live_jobs")),
                (KIND,),
            ).fetchall()
        require(len(rows) <= 10000, "tdx_etf_pg_journal_budget")
        return [str(row[0]) for row in rows]

    def save(self, job):
        require(job.get("kind") == KIND, "tdx_etf_pg_journal_kind")
        identity = UUID(job["request_id"])
        with self.scope() as ledger, ledger.connection.transaction():
            conn = ledger.connection
            table = sql.Identifier(ledger.schema, "live_jobs")
            row = conn.execute(
                sql.SQL(
                    "SELECT job FROM {} WHERE kind=%s AND request_id=%s FOR UPDATE"
                ).format(table),
                (KIND, identity),
            ).fetchone()
            if row is None:
                require(job["state"] == "QUEUED", "tdx_etf_pg_journal_initial_state")
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {} (kind,request_id,job) VALUES (%s,%s,%s)"
                    ).format(table),
                    (KIND, identity, Jsonb(job)),
                )
                return
            old = row[0]
            if old == job:
                return
            require(
                old.get("state") not in {"COMPLETE", "FAILED"},
                "tdx_etf_pg_journal_terminal_immutable",
            )
            require(
                all(
                    old.get(k) == job.get(k)
                    for k in (
                        "request_id",
                        "kind",
                        "intent",
                        "adopted_scope",
                        "created_at",
                        "origin",
                        "strategy_id",
                        "scheduled_for",
                        "acquisition_mode",
                    )
                ),
                "tdx_etf_pg_journal_intent_conflict",
            )
            conn.execute(
                sql.SQL("UPDATE {} SET job=%s WHERE kind=%s AND request_id=%s").format(
                    table
                ),
                (Jsonb(job), KIND, identity),
            )
            if job["state"] == "COMPLETE" and job["new_versions"]:
                result = {
                    k: job[k]
                    for k in (
                        "publication_request_id",
                        "rows",
                        "versions",
                        "unchanged",
                        "new_versions",
                    )
                }
                conn.execute(
                    sql.SQL("""
                        INSERT INTO {} (kind,fingerprint,result) VALUES (%s,%s,%s)
                        ON CONFLICT (kind) DO UPDATE
                        SET fingerprint=EXCLUDED.fingerprint,result=EXCLUDED.result
                    """).format(sql.Identifier(ledger.schema, "live_heads")),
                    (KIND, job["business_fingerprint"], Jsonb(result)),
                )

    def policy(self):
        with self.scope() as ledger:
            row = ledger.connection.execute(
                sql.SQL("SELECT payload FROM {} WHERE kind=%s").format(
                    sql.Identifier(ledger.schema, "live_strategies")
                ),
                (KIND,),
            ).fetchone()
        require(row is not None, "tdx_etf_pg_journal_strategy_missing")
        return row[0]

    def save_policy(self, policy):
        with self.scope() as ledger:
            updated = ledger.connection.execute(
                sql.SQL("UPDATE {} SET payload=%s WHERE kind=%s").format(
                    sql.Identifier(ledger.schema, "live_strategies")
                ),
                (Jsonb(policy), KIND),
            ).rowcount
        require(updated == 1, "tdx_etf_pg_journal_strategy_missing")
