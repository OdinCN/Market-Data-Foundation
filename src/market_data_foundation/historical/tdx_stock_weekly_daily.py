"""Derive an unadjusted stock week from daily rows visible at the cutoff."""

import re
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.tdx_p0_roster import lifecycle
from market_data_foundation.historical.tdx_stock_exchange_status import (
    FORMAT as EXCHANGE_STATUS_FORMAT,
)
from market_data_foundation.historical.tdx_weekly_aggregate import (
    PRICE_FIELDS,
    aggregate_week,
    stock_no_trade_placeholder,
)

ZONE = ZoneInfo("Asia/Shanghai")
SESSION_END = time(15, 5)
DAY = timedelta(days=1)
WEEK = timedelta(days=7)
SOURCE = "derived_daily"
NATIVE_FALLBACK = "native_weekly_retained"
INVALID = "tdx_stock_weekly_parameters"
FIRST_DAY = date(1990, 1, 1)
LAST_DAY = date(2100, 12, 31)
EXCHANGES = ("SZ", "SH", "BJ")


def _stock_code(market, instrument):
    return EXCHANGES[market].lower() + instrument


def _scaled(value):
    return str(Decimal(value) / 1000) if value is not None else None


def _display_units(values):
    volume = values["volume"]
    return dict(
        native_price_unit="0.001 CNY",
        native_amount_unit="0.001 CNY",
        native_volume_unit="lot",
        price_unit="元",
        prices={field: _scaled(values[field]) for field in PRICE_FIELDS},
        amount_yuan=_scaled(values["amount"]),
        volume_lots=volume,
        volume_shares=volume * 100 if volume is not None else None,
    )


def _stamp(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    instant(stamp)
    return stamp


def _check_page(period, market, offset, limit, maximum):
    require(
        period in ("1w", "week")
        and (market is None or type(market) is int and 0 <= market <= 2)
        and type(offset) is int
        and 0 <= offset <= 2147483647
        and type(limit) is int
        and 1 <= limit <= maximum,
        INVALID,
    )


def _week_range(start, end, day):
    if day is not None:
        require(all(value in (None, day) for value in (start, end)), INVALID)
        start = end = day
    require(
        all(
            value is None or type(value) is date and FIRST_DAY <= value <= LAST_DAY
            for value in (start, end)
        )
        and (start is None or end is None or start <= end),
        INVALID,
    )
    return start, end


def _day(value):
    return value if type(value) is date else date.fromisoformat(value)


def _monday(day):
    return day - timedelta(days=day.weekday())


def stock_session_lifecycle(day, evidence):
    """Only affirm the retained interval, including its known endpoints."""
    if not evidence:
        return "UNKNOWN"
    listed = evidence.get("listing_date")
    if listed and not (evidence.get("valid_through") or evidence.get("delist_date")):
        return "NOT_YET_LISTED" if day.isoformat() < listed else "UNKNOWN"
    return lifecycle({"evidence": evidence}, day)


def stock_expected_sessions(days, evidence):
    """Leave uncertain membership in scope; trim only confirmed endpoints."""
    return tuple(
        day
        for day in days
        if stock_session_lifecycle(day, evidence)
        not in {"NOT_YET_LISTED", "DELISTED_OR_TERMINATED"}
    )


def confirmed_no_trade(days, rows, suspensions, *, cutoff):
    """Recognize dated suspension evidence or a retained no-trade stock row."""
    observed = {_day(row["trading_day"]): row for row in rows}
    retained = [
        (_day(event["start"]), _day(event["end"]))
        for event in suspensions
        if event.get("available_at") is not None
        and _stamp(event["available_at"]) <= cutoff
    ]
    result = set()
    for day in days:
        row = observed.get(day, {})
        if any((row.get(field) or 0) > 0 for field in ("volume", "amount")):
            continue
        if stock_no_trade_placeholder(row) or any(
            start <= day <= end for start, end in retained
        ):
            result.add(day)
    return result


def _session_dates(week, calendar, daily):
    dates = [week + DAY * index for index in range(7)]
    observed = {_day(row["trading_day"]) for row in daily}
    expected = [day for day in dates if calendar.get(day) is True or day in observed]
    unknown = [day for day in dates if day.weekday() < 5 and day not in calendar]
    return expected, unknown


def _derive_week(week, daily, calendar, suspensions, cutoff, lifecycle_evidence):
    sessions, unknown = _session_dates(week, calendar, daily)
    expected = stock_expected_sessions(sessions, lifecycle_evidence)
    market_pending = {
        day for day in sessions if cutoff < datetime.combine(day, SESSION_END, ZONE)
    }
    no_trade = confirmed_no_trade(expected, daily, suspensions, cutoff=cutoff)
    details = aggregate_week(
        daily,
        expected,
        no_trade_sessions=no_trade,
        pending_sessions=market_pending.intersection(expected).difference(no_trade),
    )
    if market_pending and details["is_complete"]:
        details.update(state="WEEK_NOT_CLOSED", is_complete=False)
    details["excluded_lifecycle_sessions"] = [
        day.isoformat() for day in sessions if day not in expected
    ]
    details["membership_verified"] = bool(expected) and all(
        stock_session_lifecycle(day, lifecycle_evidence) == "ACTIVE" for day in expected
    )
    details["unknown_calendar_sessions"] = [day.isoformat() for day in unknown]
    if unknown:
        details["is_complete"] = False
    return expected, sessions[-1] if sessions else None, details


def _present_week(details, market, instrument, week_start, week_end, expected, data):
    values = details["aggregate"] or {
        field: None for field in (*PRICE_FIELDS, "volume", "amount")
    }
    priced = details["priced_sessions"]
    verified_calendar = not details["unknown_calendar_sessions"]
    complete = details["is_complete"]
    code = _stock_code(market, instrument)
    available = [row["available_at"] for row in data if row.get("available_at")]
    return dict(
        values,
        market=market,
        instrument=instrument,
        code=code,
        security_id="stock:" + code,
        exchange=EXCHANGES[market],
        security_type="stock",
        period="1w",
        price_basis="native",
        source=SOURCE,
        storage="derived",
        week_start=week_start,
        week_end=week_end if verified_calendar else None,
        trading_day=week_end
        if verified_calendar
        else priced[-1]
        if priced
        else week_end,
        source_trading_day=priced[-1] if priced else None,
        bar_state=(
            "no_trades"
            if details["state"] == "NO_TRADES"
            else "closed"
            if complete
            else "partial"
        ),
        is_complete=complete,
        is_final=complete,
        coverage_state=details["state"],
        daily_reconciliation=details,
        expected_sessions=expected,
        received_at=None,
        available_at=None,
        first_available_at=None,
        snapshot_available_at=None,
        input_available_through=max(map(_stamp, available)) if available else None,
        version=None,
        **_display_units(values),
    )


class DailyStockWeekly:
    """Local single-stock reader. The retained native reader only fills gaps."""

    def __init__(self, store, clock=lambda: datetime.now(UTC), *, native_session=None):
        self.store = store
        self.clock = clock
        self.native_session = native_session

    def instruments(
        self, *, period="1w", market=None, search="", as_of=None, offset=0, limit=100
    ):
        require(isinstance(search, str), INVALID)
        search = search.strip().lower()
        require(re.fullmatch(r"(?:(?:sz|sh|bj)?[0-9]{0,6})", search), INVALID)
        _check_page(period, market, offset, limit, 100)
        cutoff = _stamp(as_of or self.clock())
        data = self.store.weekly_daily_instruments(
            market=market, search=search, as_of=cutoff, offset=offset, limit=limit
        )

        for row in data["rows"]:
            row["code"] = _stock_code(row["market"], row["instrument"])
            row["identity_evidence"] = "published_stock_directory"
        return dict(
            data,
            period="1w",
            as_of=cutoff,
            version=None,
            source="daily",
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < data["total"] else None,
            local_only=True,
            provider_requests=0,
        )

    def _native_rows(self, weeks, market, instrument, cutoff):
        if not weeks or self.native_session is None:
            return {}
        start, end = min(weeks), min(max(weeks) + 6 * DAY, LAST_DAY)
        offset = 0
        by_week = {}
        with self.native_session() as reader:
            while offset is not None:
                result = reader.query(
                    market=market,
                    instrument=instrument,
                    start=start,
                    end=end,
                    as_of=cutoff,
                    local_only="true",
                    order="asc",
                    offset=offset,
                    limit=1000,
                )
                for row in result["rows"]:
                    week = _day(row.get("week_start") or row["trading_day"])
                    if week in weeks:
                        by_week[week] = dict(row, source=NATIVE_FALLBACK)
                following = result["next_offset"]
                require(following is None or following > offset, INVALID)
                offset = following
        return by_week

    def _latest_native(self, market, instrument, cutoff):
        if self.native_session is None:
            return {}, {}, {}, "not_configured"
        try:
            with self.native_session() as reader:
                result = reader.query(
                    market=market,
                    instrument=instrument,
                    as_of=cutoff,
                    local_only="true",
                    order="desc",
                    limit=1,
                )
            native = {
                _monday(_day(row.get("week_start") or row["trading_day"])): dict(
                    row, source=NATIVE_FALLBACK, fallback_reason="daily_inputs_missing"
                )
                for row in result["rows"]
            }
        except Exception:
            return {}, {}, {}, "unavailable"
        return native, {}, native, "available"

    def _week_rows(self, market, instrument, start, end, cutoff, *, latest):
        window_start = _monday(start or FIRST_DAY)
        query_end = min(end or cutoff.astimezone(ZONE).date(), LAST_DAY)
        if window_start > query_end:
            return {}, {}, {}, "not_needed"
        latest_week = _monday(query_end)
        window_end = min(latest_week + 6 * DAY, LAST_DAY)
        data = self.store.weekly_daily_inputs(
            market=market,
            instrument=instrument,
            start=window_start,
            end=window_end,
            as_of=cutoff,
        )
        latest_without_bars = latest and not data["rows"]
        if latest_without_bars:
            starts = [
                _day(event["start"])
                for event in data["suspensions"]
                if event.get("format") == EXCHANGE_STATUS_FORMAT
            ]
            if not starts:
                return self._latest_native(market, instrument, cutoff)
            window_start = max(window_start, _monday(min(starts)))
        daily = defaultdict(list)
        for row in data["rows"]:
            daily[_monday(_day(row["trading_day"]))].append(row)

        rows, missing, fallbacks = {}, {}, set()
        week = min(daily, default=window_start) if start is None else window_start
        while week <= latest_week:
            # Match the projection: a later listing's bars must not alter
            # an earlier week's lifecycle when the query range is extended.
            evidence = data.get("lifecycle")
            if (exchange := data.get("exchange")) is not None:
                evidence = exchange.lifecycle(
                    (market, instrument), evidence, daily[week]
                )
            expected, week_end, details = _derive_week(
                week,
                daily[week],
                data["calendar"],
                data["suspensions"],
                cutoff,
                evidence,
            )
            unresolved = (
                details["missing_sessions"] or details["unknown_calendar_sessions"]
            )
            if details["aggregate"] is not None or details["state"] == "NO_TRADES":
                rows[week] = _present_week(
                    details, market, instrument, week, week_end, expected, daily[week]
                )
            if unresolved:
                fallbacks.add(week)
                # Keep old uncovered history out of an unbounded missing list.
                if start is not None or daily[week]:
                    missing[week] = dict(
                        details,
                        market=market,
                        instrument=instrument,
                        code=_stock_code(market, instrument),
                        week_start=week,
                        week_end=week_end
                        if not details["unknown_calendar_sessions"]
                        else None,
                        classification="calendar_unverified"
                        if details["unknown_calendar_sessions"]
                        else "daily_inputs_incomplete",
                    )
            week += WEEK
        if latest_without_bars:
            native, _, _, status = self._latest_native(market, instrument, cutoff)
            used = {week: row for week, row in native.items() if week not in rows}
            return rows | used, missing, used, status
        if fallbacks and self.native_session is not None:
            try:
                native = self._native_rows(fallbacks, market, instrument, cutoff)
            except Exception:
                return rows, missing, {}, "unavailable"
            used = {
                week: dict(row, fallback_reason="daily_inputs_incomplete")
                for week, row in native.items()
                if week not in rows or row.get("is_final") is True
            }
            rows.update(used)
            return rows, missing, used, "available"
        return rows, missing, {}, "not_configured" if fallbacks else "not_needed"

    def query(
        self,
        *,
        period="1w",
        market=None,
        instrument=None,
        start=None,
        end=None,
        day=None,
        latest="false",
        as_of=None,
        order="desc",
        offset=0,
        limit=100,
        local_only="true",
        security_type="stock",
        basis="native",
        missing_offset=0,
        missing_limit=100,
    ):
        _check_page(period, market, offset, limit, 1000)
        _check_page(period, market, missing_offset, missing_limit, 1000)
        start, end = _week_range(start, end, day)
        require(
            market is not None
            and isinstance(instrument, str)
            and re.fullmatch(r"[0-9]{6}", instrument)
            and order in ("asc", "desc")
            and latest in ("true", "false")
            and (latest == "false" or start is None and end is None)
            and local_only in ("true", "false", "0", "1")
            and security_type == "stock"
            and basis == "native",
            INVALID,
        )
        cutoff = _stamp(as_of or self.clock())
        by_week, missing, raw, fallback = self._week_rows(
            market,
            instrument,
            start,
            end,
            cutoff,
            latest=latest == "true",
        )
        ordered = sorted(by_week, reverse=latest == "true" or order == "desc")
        if latest == "true":
            ordered = ordered[:1]
        size = len(ordered)
        raw_count = sum(week in raw for week in ordered)
        unresolved = [missing[week] for week in sorted(missing) if week not in raw]
        if latest == "true":
            unresolved = [row for row in unresolved if row["week_start"] in ordered]
        return dict(
            source=SOURCE,
            read_mode="derived_daily_with_native_fallback" if raw_count else SOURCE,
            rows=[by_week[week] for week in ordered[offset : offset + limit]],
            total=size,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < size else None,
            as_of=cutoff,
            period="1w",
            version=None,
            local_only=True,
            provider_requests=0,
            coverage=dict(
                state="PARTIAL" if unresolved else "LOCAL_OBSERVATIONS_ONLY",
                historical_membership="UNKNOWN",
                native_fallback=fallback,
                native_fallback_rows=raw_count,
            ),
            missing=dict(
                assessed=start is not None,
                rows=unresolved[missing_offset : missing_offset + missing_limit],
                total=len(unresolved),
                offset=missing_offset,
                limit=missing_limit,
                next_offset=missing_offset + missing_limit
                if missing_offset + missing_limit < len(unresolved)
                else None,
            ),
        )


def stock_weekly_projection(read, values, now):
    """Use the prepared full-market week for the normal cross-section form."""
    start, end = _week_range(values.get("start"), values.get("end"), values.get("day"))
    if start is None or end is None or _monday(start) != _monday(end):
        return None
    require(
        values.get("security_type", "stock") == "stock"
        and values.get("basis", "native") == "native"
        and values.get("local_only", "true") in ("true", "false", "0", "1")
        and values.get("latest", "false") == "false"
        and values.get("order", "desc") in ("asc", "desc"),
        INVALID,
    )
    cutoff = _stamp(values.get("as_of") or now)
    market = values.get("market")
    offset, limit = values.get("offset", 0), values.get("limit", 100)
    projection = read(_monday(start), cutoff, market=market, offset=offset, limit=limit)
    common = dict(
        period="1w",
        as_of=cutoff,
        version=None,
        local_only=True,
        provider_requests=0,
        offset=offset,
        limit=limit,
        source="derived_weekly_projection",
        read_mode="derived_weekly_projection",
        missing=dict(
            assessed=False,
            rows=[],
            total=0,
            next_offset=None,
            offset=values.get("missing_offset", 0),
            limit=values.get("missing_limit", 100),
        ),
    )
    if projection is None:
        return dict(
            common,
            rows=[],
            total=0,
            next_offset=None,
            coverage={"state": "PROJECTION_UNAVAILABLE"},
        )
    published_at = projection["published_at"]
    version = projection["version"]
    rows = []
    for row in projection["rows"]:
        exchange, instrument = row["market"], row["instrument"]
        code = _stock_code(exchange, instrument)
        rows.append(
            dict(
                row,
                code=code,
                security_id="stock:" + code,
                exchange=EXCHANGES[exchange],
                security_type="stock",
                period="1w",
                price_basis="native",
                trading_day=row["week_end"],
                storage="derived_projection",
                version=None,
                projection_version=version,
                source="derived_weekly_projection",
                coverage_state=row["state"],
                bar_state="no_trades"
                if row["state"] == "NO_TRADES"
                else "closed"
                if row["is_complete"]
                else "partial",
                is_final=row["is_complete"],
                received_at=None,
                available_at=published_at,
                snapshot_available_at=published_at,
                **_display_units(row),
            )
        )
    return dict(
        common,
        rows=rows,
        total=projection["total"],
        next_offset=projection["next_offset"],
        projection_version=version,
        projection_source_cutoff=projection["source_cutoff"],
        coverage=dict(projection["scope"], state="PROJECTED"),
    )
