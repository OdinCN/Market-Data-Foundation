"""ETF delegation for a retained host with the existing shared worker API."""

from psycopg import sql

from market_data_foundation.canonical.model import Key, Kind, require
from market_data_foundation.canonical.postgres import PostgresLedger
from market_data_foundation.historical.fund_roster_contract import DEFINITION
from market_data_foundation.web.tdx_etf_shared_writer import shared_etf_writer


class ExistingSource:
    """Adapt the retained source's explicit sector-store argument."""

    def __init__(self, source):
        self.source = source

    def scope(self, kind):
        return self.source.scope(kind)

    def for_scope(self, kind, scope):
        return ExistingSource(self.source.for_scope(kind, scope))

    def collect(self, kind, directory, ledger):
        from market_data_foundation.web.tdx_live_workbench import PgSectorStore

        return self.source.collect(kind, directory, ledger, PgSectorStore(ledger))


def bind_writer(runtime, owner):
    """Called by the existing worker after it acquires its namespace lock."""
    ledger = PostgresLedger(owner, runtime.schema)
    row = owner.execute(
        sql.SQL("SELECT result FROM {} WHERE kind='etf-list'").format(
            sql.Identifier(ledger.schema, "live_heads")
        )
    ).fetchone()
    require(row is not None, "tdx_etf_retained_head_required")
    version = ledger.get(Key(Kind.VERSION, row[0]["versions"][0]))
    require(
        version.definition == DEFINITION.key, "tdx_etf_retained_definition_required"
    )
    binding = ledger.get(version.binding)
    contract = (ledger.get(binding.source), ledger.get(version.definition), binding)
    return shared_etf_writer(
        owner,
        runtime.connector,
        namespace=runtime.schema,
        directory=runtime.artifact,
        source=ExistingSource(runtime.source),
        calendar=runtime.calendar,
        retained_contract=contract,
        capability_enabled=lambda: runtime.is_enabled("etf-list"),
    )
