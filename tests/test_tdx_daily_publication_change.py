"""Daily lifecycle tokens exclude future commits and non-daily definitions."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from psycopg.pq import TransactionStatus

from market_data_foundation.canonical.model import ContractError, Key, Kind
from market_data_foundation.storage.tdx_daily_publication_change import (
    DEFINITIONS,
    DailyPublicationTracker,
    snapshot,
)

AT = datetime(2026, 12, 13, tzinfo=UTC)
SCHEMA = "mdf_p3_canonical_kernel_r1_daily_fixture"


class Connection:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self, **_options):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        pass

    def execute(self, _sql, _params):
        pass

    def fetchall(self):
        return deepcopy(self.rows)


def event(identity, at, decision="publish", version="original"):
    return dict(
        publication_id=identity,
        occurrence=identity,
        version_id=version,
        content_digest="a" * 64,
        decision=decision,
        visible_at=at,
        commit_at=at,
    )


def test_tokens_track_same_version_lifecycle_keep_historical_cutoffs():
    conn = Connection([event("first", AT)])
    original = snapshot(conn, SCHEMA, "etf", AT)
    assert original["complete"] is False
    assert original["status"] == "incremental_only"
    conn.rows.append(event("withdraw", AT + timedelta(seconds=1), "withdraw"))
    assert snapshot(conn, SCHEMA, "etf", AT) == original
    withdrawn = snapshot(conn, SCHEMA, "etf", AT + timedelta(seconds=1))
    assert withdrawn["change_token"] != original["change_token"]
    conn.rows.append(event("restore", AT + timedelta(seconds=2), "restore"))
    restored = snapshot(conn, SCHEMA, "etf", AT + timedelta(seconds=2))
    assert len({r["version_id"] for r in restored["events"]}) == 1
    assert restored["change_token"] != withdrawn["change_token"]
    conn.rows.append(event("correct", AT + timedelta(seconds=3), version="correction"))
    assert (
        snapshot(conn, SCHEMA, "etf", AT + timedelta(seconds=3))["change_token"]
        != restored["change_token"]
    )


def test_unknown_commit_clock_blocks_a_token():
    row = event("missing-clock", AT)
    row["commit_at"] = None
    with pytest.raises(ContractError, match="commit_unknown"):
        snapshot(Connection([row]), SCHEMA, "index", AT)


@pytest.mark.parametrize("family", ["etf", "index"])
def test_exact_daily_definition_binding_excludes_directory_and_weekly(family):
    tracker = DailyPublicationTracker()
    key = DEFINITIONS[family]
    version = SimpleNamespace(definition=key)
    ledger = SimpleNamespace(get=lambda _key: version)
    publication = SimpleNamespace(request=SimpleNamespace(version="version"))
    assert tracker.family(ledger, publication) == family
    for suffix in ("directory", "weekly.native", "daily.native.unreviewed"):
        version.definition = Key(
            Kind.DEFINITION, f"mdf.market.tdx.{family}.{suffix}", "r1"
        )
        assert tracker.family(ledger, publication) is None


def test_postcommit_seal_owns_reads_on_non_autocommit_connections():
    class StrictConnection:
        info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

        @contextmanager
        def transaction(self):
            self.info.transaction_status = TransactionStatus.INTRANS
            try:
                yield
            finally:
                self.info.transaction_status = TransactionStatus.IDLE

        def execute(self, *_args):
            assert self.info.transaction_status == TransactionStatus.INTRANS
            return SimpleNamespace(fetchone=lambda: (AT,))

    conn = StrictConnection()

    def get(_key):
        # On a real non-autocommit connection this read would implicitly open a
        # transaction unless seal has already entered its owned transaction.
        assert conn.info.transaction_status == TransactionStatus.INTRANS
        return SimpleNamespace(definition=DEFINITIONS["etf"])

    ledger = SimpleNamespace(connection=conn, schema=SCHEMA, get=get)
    publication = SimpleNamespace(
        request=SimpleNamespace(version="v", identity="original-occurrence")
    )
    DailyPublicationTracker().seal(ledger, publication)
    assert conn.info.transaction_status == TransactionStatus.IDLE
