"""Retained TDX statistics values with their original qualified semantics."""

import re

from market_data_foundation.canonical.model import instant, require

PERIODS = ("1d", "1w")
PUBLIC_FIELDS = (
    "code",
    "name",
    "metric",
    "universe",
    "period",
    "source_day",
    "source_event_at",
    "week_start",
    "week_end",
    "metric_value",
    "metric_unit",
    "advancing_count",
    "declining_count",
    "unchanged_count",
    "stock_count",
    "upper_limit_display",
    "lower_limit_display",
    "upper_limit_count",
    "lower_limit_count",
    "native_open",
    "native_high",
    "native_low",
    "native_close",
    "native_volume",
    "native_amount",
    "native_previous",
    "native_up_count",
    "native_down_count",
    "received_at",
    "available_at",
    "release_id",
    "catalog_id",
    "line_number",
    "wire_sha256",
)


def public_statistic(row):
    """Return published fields without changing native or qualified values."""
    return {field: row[field] for field in PUBLIC_FIELDS if field in row}


class BoardStatistics:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def query(
        self,
        *,
        code=None,
        period="1d",
        start=None,
        end=None,
        as_of=None,
        offset=0,
        limit=100,
    ):
        require(
            period in PERIODS
            and (code is None or re.fullmatch(r"[0-9]{6}", code))
            and (start is None or end is None or start <= end)
            and 0 <= offset <= 2**63 - 1
            and 1 <= limit <= 100,
            "tdx_statistics_parameters",
        )
        cutoff = as_of or self.clock()
        instant(cutoff)
        rows, total = self.store.page(cutoff, code, period, start, end, offset, limit)
        return dict(
            rows=[public_statistic(row) for row in rows],
            total=total,
            period=period,
            as_of=cutoff,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < total else None,
            local_only=True,
            provider_requests=0,
        )
