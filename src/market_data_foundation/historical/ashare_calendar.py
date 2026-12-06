"""Unified A-share calendar reads over explicitly supplied local publications.

Read projection retained from the official calendar contract. No executor,
source client, journal writer or provider fallback belongs to this module.
"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_p0_contract import (
    BINDING as BASE_BINDING,
)
from market_data_foundation.historical.tdx_p0_contract import (
    DEFINITION as BASE_DEFINITION,
)
from market_data_foundation.historical.tdx_p0_contract import (
    SOURCE as BASE_SOURCE,
)
from market_data_foundation.historical.tdx_trading_calendar import (
    CALENDAR_AUTHORITIES,
    year_sessions,
)

PREFIX = "/api/r5/tdx/calendar"
ASSET = "mdf.market.ashare.trading-calendar"
STRATEGY = "ashare-calendar-official"
BINDING = "mdf.binding.ashare.official-calendar"
CAPABILITY_ID = "trading_calendar"
TITLE = "统一 A 股交易日历"
SOURCE_NAME = "A-share official calendar"
DEFINITION = replace(
    BASE_DEFINITION,
    identity=ASSET,
    domain_contract="One A-share cash-market calendar; official annual evidence",
    purpose="Dated open/closed scheduling with explicit annual and history gaps",
    key_semantics="local civil date; publication availability identifies revision",
    unit_semantics="boolean open/closed; unknown is never closed",
    temporal_semantics="Shanghai date; notice and MDF availability separate",
    completeness_semantics="Only published official years; no unknown-year inference",
)
SOURCE = replace(
    BASE_SOURCE,
    identity="mdf.source.ashare.official-calendar",
    product="国务院预排与上交所年度、追加休市公告",
    operation="official.calendar.refresh",
    variant="unified-ashare-cash-calendar",
    build_revision="official-notice-parser-r1",
    projection_revision="official-annual-supplements-r1",
    acquisition_mode="explicit_dev_official_notice_refresh",
    temporal_contract="Annual planned sessions; not observed executions",
    freshness_contract="Retain published evidence on source failure",
    completeness_contract=(
        "bounded to retained official years; history verified separately"
    ),
    pagination_contract="Exact official notices; archive discovery may be incomplete",
)
BINDING_CONTRACT = replace(
    BASE_BINDING,
    identity=BINDING,
    source=SOURCE.key,
    mappings=tuple(
        replace(m, identity=CAPABILITY_ID, definition=DEFINITION.key)
        for m in BASE_BINDING.mappings
    ),
    compatibility_policy="Existing official calendar prepare/publish chain",
    limitations=(
        "Government prearrangement is schedulable but awaits exchange confirmation",
        "Supplement discovery is bounded by retained official index",
        "No trades does not prove a closed market",
        "No provider fallback or unknown-year weekday projection",
    ),
)


def publication_fact(publication):
    if not publication:
        return None
    evidence = publication["evidence"]
    source = evidence.get("source")
    if source not in CALENDAR_AUTHORITIES:
        return None
    return dict(
        year=publication["year"],
        available_at=publication["available_at"].isoformat(),
        source=source,
        state="EXCHANGE_CONFIRMED" if source == "sse_annual_notice" else "PREARRANGED",
        schedulable=True,
        exchange_confirmed=source == "sse_annual_notice",
        evidence=evidence,
        trading_days=sum(
            year_sessions(publication["year"], set(publication["holidays"])).values()
        ),
        supplement_check="RETAINED_INDEX_ONLY",
        history_check="UNVERIFIED_UNLESS_POSITIVE_LOCAL_TRADES",
    )


def published_calendar_facts(store, *, as_of):
    return [
        fact
        for year in store.published_calendar_years(as_of=as_of)
        if (
            fact := publication_fact(
                store.trading_calendar_publication(year, as_of=as_of)
            )
        )
    ]


def validate_query(start, end, as_of, offset, limit):
    require(as_of.utcoffset() is not None, "calendar_as_of_zone")
    require(date(1990, 1, 1) <= start <= end <= date(2100, 12, 31), "calendar_range")
    require(offset >= 0 and 1 <= limit <= 1000, "calendar_pagination")


def calendar_query(
    store, start, end, *, as_of=None, offset=0, limit=100, history_store=None
):
    as_of = as_of or datetime.now(UTC)
    validate_query(start, end, as_of, offset, limit)
    publications = {
        year: store.trading_calendar_publication(year, as_of=as_of)
        for year in range(start.year, min(end.year + 1, 2100) + 1)
    }
    facts = {year: publication_fact(p) for year, p in publications.items()}
    days, owners = {}, {}
    for year, p in publications.items():
        if facts[year]:
            annual = year_sessions(year, set(p["holidays"]))
            days.update(annual)
            owners.update((day, year) for day in annual)
    # Same cross-year and retained amendment semantics as the published store.
    for year, p in publications.items():
        if not facts[year]:
            continue
        for value, opened in p["evidence"].get("supplement_days", {}).items():
            day = date.fromisoformat(value)
            days[day] = opened
            owners[day] = year
        for day in p["holidays"]:
            if day.year < year:
                days[day] = False
                owners[day] = year
    all_days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    page_days = all_days[offset : offset + limit]
    observed, history_error = {}, None
    if history_store is not None and page_days:
        try:
            observed = history_store.market_trade_counts(
                as_of=as_of, start=page_days[0], end=page_days[-1]
            )
        except Exception as error:
            history_error = type(error).__name__
    opened = [d for d in all_days if days.get(d) is True]
    unknown = [d for d in all_days if d not in days]
    rows = []
    for day in page_days:
        owner = owners.get(day, day.year)
        p = publications.get(owner)
        fact = facts.get(owner)
        state = days.get(day)
        proof = (p or {}).get("evidence", {})
        reasons = [
            name
            for name, window in proof.get("holiday_windows", {}).items()
            if window[0] <= day.isoformat() <= window[1]
        ]
        amended = day.isoformat() in proof.get("supplement_days", {})
        counts = observed.get(day, {})
        rows.append(
            dict(
                day=day.isoformat(),
                is_open=state,
                reason="UNPUBLISHED_YEAR"
                if state is None
                else "EXCHANGE_SUPPLEMENT"
                if amended
                else "OPEN_SESSION"
                if state
                else "、".join(reasons)
                if reasons
                else "WEEKEND_WITHIN_PUBLISHED_YEAR"
                if day.weekday() >= 5
                else "OFFICIAL_CLOSURE",
                evidence_state=fact["state"] if fact else "MISSING",
                available_at=fact["available_at"] if fact else None,
                history_state=(
                    "CONFIRMED_OPEN"
                    if state is True
                    else "PLANNED_CLOSED_WITH_TRADES"
                    if state is False
                    else "OBSERVED_OPEN_NO_PLAN"
                )
                if counts
                else "UNVERIFIED",
                markets_with_positive_volume=counts,
            )
        )
    return dict(
        asset=ASSET,
        revision="r1",
        start=start.isoformat(),
        end=end.isoformat(),
        as_of=as_of.isoformat(),
        provider_requests=0,
        rows=rows,
        total=len(all_days),
        offset=offset,
        limit=limit,
        next_offset=offset + limit if offset + limit < len(all_days) else None,
        summary=dict(
            open_days=len(opened),
            closed_days=len(all_days) - len(opened) - len(unknown),
            unknown_days=len(unknown),
            first_open=opened[0].isoformat() if opened else None,
            last_open=opened[-1].isoformat() if opened else None,
            missing_years=sorted({d.year for d in unknown}),
        ),
        years=[
            facts[y] or dict(year=y, state="MISSING", schedulable=False)
            for y in range(start.year, end.year + 1)
        ],
        history_error=history_error,
    )
