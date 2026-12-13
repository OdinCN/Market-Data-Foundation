"""Delegate ETF execution inside the existing PG namespace owner's worker.

The caller retains submission, scheduling, source selection and all other kinds.
This adapter never acquires the shared owner lock or starts a second worker.
"""

import re
from contextlib import contextmanager
from hashlib import sha256

from market_data_foundation.canonical.model import require
from market_data_foundation.canonical.postgres import PostgresLedger
from market_data_foundation.web.tdx_etf_pg_journal import PostgresEtfJournal


class SharedEtfOwnership:
    def __init__(self, owner, connector, namespace):
        require(
            re.fullmatch(r"mdf_p3_canonical_kernel_r1_tdx_live_[a-z0-9_]+", namespace)
            and len(namespace) <= 63,
            "tdx_live_schema",
        )
        self.owner, self.connector, self.namespace = owner, connector, namespace
        require(self.eligible(), "tdx_etf_shared_owner_required")

    def eligible(self):
        if self.owner.closed or not self.owner.autocommit:
            return False
        try:
            return self.owner.execute(
                """SELECT EXISTS (
                    SELECT FROM pg_locks WHERE locktype='advisory' AND granted
                    AND pid=pg_backend_pid() AND objsubid=1
                    AND classid=((hashtext(%s)::bigint >> 32) & 4294967295)::oid
                    AND objid=(hashtext(%s)::bigint & 4294967295)::oid
                ) AND EXISTS (
                    SELECT FROM pg_namespace WHERE nspname=%s
                    AND nspowner=(SELECT oid FROM pg_roles WHERE rolname=current_user)
                )""",
                (self.namespace,) * 3,
            ).fetchone() == (True,)
        except Exception:
            return False

    @contextmanager
    def scope(self):
        require(self.eligible(), "tdx_etf_shared_owner_required")
        key = int.from_bytes(
            sha256((self.namespace + ":etf-operation").encode()).digest()[:8],
            "big",
            signed=True,
        )
        with self.connector() as conn:
            require(conn.autocommit, "tdx_etf_list_autocommit_required")
            require(
                conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0],
                "tdx_etf_list_operation_busy",
            )
            try:
                require(self.eligible(), "tdx_etf_shared_owner_required")
                yield PostgresLedger(conn, self.namespace)
            finally:
                if not conn.closed:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (key,))


def shared_etf_writer(
    owner,
    connector,
    *,
    namespace,
    directory,
    source,
    calendar,
    retained_contract,
    capability_enabled,
):
    """Reuse the original ledger, PG journal and artifacts under its held lock."""
    from market_data_foundation.web.tdx_etf_list_write import EtfListWriter

    ownership = SharedEtfOwnership(owner, connector, namespace)
    with ownership.scope() as ledger:
        require(
            isinstance(retained_contract, tuple)
            and len(retained_contract) == 3
            and all(ledger.get(item.key) == item for item in retained_contract),
            "tdx_etf_list_retained_contract_mismatch",
        )
    return EtfListWriter(
        directory,
        namespace=namespace,
        ledger_scope=ownership.scope,
        journal=PostgresEtfJournal(ownership.scope),
        source=source,
        calendar=calendar,
        retained_contract=retained_contract,
        capability_enabled=lambda: ownership.eligible() and capability_enabled(),
        enabled=True,
        periodic_enabled=False,
        shared_ownership=ownership,
    )
