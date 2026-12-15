"""Default selection may cross a roster only for an equivalent trading week."""

from datetime import timedelta

import pytest
import test_tdx_stock_weekly_derived as baseline

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.storage import tdx_stock_weekly_halts as halts
from market_data_foundation.storage.tdx_stock_weekly_derived import _stock_rows

inspection = baseline.inspection
roster_rollover = baseline.roster_rollover


def _daily_reads(cursor):
    return sum(
        "FROM versions" in call.args[0] for call in cursor.execute.call_args_list
    )


@pytest.mark.parametrize("change", ["later_delisting", "later_listing", "past_exit"])
def test_week_outside_change_keeps_provenance_and_tracking(roster_rollover, change):
    projector, state, cursor = roster_rollover
    week, at = state["week"], state["changed"]
    prior = at - timedelta(microseconds=1)
    original = projector.read(week, prior)
    current = state["current"]["members"]
    if change == "later_delisting":
        current[0]["evidence"]["delist_date"] = "2021-03-15"
    else:
        evidence = (
            dict(listing_date="2021-03-10", valid_through="2021-03-16")
            if change == "later_listing"
            else dict(listing_date="2019-03-10", delist_date="2021-02-26")
        )
        current.append(dict(market=1, instrument="600903", evidence=evidence))
    assert projector.read(week, at) == original
    assert projector.read(week, at, snapshot_id="current-roster") is None
    later = at + timedelta(seconds=1)
    assert projector.read(week, later) == original
    assert _daily_reads(cursor) == 1
    state["correction"] = later + timedelta(microseconds=1)
    assert projector.read(week, state["correction"]) is None
    assert projector.read(week, prior) == original


@pytest.mark.parametrize(
    "change", ["exit", "unknown", "inverted", "removed", "calendar"]
)
def test_unchanged_bars_do_not_justify_a_different_week(roster_rollover, change):
    projector, state, cursor = roster_rollover
    week, at = state["week"], state["changed"]
    row = state["current"]["members"][0]["evidence"]
    if change == "exit":
        row["delist_date"] = "2021-03-05"
    elif change == "unknown":
        row["valid_through"] = "2021-03-04"
    elif change == "inverted":
        state["current"]["members"].append(
            dict(
                market=1,
                instrument="600903",
                evidence=dict(listing_date="2021-03-10", delist_date="2021-02-26"),
            )
        )
    elif change == "removed":
        state["current"]["members"].pop()
    else:
        state["calendar"][week] = False
    assert projector.read(week, at, market=0, limit=1) is None
    assert _daily_reads(cursor) == 0


def test_matching_missing_trade_is_not_proof(roster_rollover):
    projector, state, _ = roster_rollover
    week, at = state["week"], state["changed"]
    state["daily"].pop(0)
    result = next(
        _stock_rows(
            state["original"],
            state["daily"],
            week_start=week,
            sessions=state["sessions"],
            pending=set(),
            cutoff=state["generation"]["source_cutoff"],
        )
    )
    assert result["missing_sessions"] == [week.isoformat()]
    state["retained"][0]["result"] = result
    # The historical incomplete record still exists, but cannot certify a rollover.
    pinned = projector.read(week, at, snapshot_id="original-roster")
    assert pinned["rows"][0] == result
    assert projector.read(week, at) is None


def test_late_conflict_fails_closed_without_overwriting_prior(
    roster_rollover, monkeypatch
):
    projector, state, _ = roster_rollover
    week, at = state["week"], state["changed"]
    prior = projector.read(week, at)
    later = at + timedelta(microseconds=1)
    original = halts.with_retained_halts

    def revised(cur, snapshot, sessions, cutoff, **kwargs):
        if cutoff >= later:
            raise ContractError("tdx_stock_weekly_halt_conflict")
        return original(cur, snapshot, sessions, cutoff, **kwargs)

    monkeypatch.setattr(halts, "with_retained_halts", revised)
    assert projector.read(week, later) is None
    assert projector.read(week, at) == prior
    assert projector.read(week, later, snapshot_id="original-roster") == prior


def test_halt_cannot_be_masked_by_equal_prices_or_page(roster_rollover):
    projector, state, _ = roster_rollover
    week, at = state["week"], state["changed"]
    state["current"]["details"]["suspensions"] = [
        dict(
            market=1,
            instrument="600902",
            start=week.isoformat(),
            end=week.isoformat(),
            available_at=(at + timedelta(seconds=1)).isoformat(),
        )
    ]
    assert projector.read(week, at, limit=1)["total"] == 2
    assert projector.read(week, at + timedelta(seconds=1), limit=1) is None


def test_scan_memo_bounded_to_one_inspection_snapshot(roster_rollover, monkeypatch):
    projector, state, cur = roster_rollover
    week, at = state["week"], state["changed"]
    for snapshot in (state["original"], state["current"]):
        snapshot["details"]["roster_kind"] = "exchange_lifecycle"
    original = halts.visible_halt_history
    prefetched = []

    def capture(cursor, cutoff):
        prefetched.append(cutoff)
        return original(cursor, cutoff)

    monkeypatch.setattr(halts, "visible_halt_history", capture)
    memo = {}
    conn = projector.store.connector()
    for _ in range(2):
        # Request the same contextual proof independently in one read transaction.
        reader = type(projector)(projector.store)
        context = reader._context(week, at, None, with_members=False, connection=conn)
        choice = reader._selected_generation(
            conn, cur, week, at, context, allow_roster_reuse=True, memo=memo
        )
        assert choice == state["generation"]
    assert prefetched == [at]
    assert (
        sum(
            "FROM mdf_tdx_daily.p0_members" in call.args[0]
            and "FROM versions" not in call.args[0]
            for call in cur.execute.call_args_list
        )
        == 2
    )
    assert _daily_reads(cur) == 2
