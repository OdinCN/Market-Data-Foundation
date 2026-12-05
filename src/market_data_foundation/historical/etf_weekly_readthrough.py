"""Bounded temporary ETF weeks, kept separate from local publications."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from threading import BoundedSemaphore
from zoneinfo import ZoneInfo

from market_data_foundation.historical.etf_kline import public_bar

SHANGHAI = ZoneInfo("Asia/Shanghai")
MAX_WEEKS = 5
NATIVE_FIELDS = ("open", "high", "low", "close", "volume", "amount")
PINNED_FIELDS = frozenset({"as_of", "version", "catalog_version", "request_id"})


@dataclass(frozen=True)
class ReadthroughPlan:
    market: int
    instrument: str
    cutoff: datetime
    weeks: dict[date, tuple[date, ...]]
    order: str = "desc"


@dataclass(frozen=True)
class SourceResult:
    rows: tuple[dict, ...] = ()
    provider_requests: int = 0
    provider_requests_complete: bool = True
    failed: bool = False


def _monday(day):
    return day - timedelta(days=day.weekday())


def _date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _session_started(day, shanghai_cutoff):
    return datetime.combine(day, time(9, 30), SHANGHAI) <= shanghai_cutoff


def plan_etf_weekly_readthrough(reader, local, params):
    """Read only the identity and calendar evidence necessary for one full page."""
    market, instrument = params.get("market"), params.get("instrument")
    if (
        local["period"] != "1w"
        or params.get("local_only") not in ("false", "0")
        or PINNED_FIELDS.intersection(params)
        or type(market) is not int
        or market not in (0, 1)
        or not isinstance(instrument, str)
        or not re.fullmatch(r"[0-9]{6}", instrument)
        or params.get("search", "").strip()
        or params.get("offset", 0) != 0
        or local["next_offset"] is not None
        or local["catalog_version"] == "none"
    ):
        return None

    start = params.get("day") or params.get("start")
    end = params.get("day") or params.get("end")
    if start is None or end is None:
        return None
    cutoff = local["as_of"]
    now = cutoff.astimezone(SHANGHAI)
    first, last, current = _monday(start), _monday(end), _monday(now.date())
    length = (last - first).days // 7 + 1
    if (
        first < current - timedelta(weeks=MAX_WEEKS - 1)
        or end > now.date()
        or not 1 <= length <= params.get("limit", 100)
    ):
        return None

    held = {_date(row["week_start"]) for row in local["rows"]}
    missing = [
        week
        for step in range(length)
        if (week := first + timedelta(weeks=step)) not in held
    ]
    if not missing:
        return None

    days = reader.store.weekly_readthrough_context(
        cutoff,
        local["catalog_version"],
        market,
        instrument,
        first,
        last + timedelta(days=6),
    )
    if days is None:
        return None
    weeks = {}
    for week in missing:
        values = [week + timedelta(days=step) for step in range(7)]
        if any(days.get(day) is None for day in values):
            return None
        sessions = tuple(day for day in values if days[day])
        if any(_session_started(day, now) for day in sessions):
            weeks[week] = sessions
    return (
        ReadthroughPlan(market, instrument, cutoff, weeks, params.get("order", "desc"))
        if weeks
        else None
    )


def _temporary_rows(plan, source_rows):
    rows = {}
    for item in source_rows:
        if item["market"] != plan.market or item["instrument"] != plan.instrument:
            raise ValueError("unexpected ETF source identity")
        day = _date(item["source_native_day"])
        week = _monday(day)
        sessions = plan.weeks.get(week)
        if sessions is None or day not in sessions:
            continue
        received_raw = item["received_at_raw"]
        received = datetime.fromisoformat(received_raw)
        if (
            received.utcoffset() is None
            or received < plan.cutoff
            or not _session_started(day, plan.cutoff)
            or week in rows
        ):
            raise ValueError("unexpected ETF source observation")
        if any(
            type(item[field + "_native"]) is not int or item[field + "_native"] < 0
            for field in NATIVE_FIELDS
        ):
            raise ValueError("unverified ETF source numbers")
        if not re.fullmatch(r"[0-9a-f]{64}", item["raw_sha256"]):
            raise ValueError("unverified ETF source digest")
        ending = sessions[-1]
        final = day == ending and received >= datetime.combine(
            ending, time(15, 5), SHANGHAI
        )
        bar = public_bar(
            dict(
                {key + "_native": item[key + "_native"] for key in NATIVE_FIELDS},
                market=plan.market,
                instrument=plan.instrument,
                trading_day=ending,
                week_start=week,
                week_end=ending,
                source_native_day=day,
                received_at=received_raw,
                received_at_raw=received_raw,
                is_final=final,
                native_price_unit="0.001 CNY",
                native_volume_unit="lot",
                native_amount_unit="0.001 CNY",
                source="injoyai/tdx@v1.0.0",
                sdk="go-v1.0.0",
                version_identity=None,
                available_at=None,
                first_available_at=None,
            ),
            "1w",
        )
        rows[week] = dict(bar, storage="temporary", raw_sha256=item["raw_sha256"])
    return rows


class EtfWeeklyReadthrough:
    def __init__(self, provider):
        self.provider = provider
        self.capacity = BoundedSemaphore(1)

    def fill(self, local, plan):
        if plan is None:
            return local
        if not self.capacity.acquire(blocking=False):
            return dict(local, readthrough={"state": "CAPACITY", "attempted": False})
        try:
            try:
                source = self.provider.fetch(plan)
            except Exception:
                source = SourceResult(provider_requests_complete=False, failed=True)
        finally:
            self.capacity.release()

        failed = source.failed
        try:
            rows = {} if failed else _temporary_rows(plan, source.rows)
        except KeyError, TypeError, ValueError:
            failed, rows = True, {}

        original = {_date(row["week_start"]): row for row in local["rows"]}
        merged = rows | original
        remaining = plan.weeks.keys() - rows.keys()
        if rows:
            state = "PARTIAL" if remaining else "FILLED"
        else:
            state = "SOURCE_FAILED" if failed else "NO_QUOTE"
        summary = dict(
            state=state,
            attempted=True,
            requested_weeks=sorted(plan.weeks),
            filled_weeks=sorted(rows),
            remaining_weeks=sorted(remaining),
            local_total=local["total"],
        )
        return dict(
            local,
            rows=[
                merged[week] for week in sorted(merged, reverse=plan.order == "desc")
            ],
            total=len(merged),
            local_only=False,
            read_mode="temporary_readthrough",
            provider_requests=source.provider_requests,
            provider_requests_complete=source.provider_requests_complete,
            readthrough=summary,
        )
