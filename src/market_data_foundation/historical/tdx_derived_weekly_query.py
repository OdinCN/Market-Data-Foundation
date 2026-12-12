"""Build a local weekly read result from already visible daily publications."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from market_data_foundation.historical.tdx_weekly_aggregate import aggregate_week

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIRST = date(1990, 1, 1)
LAST = date(2100, 12, 31)
BAR_FIELDS = ("open", "high", "low", "close", "volume", "amount")
UNIT_FIELDS = ("native_price_unit", "native_volume_unit", "native_amount_unit")


def _day(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _instant(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def week_bounds(start, end):
    return (
        max(FIRST, start - timedelta(days=start.weekday())),
        min(LAST, end + timedelta(days=6 - end.weekday())),
    )


def cross_section_week(start, end):
    if start is None or end is None:
        return None
    first = start - timedelta(days=start.weekday())
    last = end - timedelta(days=end.weekday())
    return first if first == last and first + timedelta(days=6) <= LAST else None


def read_calendar(connection, start, end, cutoff):
    allowed = connection.execute(
        """SELECT has_schema_privilege(to_regnamespace('mdf_calendar'), 'USAGE')
            AND has_function_privilege(to_regprocedure(
                'mdf_calendar.days_at(date,date,timestamptz)'), 'EXECUTE')"""
    ).fetchone()
    if not allowed or not allowed[0]:
        return {}
    return dict(
        connection.execute(
            "SELECT day,is_open FROM mdf_calendar.days_at(%s,%s,%s)",
            (start, end, cutoff),
        ).fetchall()
    )


def read_input_calendar(connection, daily, cutoff):
    if not daily:
        return {}
    dates = [_day(item["trading_day"]) for item in daily]
    start, end = week_bounds(min(dates), max(dates))
    return read_calendar(connection, start, end, cutoff)


def _signature(row):
    return (
        row.get("security_id"),
        row.get("units"),
        *(row.get(key) for key in UNIT_FIELDS),
    )


def _economics(row):
    return tuple(row.get(key, row.get(key + "_native")) for key in BAR_FIELDS)


def _sessions(monday, calendar):
    days = [monday + timedelta(days=offset) for offset in range(7)]
    if any(type(calendar.get(day)) is not bool for day in days):
        return []
    return [day for day in days if calendar[day]]


def derived_weeks(daily, calendar, cutoff, *, date_key="trading_day"):
    """Compose only from visible daily rows sharing an identity and unit basis."""
    grouped = defaultdict(list)
    last_visible_day = cutoff.astimezone(SHANGHAI).date()
    for row in daily:
        day = _day(row[date_key])
        available_at = _instant(row.get("available_at"))
        if (
            available_at is not None
            and available_at <= cutoff
            and day <= last_visible_day
        ):
            grouped[day - timedelta(days=day.weekday())].append(
                {**row, "trading_day": day, "available_at": available_at}
            )

    result = []
    for monday, candidates in sorted(grouped.items()):
        sessions = _sessions(monday, calendar)
        if not sessions:
            continue
        by_day = {}
        conflict = False
        for row in sorted(candidates, key=lambda item: item["available_at"]):
            day = row["trading_day"]
            if day not in sessions:
                conflict = True
                break
            if day in by_day and (
                _signature(by_day[day]) != _signature(row)
                or _economics(by_day[day]) != _economics(row)
            ):
                conflict = True
                break
            by_day[day] = row
        rows = list(by_day.values())
        if conflict or any(_signature(row) != _signature(rows[0]) for row in rows):
            continue
        state = aggregate_week(
            rows,
            sessions,
            pending_sessions=(
                day
                for day in sessions
                if datetime.combine(day, time(15, 5), SHANGHAI) > cutoff
            ),
        )
        aggregate = state.get("aggregate")
        if aggregate is None or not state["priced_sessions"]:
            continue
        priced = [_day(day) for day in state["priced_sessions"]]
        versions = sorted(
            {
                value
                for row in rows
                if (
                    value := row.get("source_version")
                    or row.get("version_identity")
                    or row.get("version")
                    or row.get("snapshot_id")
                )
            }
        )
        result.append(
            {
                **aggregate,
                "source": "derived_daily",
                "source_mode": "derived_daily",
                "week_start": monday,
                "week_end": sessions[-1],
                "source_trading_day": max(priced),
                "available_at": max(row["available_at"] for row in rows),
                "is_complete": state["is_complete"],
                "derived_coverage": {
                    key: value for key, value in state.items() if key != "aggregate"
                },
                "input_versions": versions,
            }
        )
    return result


def combined_weeks(derived, retained, *, order, offset, limit):
    """Keep an already complete original when daily evidence has a gap."""
    rows = {
        _day(row["week_start"]): dict(
            row,
            source_mode="native_retained",
            source=row.get("source") or "native_weekly",
        )
        for row in retained
    }
    for row in derived:
        original = rows.get(_day(row["week_start"]))
        if original and original.get("is_complete") and not row["is_complete"]:
            continue
        rows[_day(row["week_start"])] = row
    selected = sorted(rows, reverse=order == "desc")
    sources = {row["source_mode"] for row in rows.values()}
    return dict(
        total=len(selected),
        rows=[rows[week] for week in selected[offset : offset + limit]],
        source_mode=next(iter(sources)) if len(sources) == 1 else "mixed",
    )
