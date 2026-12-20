"""Small, offline stock research evidence vectors; no directory or DB connection."""

from copy import deepcopy
from datetime import date, datetime

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_p0_roster import bse_page, bse_pages
from market_data_foundation.historical.tdx_research_eligibility import research_day

DAY = date(2026, 12, 18)
CUTOFF = datetime.fromisoformat("2026-12-18T20:00:00+08:00")
SHA = "1" * 64
T = "2026-12-18T19:00:00+08:00"


def member(m, code, listed="2022-01-01", **evidence):
    return dict(
        market=m,
        instrument=code,
        name="stock",
        evidence={
            "listing_date": listed,
            "valid_through": DAY.isoformat(),
            "sha256": SHA,
            "received_at": T,
            **evidence,
        },
    )


def book(members, counts):
    return dict(
        available_at=T,
        snapshot_id="sealed-1",
        members=members,
        details=dict(
            roster_kind="exchange_lifecycle",
            valid_through=DAY.isoformat(),
            markets=[
                dict(
                    market=m,
                    state="COMPLETE",
                    enumeration="EXCHANGE_CURRENT_AND_TERMINATED",
                    enumeration_from=DAY.isoformat(),
                    enumeration_through=DAY.isoformat(),
                    current_count=n,
                )
                for m, n in enumerate(counts)
            ],
        ),
    )


def trade(m, code, d=DAY, **changes):
    return {
        "market": m,
        "instrument": code,
        "trading_day": d,
        "open": 99,
        "high": 110,
        "low": 98,
        "close": 100,
        "volume": 3,
        "amount": 234,
        "available_at": T,
        "received_at": T,
        **changes,
    }


def solve(snapshot, bars, day=DAY, calendar=None, **kw):
    return research_day(
        day,
        as_of=CUTOFF,
        snapshot=snapshot,
        bars=bars,
        calendar={0: True, 1: True, 2: True} if calendar is None else calendar,
        **kw,
    )


def by_id(out):
    return {(r["market"], r["instrument"]): r for r in out["rows"]}


def test_equal_counts_cannot_cancel_opposite_coverage_details():
    a = member(0, "002436")
    c = member(1, "689009", security_type="CDR", listing_board="STAR")
    b = member(2, "920001")
    result = solve(
        book([a, b, c], [1, 1, 1]),
        [trade(0, "002436"), trade(2, "920001"), trade(0, "301639")],
    )
    assert result["market_coverage_complete"] and [
        v["denominator"] for v in result["markets"]
    ] == [1, 1, 1]
    rows = by_id(result)
    assert len(rows) == 4
    assert [rows[1, "689009"][k] for k in ("expected", "close", "state", "reason")] == [
        True,
        None,
        "MISSING_PRICE",
        "expected_no_observation",
    ]
    assert [
        rows[0, "301639"][k] for k in ("expected", "raw_close", "close", "state")
    ] == [None, 100, None, "UNVERIFIED"]
    plus = result["markets"][1]["expected_minus_observed"]
    minus = result["markets"][0]["observed_minus_expected"]
    assert [(r["day"], r["instrument"], r["expected"]) for r in plus + minus] == [
        (DAY.isoformat(), "689009", True),
        (DAY.isoformat(), "301639", None),
    ]


def test_friday_does_not_enumerate_wednesday_or_thursday_but_listing_excludes():
    roster = book(
        [
            member(2, "920001", "2022-12-27", kind="bj_current_page_0"),
            member(2, "920097", DAY.isoformat(), kind="bj_current_page_3"),
        ],
        [0, 0, 2],
    )
    for d in (date(2026, 12, 16), date(2026, 12, 17)):
        out = solve(roster, [trade(2, "920001", d)], day=d, identities=[(2, "920097")])
        assert out["markets"][2]["denominator"] is None
        rows = by_id(out)
        assert (rows[2, "920001"]["eligible"], rows[2, "920001"]["raw_close"]) == (
            None,
            100,
        )
        assert (rows[2, "920097"]["eligible"], rows[2, "920097"]["reason"]) == (
            False,
            "before_listing",
        )
    out = solve(roster, [trade(2, "920097")])
    assert by_id(out)[2, "920097"]["priced"] and out["markets"][2]["denominator"] == 2


def test_halt_placeholder_normal_trade_and_conflict_are_different():
    roster = book([member(1, "605255")], [0, 1, 0])
    zero = trade(1, "605255", open=100, high=100, low=100, volume=0, amount=0)
    ev = dict(
        market=1,
        instrument="605255",
        start=DAY.isoformat(),
        end=DAY.isoformat(),
        available_at=T,
    )
    for price, events, state, priced, observed in [
        (zero, [], "SOURCE_PLACEHOLDER", False, True),
        (zero, [ev], "SUSPENDED", False, True),
        (None, [ev], "SUSPENDED", False, False),
        (None, [], "MISSING_PRICE", False, False),
        (trade(1, "605255"), [ev], "CONFLICT", False, True),
        (trade(1, "605255"), [], "TRADED", True, True),
        (
            trade(1, "605255", close_unverified_reason="intraday_observation"),
            [],
            "UNVERIFIED",
            False,
            True,
        ),
        (trade(1, "605255", close=0), [], "MISSING_PRICE", False, True),
        (
            None,
            [dict(ev, available_at="2026-12-19T10:00:00+08:00")],
            "MISSING_PRICE",
            False,
            False,
        ),
    ]:
        r = by_id(solve(roster, [] if price is None else [price], halts=events))[
            1, "605255"
        ]
        assert (r["eligible"], r["state"], r["priced"], r["observed"]) == (
            True,
            state,
            priced,
            observed,
        )
        assert r["close"] == (100 if priced else None)
    assert (
        by_id(solve(roster, [zero], calendar={1: False}))[1, "605255"]["state"]
        == "CLOSED"
    )


def test_no_observations_as_denominator_and_no_undated_padding():
    today = book([member(0, "000001")], [1, 0, 0])
    for other in (
        None,
        dict(today, details={"roster_kind": "provider", "markets": []}),
    ):
        result = solve(other, [trade(0, "000002")])
        assert [(r["instrument"], r["expected"]) for r in result["rows"]] == [
            ("000002", None)
        ]
        assert [m["denominator"] for m in result["markets"]] == [None] * 3
    result = solve(today, [trade(0, "000001")], calendar={1: False})
    assert [m["denominator"] for m in result["markets"]] == [None, 0, None]
    assert by_id(result)[0, "000001"]["state"] == "UNVERIFIED"
    today["details"]["markets"][0]["current_count"] = 2
    assert (
        solve(today, [trade(0, "000001")])["markets"][0]["limitation"]
        == "roster_count_mismatch"
    )


def test_reconstruction_requires_separate_dated_endpoints_not_stale_census():
    member_with_end = member(
        2,
        "920001",
        "2022-12-27",
        delist_date=DAY.isoformat(),
        listing_evidence={"sha256": "2" * 64, "received_at": T},
    )
    prev = date(2026, 12, 16)
    roster = book([member_with_end], [0, 0, 0])
    out = solve(roster, [trade(2, "920001", prev)], day=prev)
    r = by_id(out)[2, "920001"]
    assert (
        r["eligible"] is True
        and r["membership_basis"] == "reconstructed_listing_interval"
    )
    assert out["markets"][2]["denominator"] is None
    assert (
        by_id(solve(roster, [trade(2, "920001")]))[2, "920001"]["reason"] == "delisted"
    )
    del member_with_end["evidence"]["listing_evidence"]
    assert (
        by_id(solve(roster, [trade(2, "920001", prev)], day=prev))[2, "920001"][
            "expected"
        ]
        is None
    )


def test_missing_future_evidence_not_replaced_by_trade():
    snapshot = book([member(0, "002436")], [1, 0, 0])
    future = deepcopy(snapshot)
    future["members"][0]["evidence"]["received_at"] = "2026-12-18T19:30:00+08:00"
    out = solve(future, [trade(0, "002436")])
    assert (
        by_id(out)[0, "002436"]["eligible"] is None
        and out["markets"][0]["denominator"] is None
    )
    with pytest.raises(ContractError, match="roster_cutoff"):
        solve(dict(snapshot, available_at="2026-12-19T00:00:00+08:00"), [])
    for field in ("received_at", "available_at"):
        with pytest.raises(ContractError, match="observation_cutoff"):
            solve(
                snapshot, [trade(0, "002436", **{field: "2026-12-19T00:00:00+08:00"})]
            )
    with pytest.raises(ContractError, match="duplicate"):
        solve(snapshot, [trade(0, "002436"), trade(0, "002436")])
    with pytest.raises(ContractError, match="observation_day"):
        solve(snapshot, [trade(0, "002436", date(2026, 12, 17))])


def test_bse_legacy_and_bound_callback_are_not_interchangeable():
    import json

    cb = "jQuery12345678_12345"
    addr = f"https://www.bse.cn/nqxxController/nqxxCnzq.do?callback={cb}"
    page = dict(
        number=0,
        totalPages=1,
        totalElements=1,
        numberOfElements=1,
        content=[dict(xxzqdm="920097", xxjsrq="20261218", fxssrq="20261218")],
    )
    payload = "(" + json.dumps([page]) + ");"
    proof = {"url": addr, "method": "POST"}
    for raw, meta in [
        (("null" + payload).encode(), {}),
        ((cb + payload).encode(), proof),
    ]:
        assert (
            bse_pages({"bj_current_page_0": (raw, meta)}, DAY)[0][0]["xxzqdm"]
            == "920097"
        )
    for raw, meta in [
        (cb + payload, {}),
        ("null" + payload, proof),
        (cb + payload, dict(proof, method="GET")),
        (cb + payload, dict(proof, url=addr + "0")),
    ]:
        with pytest.raises(ContractError, match="callback"):
            bse_page(raw.encode(), meta)
    for raw in (
        (cb + "([1,2]);").encode(),
        (cb + "([]);").encode(),
        (cb + "(null);").encode(),
    ):
        with pytest.raises(ContractError, match="shape"):
            bse_page(raw, proof)


def test_intraday_and_unknown_receipt_never_become_after_close_research_prices():
    snapshot = book([member(0, "002436")], [1, 0, 0])
    for metadata in [
        {"received_at": "2026-12-18T14:59:59+08:00"},
        {"received_at": None},
        {"close_unverified_reason": "NO_AFTER_CLOSE_OBSERVATION"},
    ]:
        row = by_id(solve(snapshot, [trade(0, "002436", **metadata)]))[0, "002436"]
        assert row["expected"] is True and row["observed"] is True
        assert not row["priced"] and row["close"] is None and row["raw_close"] == 100
        assert (row["state"], row["reason"]) == (
            "UNVERIFIED",
            "NO_AFTER_CLOSE_OBSERVATION",
        )
    exact = trade(0, "002436", received_at="2026-12-18T15:00:00+08:00")
    assert by_id(solve(snapshot, [exact]))[0, "002436"]["close"] == 100


def test_venue_calendar_recovers_independent_revision_without_importing_its_members():
    from market_data_foundation.historical.tdx_research_eligibility import _day_calendar

    snapshot = book([], [0, 0, 0])

    def schedule(m, opened=True, clock=T):
        return dict(day=DAY.isoformat(), market=m, is_open=opened, available_at=clock)

    snapshot["details"]["calendar"] = [
        schedule(1),
        schedule(0, clock="2026-12-19T09:00:00+08:00"),
    ]

    class Cur:
        def execute(self, statement, params):
            assert "p0_members" not in statement and params == (
                CUTOFF,
                DAY.isoformat(),
                ["0", "2"],
            )
            return [dict(snapshot_id="other-sz", available_at=T, record=schedule(0))]

    values, proofs = _day_calendar(Cur(), snapshot, DAY, CUTOFF)
    assert values == {1: True, 0: True} and 2 not in proofs
    assert (
        proofs[1]["snapshot_id"] == "sealed-1"
        and proofs[0]["snapshot_id"] == "other-sz"
    )
    snapshot["details"]["calendar"].append(schedule(1, False))
    with pytest.raises(ContractError, match="calendar_conflict"):
        _day_calendar(Cur(), snapshot, DAY, CUTOFF)
