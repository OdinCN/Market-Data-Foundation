"""Existing public SQL functions, in one repeatable, read-only transaction.

No schema installation, projection rebuild or legacy runtime is required.
The connector is supplied by the host; this module loads no secrets.
"""

import re
from contextlib import contextmanager

from psycopg import sql
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.canonical.postgres import PostgresLedger, validate_schema
from market_data_foundation.historical.fund_roster import (
    FundReadUnavailable,
    FundRosterReader,
)
from market_data_foundation.historical.index_picker import MEMBERS
from market_data_foundation.historical.index_relational_reader import (
    RelationalIndexCatalogReader,
)


def public_namespace(schema):
    require(
        isinstance(schema, str)
        and len(schema) <= 63
        and re.fullmatch(r"mdf_fund(?:_[a-z0-9_]+)?", schema),
        "unsafe_fund_public_namespace",
    )
    return schema


class PostgresFundStore:
    def __init__(self, connection, public_schema, index_schema=None):
        self.connection = connection
        self.schema = public_namespace(public_schema)
        self.index_schema = validate_schema(index_schema) if index_schema else None

    def fetch(self, statement, params=()):
        try:
            with self.connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    sql.SQL(statement).format(s=sql.Identifier(self.schema)), params
                )
                return cursor.fetchall()
        except RaiseException as error:
            if error.diag.message_primary == "tdx_etf_version_unavailable":
                raise ContractError("tdx_etf_version_unavailable") from None
            raise FundReadUnavailable() from None

    def funds(self, cutoff, fixed):
        releases = self.fetch(
            "SELECT version_identity,available_at FROM {s}.release_at(%s,%s)",
            (cutoff, fixed),
        )
        if not releases:
            return None, [], "no_publication"
        release = releases[0]
        version = release["version_identity"]
        found = self.connection.execute(
            "SELECT to_regprocedure(%s)",
            (self.schema + ".classified_members_at(timestamp with time zone,text)",),
        ).fetchone()[0]
        function = "classified_members_at" if found else "members_at"
        rows = self.fetch(f"SELECT * FROM {{s}}.{function}(%s,%s)", (cutoff, version))
        source_rows = self.fetch(
            """SELECT market,instrument,source_url,source_id,raw_sha256,
            raw_exchange_type,raw_exchange_subtype,source_observed_at,received_at
            FROM {s}.member_evidence WHERE version_identity=%s""",
            (version,),
        )
        sources = {(r["market"], r["instrument"]): r for r in source_rows}
        for row in rows:
            source = sources.get((row["market"], row["instrument"]))
            row["member_evidence"] = [source] if source else []
        return (
            dict(version=version, available_at=release["available_at"]),
            rows,
            function,
        )

    def indices(self, cutoff, fixed):
        if fixed == "none":
            return None, []
        if self.index_schema is None:
            if fixed:
                raise FundReadUnavailable("fund_roster_index_binding_missing")
            return None, []
        catalog = RelationalIndexCatalogReader(
            PostgresLedger(self.connection, self.index_schema)
        )
        selected = catalog.select(cutoff, fixed, projection="summary")
        if not selected:
            return None, []
        version = selected["version_identity"]
        return version, catalog.fetch(MEMBERS, (version,))


def fund_roster_session(public_schema, *, index_schema=None, connector=None):
    public_namespace(public_schema)
    if index_schema:
        validate_schema(index_schema)
    if connector is None:
        from market_data_foundation.storage.tdx_p0 import connect

        connector = connect

    @contextmanager
    def read():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            now = connection.execute("SELECT transaction_timestamp()").fetchone()[0]
            yield FundRosterReader(
                PostgresFundStore(connection, public_schema, index_schema),
                clock=lambda: now,
            )

    return read
