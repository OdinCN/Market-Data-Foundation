"""Compare native stock day bars and simulate additions without a writer."""

import math
import struct
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction

from market_data_foundation.historical.tdx_stock_history_archive import UINT32, RawDay
from market_data_foundation.historical.tdx_weekly_aggregate import (
    PRICE_FIELDS,
    QUANTITY_FIELDS,
)

FIELDS = (*PRICE_FIELDS, *QUANTITY_FIELDS)
Values = tuple[int, int, int, int, int, int]
_FLOAT32 = struct.Struct("<f")
_MAX_NATIVE = 2**63 - 1


def normalize_stock_day(prices_fen, volume_shares, amount_yuan):
    """Convert one day's native archive units, returning unrepresentable fields."""
    # A binary32 significand times 1000 fits exactly in a binary64 significand.
    amount = None
    if math.isfinite(amount_yuan) and math.copysign(1, amount_yuan) > 0:
        scaled = int(amount_yuan * 1000)
        if scaled <= _MAX_NATIVE:
            amount = scaled
    return (*(price * 10 for price in prices_fen), volume_shares // 100, amount)


def replay_values(row: RawDay) -> Values | None:
    """Only admit a parsed, in-window trade. Preserve the raw row separately."""
    if not row.eligible or row.volume_shares <= 0 or not row.amount_yuan > 0:
        return None
    prices = row.open_cents, row.high_cents, row.low_cents, row.close_cents
    if (
        not 0
        < prices[2]
        <= min(prices[0], prices[3])
        <= max(prices[0], prices[3])
        <= prices[1]
    ):
        return None
    values = normalize_stock_day(prices, row.volume_shares, row.amount_yuan)
    return values if values[-1] is not None and values[-1] > 0 else None


@dataclass(frozen=True, slots=True)
class StockDayUnitAudit:
    """Native turnover, its replay units, and a diagnostic volume model."""

    volume_shares: int
    amount_bits: int
    amount_yuan: Fraction
    volume_hands: int
    amount_milliyuan: int
    remaining_shares: int
    amount_truncated_yuan: Fraction
    float32_volume_hands: int

    @property
    def amount_was_truncated(self) -> bool:
        return bool(self.amount_truncated_yuan)

    @property
    def float32_volume_delta_hands(self) -> int:
        """Signed difference, diagnostic model minus native replay."""
        return self.float32_volume_hands - self.volume_hands


def audit_stock_day_units(row: RawDay) -> StockDayUnitAudit | None:
    """Audit turnover for a replayable archive row with ordinary encoding.

    Ineligible rows stay available as RawDay evidence. The float32 model has
    no effect on the replay values. The amount and its remainder are exact.
    """
    # Check the marker even when callers construct RawDay without the parser.
    if row.reserved_bits >> 16 == 0xC364 or not (
        0 < row.volume_shares < 2**32 and 0 <= row.amount_bits < 2**32
    ):
        return None
    amount = _FLOAT32.unpack(UINT32.pack(row.amount_bits))[0]
    if amount != row.amount_yuan:
        return None
    values = replay_values(row)
    if values is None:
        return None

    volume_hands, amount_milliyuan = values[-2:]
    exact_yuan = Fraction.from_float(amount)
    float32_shares = _FLOAT32.unpack(_FLOAT32.pack(row.volume_shares))[0]
    float32_hands = _FLOAT32.unpack(_FLOAT32.pack(float32_shares / 100))[0]
    return StockDayUnitAudit(
        volume_shares=row.volume_shares,
        amount_bits=row.amount_bits,
        amount_yuan=exact_yuan,
        volume_hands=volume_hands,
        amount_milliyuan=amount_milliyuan,
        remaining_shares=row.volume_shares % 100,
        amount_truncated_yuan=exact_yuan - Fraction(amount_milliyuan, 1000),
        float32_volume_hands=int(float32_hands),
    )


def amount_difference(mdf_milliyuan, archive_yuan):
    """Classify a strict mismatch by the binary32 rounding of MDF's value."""
    if archive_yuan is None:
        return "unrepresentable"
    rounded = _FLOAT32.unpack(_FLOAT32.pack(mdf_milliyuan / 1000))[0]
    return "rounds_to_archive_f32" if rounded == archive_yuan else "different_f32"


def differing_fields(mdf, archive):
    """Compare every value at a common key, retaining duplicate ambiguity."""
    if len(mdf) == len(archive) == 1:
        if mdf[0] == archive[0]:
            return ()
        return tuple(
            field
            for field, left, right in zip(FIELDS, mdf[0], archive[0], strict=True)
            if left != right
        )
    return tuple(
        field
        for field, left, right in zip(FIELDS, zip(*mdf), zip(*archive), strict=True)
        if set(left) != set(right)
    )


def day_scope(day, in_mdf, in_archive, mdf_start, mdf_end):
    if in_mdf:
        return "common" if in_archive else "mdf_only"
    if mdf_start is None:
        return "archive_stock_without_mdf"
    if day < mdf_start:
        return "archive_before_mdf"
    return "archive_after_mdf" if day > mdf_end else "archive_within_mdf"


def preview_decision(
    mdf_count, archive_count, *, valid, positive, suspension, delisting
):
    if mdf_count > 1 or archive_count > 1:
        return "duplicate_evidence"
    if mdf_count:
        return "already_visible"
    if not archive_count:
        return "archive_day_missing"
    if not valid:
        return "invalid_archive_values"
    if delisting != "before_delisting":
        return delisting
    if suspension:
        return "suspension_evidence"
    return "candidate" if positive else "activity_unconfirmed"


@dataclass
class Preview:
    """An append-only overlay; timestamps describe preview visibility only."""

    _mdf_keys: frozenset
    _new: dict[tuple[str, str], tuple[Values, datetime]] = field(
        default_factory=dict, init=False
    )

    def add(self, key, values, *, available_at):
        if available_at.utcoffset() is None:
            raise ValueError("preview requires a timezone-aware availability time")
        if key in self._mdf_keys or key in self._new:
            return False
        self._new[key] = (values, available_at)
        return True

    def additions_at(self, cutoff):
        return {
            key: values
            for key, (values, available_at) in self._new.items()
            if available_at <= cutoff
        }
