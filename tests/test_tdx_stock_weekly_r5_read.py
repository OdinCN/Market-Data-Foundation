"""One projector, separate repeatable-read snapshots, live selection on every page."""

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
import test_tdx_stock_weekly_derived as base
import test_tdx_stock_weekly_r3_partial as partial
import test_tdx_stock_weekly_r4_identity as ids

from market_data_foundation.storage import tdx_stock_weekly_basis as basis
from market_data_foundation.storage import tdx_stock_weekly_derived as derived
from market_data_foundation.storage import tdx_stock_weekly_halts as halts
from market_data_foundation.storage import tdx_stock_weekly_proof as proof

inspection = base.inspection
roster_rollover = base.roster_rollover
monday = partial.monday
POINT = partial.CHANGED
SNAP = "41:47:41,42"
HEADER = ("rosters", POINT)
MEMBER = ("members-seal", "same-id")


def _seed(cache, cur):
    with cache.at(cur, POINT, None) as memo:
        memo[MEMBER] = "seal"
        memo[HEADER] = "visible"
        memo["history"] = halts._History(
            cur.connection, POINT, (dict(event={"end": "old"}),)
        )
        memo["members"] = {"same-id": [dict(instrument="000001")]}
        memo["basis_relation"] = ("oid", "filenode")
        memo["proof_updates"] = {"version": "do-not-share"}
        memo["unbound_gap"] = True
        return memo


def test_only_snapshot_inputs_cross_connections_and_events_are_private():
    cache = proof.ReadInputs()
    cur = ids._cursor(read_snapshot=SNAP)
    before = _seed(cache, cur)
    sql = cur.execute.call_args_list[0].args[0]
    assert "pg_current_snapshot()::text" in sql
    assert "transaction_read_only" in sql
    assert "repeatable read" in sql
    assert "pg_current_xact_id_if_assigned() IS NULL" in sql
    before["history"].rows[0]["event"]["end"] = "mutated"
    next_cur = ids._cursor(read_snapshot=SNAP)
    with cache.at(next_cur, POINT, None) as memo:
        assert memo[MEMBER] == "seal" and memo[HEADER] == "visible"
        assert memo["history"].connection is next_cur.connection
        assert memo["history"].rows[0]["event"]["end"] == "old"
        assert memo["history"].rows is not before["history"].rows
        assert (
            not {"members", "basis_relation", "proof_updates", "unbound_gap"}
            & memo.keys()
        )
        # A simultaneous read cannot see a transient edit in this scan.
        memo["history"].rows[0]["event"]["end"] = "mutated"
        with cache.at(ids._cursor(read_snapshot=SNAP), POINT, None) as other:
            assert other["history"].rows[0]["event"]["end"] == "old"


@pytest.mark.parametrize(
    "change",
    [
        {"read_snapshot": "41:47:41"},  # earlier delayed writer committed
        {"read_snapshot": "41:48:41,42"},
        {"read_snapshot": None},
        {"read_snapshot": "0" * 4097},
        {"reader": "other"},
        {"boot": ids.NEXT},
        {"system_id": 711},
        {"observable": False},
        {"generation_file": 355},
        {"replica": True},
    ],
)
def test_different_or_unproven_authority_rechecks_all_inputs(change):
    cache = proof.ReadInputs()
    _seed(cache, ids._cursor(read_snapshot=SNAP))
    with cache.at(
        ids._cursor(**({"read_snapshot": SNAP} | change)), POINT, None
    ) as memo:
        assert not {HEADER, MEMBER, "history"} & memo.keys()


def test_cutoff_changes_and_explicit_reads_do_not_inherit_a_view():
    cache = proof.ReadInputs()
    _seed(cache, ids._cursor(read_snapshot=SNAP))
    explicit = ids._cursor(read_snapshot=SNAP)
    with cache.at(explicit, POINT, "pinned") as memo:
        assert memo is None
    explicit.execute.assert_not_called()
    with cache.at(
        ids._cursor(read_snapshot=SNAP), POINT - timedelta(microseconds=1), None
    ) as memo:
        assert not {HEADER, MEMBER, "history"} & memo.keys()


def _stable(monkeypatch):
    def authority(cur, memo):
        memo.update(read_snapshot=SNAP, persistent_namespace=("issuer",))
        return ("issuer", "instance", True)

    monkeypatch.setattr(proof, "proof_namespace", authority)


def test_live_page_boundaries_and_status_gate_on_every_default_read(
    roster_rollover, monkeypatch
):
    pr, state, _ = roster_rollover
    _stable(monkeypatch)
    at = state["changed"]
    wk = state["week"]
    calls = MagicMock(return_value=None)
    monkeypatch.setattr(derived, "load_exchange_status", calls)
    monkeypatch.setattr(proof, "certificate", lambda *a, **kw: "current")
    monkeypatch.setattr(proof, "proven", lambda *a, **kw: True)
    a = pr.read(wk, at, market=1, limit=1)
    b = pr.read(wk, at, market=1, offset=1, limit=1)
    end = pr.read(wk, at, market=1, offset=2, limit=1)
    none = pr.read(wk, at, market=0)
    assert a["total"] == b["total"] == end["total"] == 2
    assert a["rows"] != b["rows"] and a["next_offset"] == 1
    assert b["next_offset"] is end["next_offset"] is None
    assert not end["rows"] and not none["rows"] and none["total"] == 0
    for key in (
        "scope",
        "source_cutoff",
        "published_at",
        "version",
        "provider_requests",
    ):
        assert a[key] == b[key] == end[key] == none[key]
    assert calls.call_count == 4
    calls.side_effect = derived.ContractError("tdx_stock_status_digest")
    assert pr.read(wk, at) is None
    assert calls.call_count == 5


def test_lost_basis_cannot_be_reused_even_under_a_constant_snapshot(
    monday, monkeypatch
):
    pr, old, _, daily, retained, generation = monday
    _stable(monkeypatch)
    daily.clear()
    retained[:] = partial._rows(old, daily)
    table = (42, 7)
    version = generation["version"]
    issued = (table, version, basis._key(table, version, "facts"))
    receipt = MagicMock(side_effect=[issued, None])
    monkeypatch.setattr(basis, "receipt", receipt)
    monkeypatch.setattr(
        proof, "certificate", lambda *a, **kw: (1, (), version, "checked", "facts")
    )
    monkeypatch.setattr(proof, "proven", lambda *a, **kw: False)
    assert pr.read(partial.MON, POINT)["rows"] == retained
    assert pr.read(partial.MON, POINT) is None
    assert receipt.call_count == 2
    assert (
        pr.read(partial.MON, POINT, snapshot_id=old["snapshot_id"])["rows"] == retained
    )
