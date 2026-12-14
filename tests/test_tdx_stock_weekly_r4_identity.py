"""Restart, restore and permission boundaries of weekly proof identities."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from psycopg import Connection

from market_data_foundation.storage import tdx_stock_weekly_proof as proof

BOOT = datetime(2026, 8, 10, tzinfo=UTC)
NEXT = BOOT + timedelta(minutes=3)


def _cursor(*, system_id=991, timeline="00000001", xid="42", replica=False, **kw):
    cur = MagicMock()
    cur.connection = MagicMock(spec=Connection)
    cur.connection.info = SimpleNamespace(host="isolated", port=5432, dbname="proof")
    catalog = dict(
        boot=BOOT,
        login="owner",
        reader="owner",
        owner=81,
        db=200,
        generation=201,
        generation_file=204,
        proof=803,
        proof_file=804,
        sources=proof._SOURCES,
        writable=True,
        observable=True,
    )
    catalog.update(kw)
    epoch = None if replica else dict(system_id=system_id, timeline=timeline)
    cur.execute.return_value.fetchone.side_effect = [
        catalog,
        epoch,
        dict(xid=xid, tid="(0,2)"),
    ]
    return cur


def _keys(**changes):
    cur = _cursor(**changes)
    memo = {("members-seal", "1"): "seal"}
    process = proof.proof_namespace(cur, memo)
    issuer = proof.persistent_namespace(cur, memo)
    assert issuer is not None
    scope = {"snapshot_id": "1"}
    token = proof._token(
        cur, "week", BOOT, scope, "daily", "exchange", scope, "inputs", memo
    )
    assert token
    return process, token, proof._cache_key(process, token)


def test_restart_invalidates_only_process_keys():
    before = _keys()
    after = _keys(boot=NEXT)
    assert before[0] != after[0]
    assert before[1:] == after[1:]


def test_cache_truncation_cannot_remove_original_publication_identity():
    before = _keys()
    after = _keys(proof_file=905)
    assert before[0] != after[0]
    assert before[1] == after[1]
    assert before[2] != after[2]


@pytest.mark.parametrize(
    "change",
    [
        {"system_id": 992},
        {"timeline": "00000002"},
        {"db": 300},
        {"reader": "other"},
        {"login": "another"},
        {"generation_file": 901},
        {"xid": "49"},
        {"sources": (*proof._SOURCES[:-1], "replaced")},
    ],
)
def test_authority_changes_expire_the_original_and_cache_keys(change):
    before = _keys()
    after = _keys(**change)
    assert before[1] != after[1]
    assert before[2] != after[2]


@pytest.mark.parametrize("change", [{"observable": False}, {"sources": ()}])
def test_unavailable_authority_does_not_prepare_restricted_query(change):
    cur = _cursor(**change)
    memo = {}
    assert proof.proof_namespace(cur, memo)
    assert not proof.persistent_namespace(cur, memo)
    assert cur.execute.call_count == 1


def test_no_durable_token_from_a_standby():
    assert proof.persistent_namespace(_cursor(replica=True), {}) is None
