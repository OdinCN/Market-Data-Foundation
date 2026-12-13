"""Explicit single-owner assembly; no default writer, timer, or provider."""

from contextlib import contextmanager
from hashlib import sha256

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_etf_list_publication import (
    postgres_etf_list_ledger,
)
from market_data_foundation.web.tdx_etf_list_write import EtfListWriter
from market_data_foundation.web.tdx_etf_pg_journal import PostgresEtfJournal


@contextmanager
def postgres_etf_writer(
    connector,
    *,
    namespace,
    directory,
    source,
    calendar,
    retained_contract=None,
    journal_mode="file",
    enabled=False,
):
    """Hold legacy and witness ownership locks before touching the journal.

    Caller must provision an isolated ledger and pass its existing journal.
    A failed ownership connection fences further submissions/execution. Closing
    drains the worker before releasing ownership. Scheduling stays paused.
    """
    require(enabled is True, "tdx_etf_list_write_opt_in_required")
    require(journal_mode in {"file", "postgres"}, "tdx_etf_journal_mode")
    scope = postgres_etf_list_ledger(connector, namespace)
    with scope() as ledger:
        owner = ledger.connection
        witness_key = int.from_bytes(
            sha256(namespace.encode()).digest()[:8], "big", signed=True
        )
        keys = (owner.execute("SELECT hashtext(%s)", (namespace,)).fetchone()[0],)
        keys = tuple(dict.fromkeys((*keys, witness_key)))
        held = []
        writer = None
        try:
            for key in keys:
                require(
                    owner.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[
                        0
                    ],
                    "tdx_etf_list_writer_busy",
                )
                held.append(key)

            def eligible():
                try:
                    return (
                        not owner.closed and owner.execute("SELECT true").fetchone()[0]
                    )
                except Exception:
                    return False

            @contextmanager
            def fenced_scope():
                # Ownership can disappear while a collector is in flight. Hold
                # an operation lock on the actual ledger connection so the next
                # owner cannot overlap that transaction after taking ownership.
                operation_key = int.from_bytes(
                    sha256((namespace + ":etf-operation").encode()).digest()[:8],
                    "big",
                    signed=True,
                )
                with scope() as current:
                    conn = current.connection
                    acquired = conn.execute(
                        "SELECT pg_try_advisory_lock(%s)", (operation_key,)
                    ).fetchone()[0]
                    require(acquired, "tdx_etf_list_operation_busy")
                    try:
                        require(eligible(), "tdx_live_capability_not_enabled")
                        yield current
                    finally:
                        if not conn.closed:
                            conn.execute(
                                "SELECT pg_advisory_unlock(%s)", (operation_key,)
                            )

            writer = EtfListWriter(
                directory,
                namespace=namespace,
                ledger_scope=fenced_scope,
                source=source,
                calendar=calendar,
                capability_enabled=eligible,
                retained_contract=retained_contract,
                journal=PostgresEtfJournal(fenced_scope)
                if journal_mode == "postgres"
                else None,
                periodic_enabled=False,
                enabled=True,
            )
            yield writer
        finally:
            if writer is not None:
                writer.close()
            if not owner.closed:
                for key in reversed(held):
                    owner.execute("SELECT pg_advisory_unlock(%s)", (key,))
