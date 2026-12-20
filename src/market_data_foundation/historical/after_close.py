"""One local MDF read for after-close A-share research; see docs/after-close.md."""

from datetime import date, datetime, time, timedelta

from market_data_foundation.canonical.model import require
from market_data_foundation.historical import after_close_delivery as delivery
from market_data_foundation.historical.after_close_pg import ZONE, Reader, snapshot

apply = delivery.apply
verify = delivery.verify
FIRST = date(1990, 1, 1)
LAST = date(2100, 12, 31)
DAY = timedelta(days=1)


def _anchors(reader, day):
    # Look only at the retained schedule. In particular, skip a full closed
    # holiday week, but NEVER leap over a missing day to an older observed bar.
    start = max(FIRST, day - timedelta(days=35))
    marks = reader.calendar(start, day)
    monday = day - timedelta(days=day.weekday())

    def last_open(end):
        path = []
        while end >= start:
            path.append(end)
            opened = marks.get(end)
            if opened is True:
                return end.isoformat(), None, path
            if opened is not False:
                return None, "CALENDAR_UNKNOWN:" + end.isoformat(), path
            end -= DAY
        return None, "NO_CONFIRMED_SESSION_IN_LOOKBACK", path

    previous, previous_reason, previous_path = last_open(day - DAY)
    prior_week, week_reason, week_path = last_open(monday - DAY)
    checked = set(previous_path + week_path + [day])
    venues = reader.venue_days(checked)

    def confirm(market, link, reason, path):
        for d in [day, *path]:
            opened = venues[d][0].get(market)
            if opened is None:
                return None, "VENUE_CALENDAR_UNKNOWN:" + d.isoformat()
            if opened != marks.get(d):
                return None, "VENUE_CALENDAR_DISAGREES:" + d.isoformat()
        return link, reason

    markets = {}
    for market in (0, 1, 2):
        prev, why = confirm(market, previous, previous_reason, previous_path)
        week, why_week = confirm(market, prior_week, week_reason, week_path)
        markets[str(market)] = dict(
            is_open=venues[day][0].get(market),
            previous=prev,
            previous_reason=why,
            previous_week=week,
            previous_week_reason=why_week,
            calendar_evidence={
                d.isoformat(): venues[d][1].get(market) for d in sorted(checked)
            },
        )
    return dict(
        current=day.isoformat(),
        is_open=marks.get(day),
        previous=previous,
        previous_reason=previous_reason,
        previous_week=prior_week,
        previous_week_reason=week_reason,
        calendar_source="PgStore.trading_calendar",
        markets=markets,
        # This pin qualifies the actual schedule used to select both endpoints.
        calendar_selection=delivery.digest(
            [[d.isoformat(), marks.get(d)] for d in sorted(checked)]
        ),
    )


def _request(days, as_of):
    require(
        isinstance(as_of, datetime) and as_of.utcoffset() is not None,
        "after_close_cutoff",
    )
    require(
        isinstance(days, (list, tuple))
        and 1 <= len(days) <= 366
        and all(type(d) is date and FIRST <= d <= LAST for d in days)
        and len(set(days)) == len(days),
        "after_close_days",
    )
    require(
        all(datetime.combine(d, time(15), ZONE) <= as_of for d in days),
        "after_close_not_after_session",
    )
    return sorted(days)


def _build(reader, days, as_of, index_schema, parent=None):
    stamp = reader.source_snapshot
    same = (
        parent is not None
        and stamp is not None
        and parent["receipt"]["source_snapshot"] == stamp
        and parent["meta"]["as_of"] == delivery.serial(as_of)
        and parent["meta"]["status_binding"] == reader.status_binding
    )
    anchors = {}
    for day in days:
        k = day.isoformat()
        anchors[k] = (
            parent["meta"]["anchors"][k]
            if same and k in parent["meta"]["anchors"]
            else _anchors(reader, day)
        )
    needed = set(anchors)
    for links in anchors.values():
        needed.update(links[k] for k in ("previous", "previous_week") if links[k])
    existing = set(parent["segments"]) if parent else set()
    reused = needed & existing if same else set()
    rechecked = (needed & existing) - reused
    segments = {
        key: (
            parent["segments"][key]
            if key in reused
            else reader.segment(date.fromisoformat(key))
        )
        for key in sorted(needed)
    }
    reader.check_binding()
    meta = dict(
        days=sorted(anchors),
        market_data_through=days[-1].isoformat(),
        as_of=delivery.serial(as_of),
        index_schema=index_schema,
        status_binding=reader.status_binding,
        basis="unadjusted_stock_daily_close",
        stock_unit="0.001 CNY",
        benchmark_unit="index point",
        anchors=anchors,
        week_basis="daily_close_at_previous_trading_week_end_not_published_week",
        provider_requests=0,
    )
    return delivery.package(meta, segments, stamp), reused, rechecked


def full(conn, *, days, as_of, index_schema=None):
    """Read these dates and their dependencies at one cutoff in one snapshot.

    An idle psycopg connection or an existing read-only repeatable-read
    transaction is required. There is no connection/credential or data-source
    default; index_schema defaults to the local MDF public index binding.
    """
    days = _request(days, as_of)
    with snapshot(conn):
        reader = Reader(conn, as_of, index_schema)
        value, _, _ = _build(reader, days, as_of, index_schema)
    return value


def increment(conn, parent, *, day, as_of, index_schema=None):
    """Append the next verified trading day, or refresh the last day in place."""
    delivery.verify(parent)
    prior = parent["meta"]
    if index_schema is None:
        index_schema = prior["index_schema"]
    require(index_schema == prior["index_schema"], "after_close_changed_scope")
    _request([day], as_of)
    require(as_of >= datetime.fromisoformat(prior["as_of"]), "after_close_older_cutoff")
    last = date.fromisoformat(prior["market_data_through"])
    require(day >= last, "after_close_older_day")
    days = [date.fromisoformat(d) for d in prior["days"]]
    if day != last:
        days.append(day)
    _request(days, as_of)
    with snapshot(conn):
        reader = Reader(conn, as_of, index_schema)
        if day != last:
            link = _anchors(reader, day)
            require(
                link["is_open"] is True and link["previous"] == last.isoformat(),
                "after_close_increment_gap_or_calendar_unknown",
            )
        target, reused, rechecked = _build(reader, days, as_of, index_schema, parent)
    return delivery.difference(parent, target, reused=reused, rechecked=rechecked)
