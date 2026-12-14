"""Notification reuse is conditional on the dependencies actually selected."""

from unittest.mock import MagicMock

from market_data_foundation.storage import tdx_stock_weekly_refresh as refresh


def test_atomic_live_membership_frontier_and_per_week_withdrawal(monkeypatch):
    monkeypatch.setattr(refresh, "_VERIFIED", {})
    cur = MagicMock()
    meta = {("members-seal", sid): sid for sid in ("shared", "A", "B")}
    old = {
        name: refresh.confirmed_key(
            cur,
            (name, refresh._Hint(("proof", name), "10:14:10")),
            ({"snapshot_id": "shared"},),
            {"scope": {"snapshot_id": name}, "version": name},
            meta,
        )
        for name in ("A", "B")
    }
    refresh.remember_checked(old.values())
    assert not cur.execute.called

    def inspect(token, proof="proof"):
        keys = {"A": ("A", (proof, "A")), "B": ("B", ("proof", "B"))}
        current = refresh._scoped_keys(cur, {}, keys, token)
        return {w for w, key in current.items() if not refresh.already_checked(key)}

    assert inspect("10:14:10") == set()
    assert not cur.execute.called
    # An unrelated commit, while an earlier writer is still in progress.
    rows = [dict(snapshot_id=sid, seal=sid) for sid in ("A", "B", "shared")]
    cur.execute.return_value.fetchall.return_value = rows
    assert inspect("10:15:10") == set()
    assert cur.execute.call_count == 1
    assert cur.execute.call_args.args[1] == (["A", "B", "shared"],)
    assert inspect("10:15:10", proof="withdrawn") == {"A"}
    # The low-XID writer commits last, changing only A's original members.
    rows[0]["seal"] = "new-A"
    assert inspect("15:15:") == {"A"}
    # Removing the jointly selected directory invalidates both.
    rows.pop()
    assert inspect("16:16:") == {"A", "B"}


def test_dont_cache_an_uncommitted_replacement_or_an_empty_seal():
    key = ("A", refresh._Hint(("proof", "A"), "10:14:10"))
    context = ({"snapshot_id": "A"},)
    selected = {"scope": {"snapshot_id": "A"}, "version": "A"}
    memo = {("members-seal", "A"): "bound", "proof_updates": {"A": object()}}
    assert refresh.confirmed_key(None, key, context, selected, memo) is None
    memo = {("members-seal", "A"): None}
    assert refresh.confirmed_key(None, key, context, selected, memo) is None
