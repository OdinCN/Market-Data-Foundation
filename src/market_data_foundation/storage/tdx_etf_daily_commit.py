"""Explicit commit-clock binding to an already installed ETF daily projection."""


from psycopg import sql

from market_data_foundation.canonical.model import require
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.runtime.release_resources import release_root
from market_data_foundation.storage.tdx_daily_publication_change import install

SQL_PATH = (
    release_root()
    / "db/tdx_kline_visibility/003_etf_daily_commit.sql"
)


def bind_retained_projection(connection, schema, *, enabled=False):
    """Install atomically; preserve old decisions, bars, contracts and clocks."""
    require(enabled is True, "etf_daily_commit_binding_opt_in_required")
    validate_schema(schema)
    with connection.transaction():
        connection.execute(
            sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(
                sql.Identifier(schema, "publications")
            )
        )
        require(
            connection.execute("SHOW track_commit_timestamp").fetchone() == ("on",),
            "daily_tracking_commit_clock_required",
        )
        for name in ("etf_daily_version", "etf_daily_bar", "etf_daily_decision"):
            require(
                connection.execute(
                    "SELECT to_regclass(%s)", (schema + "." + name,)
                ).fetchone()[0]
                is not None,
                "etf_daily_projection_required",
            )
        require(
            connection.execute(
                "SELECT EXISTS(SELECT FROM pg_trigger WHERE tgrelid=%s::regclass "
                "AND tgname='etf_daily_publication_incremental' AND tgenabled='O')",
                (schema + ".publications",),
            ).fetchone()[0],
            "etf_daily_projection_trigger_required",
        )
        install(connection, schema)
        connection.execute(
            SQL_PATH.read_text().replace(
                "__SCHEMA__", sql.Identifier(schema).as_string(connection)
            )
        )
