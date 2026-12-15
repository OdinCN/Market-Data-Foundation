"""Share only the selected membership projection, not a week or cache verdict."""

from collections import OrderedDict
from datetime import timedelta
from unittest.mock import MagicMock

from market_data_foundation.storage import (
    tdx_stock_weekly_derived as derived,
)
from market_data_foundation.storage import (
    tdx_stock_weekly_halts as halts,
)
from market_data_foundation.storage import (
    tdx_stock_weekly_proof as proof,
)
from market_data_foundation.storage import (
    tdx_stock_weekly_refresh as refresh,
)
from tests.test_mdf_dot_weekly_halts import (
    CUTOFF,
    DAYS,
    KEY,
    LISTED,
    RECEIVED,
    RELEASED,
    halt,
    roster,
)
from tests.test_tdx_stock_weekly_r3_proof import AT, member, scope, snapshot


def test_projection_reuses_one_directory_not_its_week_or_corrected_members(monkeypatch):
    header = snapshot()
    current = header.pop("members")
    cur = MagicMock()
    environment = ["cluster", "header", "member-v1"]
    monkeypatch.setattr(proof, "proof_namespace", lambda *_: environment[0])
    monkeypatch.setattr(proof, "proof_rosters", lambda *_: environment[1])
    monkeypatch.setattr(proof, "_members", lambda *_: environment[2])
    monkeypatch.setattr(proof, "_ROSTERS", OrderedDict())
    monkeypatch.setattr(proof, "_FACTS", OrderedDict())
    cur.execute.return_value.fetchall.side_effect = lambda: list(current)

    def read(week):
        days = tuple(d + timedelta(weeks=week) for d in DAYS)
        selected = dict(scope(header), sessions=[str(d) for d in days])
        return proof._selected_facts(cur, header, selected, None, days, AT, {})

    current[:] = [member(through="2025-12-31", listing="2025-03-04")]
    first, second = read(0), read(1)
    assert first and second and first != second
    assert cur.execute.call_count == 1
    # A same-ID correction affects only the new read, not the prior projection.
    current[0] = member(through="2025-12-31", listing="2025-03-05")
    environment[2] = "member-v2"
    assert read(0) not in (first, second)
    # Even a later fully active week is bound to the corrected listing episode.
    corrected = read(1)
    assert corrected and corrected != second and cur.execute.call_count == 2
    environment[1] = "updated-header"
    assert read(1) == corrected and cur.execute.call_count == 3
    environment[0] = "restored-cluster"
    assert read(1) == corrected and cur.execute.call_count == 4


def test_same_day_halt_visibility_does_not_leak_across_cutoffs(monkeypatch):
    cur = MagicMock()
    data = roster()
    members = data.pop("members")
    monkeypatch.setattr(proof, "proof_namespace", lambda *_: ("instance", True))
    monkeypatch.setattr(proof, "_members", lambda *_: "unchanged")
    monkeypatch.setattr(
        proof, "proof_rosters", lambda _, at, memo: ("header", at >= RELEASED)
    )
    monkeypatch.setattr(proof, "_ROSTERS", OrderedDict())
    monkeypatch.setattr(proof, "_FACTS", OrderedDict())
    cur.execute.return_value.fetchall.return_value = members
    cur.execute.return_value.__iter__.return_value = [halt()]

    def read(at):
        return proof._selected_facts(cur, data, scope(data), None, DAYS, at, {})

    before = read(RECEIVED)
    after = read(RELEASED)
    assert before and after and before != after
    assert read(RECEIVED) == before


def test_legacy_comparison_reads_only_visible_event_keys_in_its_own_memo():
    selected = roster()
    selected.pop("members")
    cur = MagicMock()
    cur.execute.return_value.__iter__.return_value = [halt()]
    cur.execute.return_value.fetchall.return_value = [
        dict(
            snapshot_id=selected["snapshot_id"],
            market=KEY[0],
            instrument=KEY[1],
            listed=LISTED,
        )
    ]
    memo = {"visible_directories": (selected["snapshot_id"], "other")}
    # An event released after publication invalidates that read.
    assert not derived._same_halts(cur, selected, DAYS, RECEIVED, CUTOFF, memo)
    assert cur.execute.call_count == 2
    sql, params = cur.execute.call_args.args
    assert "weekly_halt_members" in sql and params[:2] == ([KEY[0]], [KEY[1]])
    assert memo["members"] == {}
    assert (
        halts.halt_listings(cur, {"snapshot_id": "other"}, memo["history"], memo) == {}
    )
    assert cur.execute.call_count == 2
    # A new inspection must not keep the old episode list.
    cur.execute.return_value.fetchall.return_value = []
    assert derived._same_halts(cur, selected, DAYS, RECEIVED, CUTOFF, {})
    assert cur.execute.call_count == 4


def test_warm_notifier_cannot_mask_withdrawal_in_another_mvcc_snapshot(monkeypatch):
    cur = MagicMock()
    monkeypatch.setattr(proof, "proof_namespace", lambda *_: ("cluster", True))
    monkeypatch.setattr(proof, "proof_rosters", lambda *_: "unchanged")
    monkeypatch.setattr(proof, "proof_exchange", lambda *_: None)
    row = cur.execute.return_value.fetchone
    row.return_value = dict(visibility="10:12:10")
    expected = refresh._proof_scope(cur, AT, {})
    assert expected and refresh._proof_scope(cur, AT, {}) == expected
    row.return_value = dict(visibility="12:12:")
    assert refresh._proof_scope(cur, AT, {}) != expected
    row.return_value = None
    assert refresh._proof_scope(cur, AT, {}) is None


def test_pinned_generation_ignores_only_new_halts_from_later_directories(monkeypatch):
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_FILE", raising=False)
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_SHA256", raising=False)
    selected = roster()
    prior = dict(version="published", source_cutoff=RECEIVED)
    projector = derived.StockWeeklyProjector(None)
    monkeypatch.setattr(projector, "_generation", lambda *a, **kw: prior)

    def read(*observations, pinned=True):
        cur = MagicMock()
        cur.execute.return_value.__iter__.return_value = observations
        return projector._selected_generation(
            cur.connection,
            cur,
            DAYS[0],
            CUTOFF,
            (scope(selected), selected, DAYS, set()),
            allow_roster_reuse=not pinned,
        )

    assert read(halt()) is prior
    assert read(halt(), pinned=False) is None
    # A delayed event from the original roster is not a new directory.
    assert read(dict(halt(), snapshot_id=selected["snapshot_id"])) is None
    # A later directory shortening the original halt is a withdrawal.
    before = halt(released=RECEIVED)
    revision = halt(end=DAYS[1], received=RELEASED, released=RELEASED)
    assert read(before, revision) is None
