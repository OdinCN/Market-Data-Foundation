"""An attestation covers the transaction that published a genuine partial week."""

from unittest.mock import MagicMock

import pytest
import test_tdx_stock_weekly_r3_partial as rollover

from market_data_foundation.storage import tdx_stock_weekly_basis as basis
from market_data_foundation.storage import tdx_stock_weekly_proof as proof

inspection = rollover.inspection
monday = rollover.monday


def _certificate(version="original", key="inputs"):
    return (100, ("session", True), version, "checked", key)


def _receipt():
    return (1, 2), "original", basis._key((1, 2), "original", "inputs")


def test_missing_session_binds_only_at_original_publication(monkeypatch):
    cur = MagicMock()
    monkeypatch.setattr(proof, "proof_namespace", lambda *_: ("session", True))
    monkeypatch.setattr(
        proof, "persistent_namespace", lambda *_: ("durable",), raising=False
    )
    monkeypatch.setattr(proof, "_week_facts", lambda *_: "facts")
    monkeypatch.setattr(proof, "_token", lambda *_: "inputs")
    monkeypatch.setattr(basis, "relation", lambda *_: (1, 2))
    cur.execute.return_value.fetchone.return_value = {"daily_key": "daily"}
    proof.publication_status(
        cur,
        "original",
        None,
        rollover.DAYS,
        snapshot={"snapshot_id": "id"},
        cutoff=rollover.SOURCE,
        scope={"snapshot_id": "id"},
        calendar="trade",
        bind_default=True,
        has_missing=True,
    )
    statement, cache = cur.execute.call_args_list[-2:]
    assert "INSERT INTO mdf_tdx_daily.stock_derived_weekly_basis" in statement.args[0]
    assert statement.args[1] == ("original", _receipt()[-1])
    assert "INSERT INTO mdf_tdx_daily.stock_derived_weekly_proof" in cache.args[0]
    assert cache.args[1][2:] == (None, None)


@pytest.mark.parametrize(
    "original,stable", [(True, True), (True, False), (False, True)]
)
def test_basis_requires_the_same_transaction_and_persistent_issuer(
    original, stable, monkeypatch
):
    cur = MagicMock()
    monkeypatch.setattr(basis, "relation", lambda *_: (1, 2))
    monkeypatch.setattr(
        proof,
        "persistent_namespace",
        lambda *_: ("durable",) if stable else None,
        raising=False,
    )
    cur.execute.return_value.fetchone.return_value = {
        "publication_key": _receipt()[-1],
        "original": original,
    }
    issued = basis.receipt(cur, "original", {})
    assert "b.xmin=g.xmin" in cur.execute.call_args.args[0]
    assert basis.matches(issued, _certificate()) is (original and stable)
    assert not basis.matches(issued, _certificate("replacement"))
    assert not basis.matches(issued, _certificate(key="amended-inputs"))
    monkeypatch.setattr(basis, "relation", lambda *_: (1, 3))
    assert not basis.matches(basis.receipt(cur, "original", {}), _certificate())
    assert not basis.matches(None, _certificate())
    assert not basis.matches(issued, None)


def test_cross_roster_gap_survives_cache_loss_but_not_basis_loss(monday, monkeypatch):
    projector, old, new, daily, retained, generation = monday
    daily.clear()
    retained[:] = rollover._rows(old, daily)
    assert retained[0]["missing_sessions"] == [rollover.MON.isoformat()]
    # No 015 proof. The committed publisher token is the only authority.
    monkeypatch.setattr(basis, "receipt", lambda *_: _receipt())
    monkeypatch.setattr(proof, "certificate", lambda *_, **kw: _certificate())
    monkeypatch.setattr(proof, "proven", lambda *_, **kw: False)
    monkeypatch.setattr(
        rollover.derived.tdx_kline_visibility, "seal", lambda *_: (rollover.PUBLISHED,)
    )
    publish = MagicMock(return_value="updated")
    monkeypatch.setattr(projector, "_publish", publish)

    def read():
        return projector.read(rollover.MON, rollover.CHANGED)

    assert read()["rows"] == retained
    assert projector.refresh(rollover.MON) == generation
    assert projector.drain() == []
    # An invalidated issuer or changed effective source must not satisfy a
    # live lookup. Equal incomplete rows never restore the detached authority.
    monkeypatch.setattr(proof, "certificate", lambda *_, **kw: _certificate(key="new"))
    assert read() is None
    monkeypatch.setattr(proof, "certificate", lambda *_, **kw: _certificate())
    monkeypatch.setattr(basis, "receipt", lambda *_: None)
    assert read() is None
    assert (
        projector.read(rollover.MON, rollover.CHANGED, snapshot_id="initial")["rows"]
        == retained
    )
    assert projector.refresh(rollover.MON) is None
    assert projector.drain() == []
    publish.assert_not_called()
    # An actual membership change is not the same as cache loss.
    new["members"].append(rollover._member("000321", rollover.MON.isoformat()))
    assert projector.refresh(rollover.MON)["version"] == "updated"
    publish.assert_called_once()


def test_untrusted_basis_is_not_legacy_and_cannot_republish(monday, monkeypatch):
    projector, original, new, _, _, _ = monday
    new["snapshot_id"] = original["snapshot_id"]
    monkeypatch.setattr(basis, "receipt", lambda *_: False)
    publish = MagicMock()
    monkeypatch.setattr(projector, "_publish", publish)
    assert projector.read(rollover.MON, rollover.PUBLISHED) is None
    assert projector.refresh(rollover.MON) is None
    publish.assert_not_called()
