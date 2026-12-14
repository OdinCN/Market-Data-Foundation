import struct
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction

import pytest

from market_data_foundation.historical.tdx_stock_daily_reconcile import (
    FIELDS,
    Preview,
    amount_difference,
    audit_stock_day_units,
    day_scope,
    differing_fields,
    normalize_stock_day,
    preview_decision,
    replay_values,
)
from market_data_foundation.historical.tdx_stock_history_archive import RawDay

PRICES = (100, 101, 98, 99)
NATIVE = (1000, 1010, 980, 990, 0, 0)


def test_stock_units_truncate_each_day_and_keep_odd_lots():
    first = normalize_stock_day(PRICES, 99, 0.0)
    second = normalize_stock_day(PRICES, 199, 1.125)
    assert first == NATIVE
    assert second == (1000, 1010, 980, 990, 1, 1125)
    assert first[4] + second[4] == 1


def test_float32_round_trip_does_not_suppress_amount_difference():
    f32 = struct.unpack("<f", struct.pack("<f", 1.002))[0]
    assert f32 < 1.002
    assert normalize_stock_day(PRICES, 0, f32)[5] == 1001
    assert amount_difference(1002, f32) == "rounds_to_archive_f32"
    assert amount_difference(1003, f32) == "different_f32"
    assert amount_difference(1002, None) == "unrepresentable"


@pytest.mark.parametrize("amount", [float("inf"), float("nan"), -0.0, -1.0, 1e30])
def test_invalid_archive_amount_remains_distinguishable_from_zero(amount):
    assert normalize_stock_day(PRICES, 0, amount)[5] is None


def test_common_fields_include_zero_and_preserve_duplicate_value_sets():
    changed = (1001, 1020, 981, 993, 1, 9)
    assert differing_fields((NATIVE,), (changed,)) == FIELDS
    assert differing_fields((NATIVE, changed), (NATIVE,)) == FIELDS
    assert differing_fields((NATIVE, NATIVE), (NATIVE,)) == ()
    assert differing_fields((NATIVE,), ((*NATIVE[:5], None),)) == ("amount",)


@pytest.mark.parametrize(
    ("day", "mdf", "arc", "start", "end", "expected"),
    [
        ("07", True, True, "04", "10", "common"),
        ("10", True, False, "04", "10", "mdf_only"),
        ("03", False, True, "04", "10", "archive_before_mdf"),
        ("07", False, True, "04", "10", "archive_within_mdf"),
        ("11", False, True, "04", "10", "archive_after_mdf"),
        ("07", False, True, None, None, "archive_stock_without_mdf"),
    ],
)
def test_coverage_classification(day, mdf, arc, start, end, expected):
    assert day_scope(day, mdf, arc, start, end) == expected


@pytest.mark.parametrize(
    ("mdf", "arc", "overrides", "expected"),
    [
        (0, 1, {}, "candidate"),
        (1, 1, {}, "already_visible"),
        (2, 1, {}, "duplicate_evidence"),
        (0, 2, {}, "duplicate_evidence"),
        (0, 0, {}, "archive_day_missing"),
        (0, 1, {"valid": False}, "invalid_archive_values"),
        (0, 1, {"positive": False}, "activity_unconfirmed"),
        (0, 1, {"suspension": True}, "suspension_evidence"),
        (0, 1, {"delisting": "delisted"}, "delisted"),
        (0, 1, {"delisting": "unknown"}, "unknown"),
    ],
)
def test_preview_candidate_reasons(mdf, arc, overrides, expected):
    status = dict(
        valid=True, positive=True, suspension=False, delisting="before_delisting"
    )
    assert preview_decision(mdf, arc, **(status | overrides)) == expected


def test_preview_is_idempotent_and_preserves_older_visibility():
    old = ("000099.SZ", "2000-05-01")
    absent = ("000099.SZ", "2000-05-02")
    clock = datetime(2000, 5, 3, tzinfo=UTC)
    preview = Preview(frozenset({old}))
    with pytest.raises(ValueError, match="timezone-aware"):
        preview.add(absent, NATIVE, available_at=clock.replace(tzinfo=None))
    assert preview.add(absent, NATIVE, available_at=clock)
    assert not preview.add(absent, (1, 1, 1, 1, 1, 1), available_at=clock)
    assert not preview.add(old, NATIVE, available_at=clock)
    assert preview.additions_at(clock - timedelta(microseconds=1)) == {}
    assert preview.additions_at(clock) == {absent: NATIVE}


@pytest.fixture
def archive_day():
    return RawDay(
        0,
        "001987",
        "sz/lday/sz001987.day",
        0,
        20240304,
        datetime(2024, 3, 4).date(),
        *PRICES,
        1.0,
        0x3F800000,
        199,
        0,
        True,
        (),
    )


def test_replay_requires_positive_activity_and_intact_archive_evidence(archive_day):
    assert replay_values(archive_day) == (*NATIVE[:4], 1, 1000)
    for change in (
        dict(volume_shares=0),
        dict(amount_yuan=0.0),
        dict(low_cents=0),
        dict(issues=("unsupported_volume_encoding",)),
        dict(in_scope=False),
    ):
        assert replay_values(replace(archive_day, **change)) is None


@pytest.mark.parametrize(
    ("shares", "hands", "remaining", "diagnostic_hands"),
    [
        (99, 0, 99, 0),
        (100_000_100, 1_000_001, 0, 1_000_000),
        # The first rounding leaves 199_990_096 shares. The second rounds up.
        (199_990_099, 1_999_900, 99, 1_999_901),
        (2**32 - 1, 42_949_672, 95, 42_949_672),
    ],
)
def test_unit_audit_preserves_exact_turnover_and_reports_float32_delta(
    archive_day, shares, hands, remaining, diagnostic_hands
):
    row = replace(
        archive_day, volume_shares=shares, amount_yuan=1.1875, amount_bits=0x3F980000
    )
    audit = audit_stock_day_units(row)
    assert audit is not None
    assert audit.volume_shares == shares
    assert (audit.volume_hands, audit.remaining_shares) == (hands, remaining)
    assert audit.volume_hands * 100 + audit.remaining_shares == shares
    assert audit.float32_volume_hands == diagnostic_hands
    assert audit.float32_volume_delta_hands == diagnostic_hands - hands
    assert audit.amount_bits == 0x3F980000
    assert audit.amount_yuan == Fraction(19, 16)
    assert audit.amount_milliyuan == 1187
    assert audit.amount_was_truncated
    assert audit.amount_truncated_yuan == Fraction(1, 2000)
    assert Fraction(audit.amount_milliyuan, 1000) + audit.amount_truncated_yuan == (
        audit.amount_yuan
    )
    assert replay_values(row) == (*NATIVE[:4], hands, 1187)


def test_unit_audit_reports_no_submilliyuan_loss_for_exact_amount(archive_day):
    audit = audit_stock_day_units(archive_day)
    assert audit is not None
    assert not audit.amount_was_truncated
    assert audit.amount_truncated_yuan == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"issues": ("unsupported_volume_encoding",)},
        {"reserved_bits": 0xC3641234},
        {"amount_bits": 0x3F800001},
        {"amount_bits": -1},
        {"amount_bits": 0x7F800000, "amount_yuan": float("inf")},
        {"amount_bits": 0x7FC12345, "amount_yuan": float("nan")},
        {"amount_bits": 0x80000000, "amount_yuan": -0.0},
        {"volume_shares": 2**32},
        {"in_scope": False},
    ],
)
def test_unit_audit_declines_unreliable_turnover(archive_day, changes):
    assert audit_stock_day_units(replace(archive_day, **changes)) is None
