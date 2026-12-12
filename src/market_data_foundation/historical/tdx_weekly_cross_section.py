"""Build a completed-week cross-section from pinned local daily publications."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.tdx_derived_weekly_query import (
    FIRST,
    LAST,
    SHANGHAI,
    UNIT_FIELDS,
    derived_weeks,
)

FAMILIES = ("sector", "etf", "index")


@dataclass(frozen=True)
class WeeklyInputs:
    family: str
    catalog_version: str | None
    coverage_version: str | None
    membership_scope: str
    members: list[dict]
    daily_rows: list[dict]


def week_range(week_start, cutoff):
    instant(cutoff)
    require(
        type(week_start) is date
        and FIRST <= week_start <= LAST
        and week_start.weekday() == 0
        and week_start + timedelta(days=6) <= LAST,
        "tdx_weekly_cross_week_start",
    )
    return week_start, week_start + timedelta(days=6)


def closed_sessions(week_start, cutoff, calendar):
    week_start, _ = week_range(week_start, cutoff)
    days = [week_start + timedelta(days=i) for i in range(7)]
    statuses = {day: calendar.get(day) for day in days}
    require(
        all(type(opened) is bool for opened in statuses.values()),
        "tdx_weekly_cross_calendar_unverified",
    )
    sessions = [day for day, opened in statuses.items() if opened]
    require(sessions, "tdx_weekly_cross_week_closed_all_days")
    require(
        cutoff >= datetime.combine(sessions[-1], time(15, 5), SHANGHAI),
        "tdx_weekly_cross_week_not_finished",
    )
    return statuses, sessions


def build_week(week_start, cutoff, calendar, inputs):
    statuses, sessions = closed_sessions(week_start, cutoff, calendar)
    require(
        inputs.family in FAMILIES
        and inputs.catalog_version
        and inputs.catalog_version != "none",
        "tdx_weekly_cross_catalog_unavailable",
    )
    members = {row["member_key"]: row for row in inputs.members}
    require(
        members
        and len(members) == len(inputs.members)
        and all(isinstance(key, str) and 0 < len(key) <= 200 for key in members),
        "tdx_weekly_cross_membership_unverified",
    )
    by_member = defaultdict(list)
    for row in inputs.daily_rows:
        by_member[row["member_key"]].append(row)

    rows = []
    for key, member in sorted(members.items()):
        sources = by_member[key]
        weeks = derived_weeks(sources, statuses, cutoff)
        selected = next((row for row in weeks if row["week_start"] == week_start), None)
        row = {
            **member,
            "source_mode": "derived_daily",
            "week_start": week_start,
            "week_end": sessions[-1],
            "is_complete": False,
            "coverage_state": "INPUTS_UNVERIFIED" if sources else "MISSING_DAILY_DATA",
        }
        if selected is not None:
            row.update(selected, coverage_state=selected["derived_coverage"]["state"])
            seed = next(
                item
                for item in sources
                if str(item["trading_day"]) == str(selected["source_trading_day"])
            )
            row.update(
                {
                    field: seed[field]
                    for field in (*UNIT_FIELDS, "units")
                    if field in seed
                }
            )
            if "security_id" in seed:
                row["security_id"] = seed["security_id"]
        rows.append(row)

    complete = sum(row["is_complete"] for row in rows)
    scope = dict(
        catalog_version=inputs.catalog_version,
        coverage_version=inputs.coverage_version,
        membership_scope=inputs.membership_scope,
        sessions=sessions,
        expected_members=len(rows),
        complete_members=complete,
        observed_members=sum("open" in row for row in rows),
        ignored_observed_members=len(by_member.keys() - members.keys()),
        state="VERIFIED_SCOPE"
        if complete == len(rows) and inputs.membership_scope == "dated_board_directory"
        else "LOCAL_OBSERVATIONS_ONLY"
        if complete == len(rows)
        else "PARTIAL",
    )
    return scope, rows


def board_inputs(store, start, end, cutoff, *, catalog_version=None):
    from market_data_foundation.historical.tdx_board_kline_postgres import (
        MEMBERS as BOARD_MEMBERS,
    )
    from market_data_foundation.historical.tdx_board_kline_postgres import (
        STATISTICS as BOARD_STATISTICS,
    )

    catalog = store.catalog(cutoff, end, catalog_version)
    require(catalog != "none", "tdx_weekly_cross_catalog_unavailable")
    params = dict(
        cutoff=cutoff,
        day=end,
        start=start,
        end=end,
        catalog=catalog,
        category=None,
        sector_id=None,
        version=None,
    )
    members = store.fetch(
        store.sql(
            "WITH ordinary AS ("
            + BOARD_MEMBERS
            + "), stats AS ("
            + BOARD_STATISTICS
            + ") SELECT sector_id AS member_key, sector_id,"
            "code, name, category FROM ordinary o"
            " WHERE NOT EXISTS(SELECT FROM stats s WHERE s.sector_id=o.sector_id)"
        ),
        params,
    )
    daily = store.fetch(
        store.common("1d")
        + store.sql(
            " SELECT n.payload || jsonb_build_object('member_key',n.sector_id)"
            " AS record FROM native n JOIN members m USING(sector_id)"
        ),
        params,
    )
    return WeeklyInputs(
        "sector",
        catalog,
        None,
        "dated_board_directory",
        members,
        [row["record"] for row in daily],
    )


def etf_inputs(store, start, end, cutoff, *, catalog_version=None):
    from market_data_foundation.historical.etf_kline_postgres import (
        MEMBERS as ETF_MEMBERS,
    )

    catalog = store.catalog(cutoff, catalog_version)
    require(catalog != "none", "tdx_weekly_cross_catalog_unavailable")
    params = dict(cutoff=cutoff, catalog=catalog, start=start, end=end)
    members = store.fetch(
        "SELECT market||':'||instrument AS member_key,name,market,instrument"
        " FROM (" + ETF_MEMBERS + ") m",
        params,
    )
    daily = store.fetch(
        "WITH members AS (" + ETF_MEMBERS + ")"
        " SELECT d.market||':'||d.instrument AS member_key,d.*"
        " FROM {s}.etf_daily_at(%(cutoff)s,%(start)s,%(end)s,NULL,NULL,NULL) d"
        " JOIN members m USING(market,instrument)",
        params,
    )
    return WeeklyInputs("etf", catalog, None, "as_of_etf_directory", members, daily)


def index_inputs(service, start, end, cutoff, *, catalog_version=None, coverage=None):
    state = service.selection("1d", None, cutoff, catalog_version, coverage)
    require(state.cutoff == cutoff, "tdx_weekly_cross_index_catalog_changed")
    options = defaultdict(set)
    for route in state.routes:
        options[route["official_id"]].add(route["security_id"])
    unique = sorted(
        (key, next(iter(sids))) for key, sids in options.items() if len(sids) == 1
    )
    members = [
        dict(member_key=key, official_id=key, quote_routes=sorted(sids))
        for key, sids in sorted(options.items())
    ]
    args = dict(
        state.read_filters(),
        period="1d",
        exact_sid=True,
        latest=False,
        start=start,
        end=end,
        offset=0,
        limit=max(1, len(unique) * 7),
    )
    args["official_ids"] = [key for key, _ in unique]
    args["security_ids"] = [sid for _, sid in unique]
    page = service.store.read(service.conn, args)
    require(page.total == len(page.rows), "tdx_weekly_cross_index_input_truncated")
    daily = [
        dict(row, member_key=row["official_id"], trading_day=row["slot"])
        for row in page.rows
    ]
    return WeeklyInputs(
        "index",
        state.snapshot,
        state.coverage,
        "admitted_official_index_routes",
        members,
        daily,
    )


def board_source(public_schema, *, catalog_version=None):
    from market_data_foundation.historical.tdx_board_kline_postgres import (
        PostgresBoardKlineStore,
    )

    def read(conn, start, end, cutoff):
        return board_inputs(
            PostgresBoardKlineStore(conn, public_schema),
            start,
            end,
            cutoff,
            catalog_version=catalog_version,
        )

    return read


def etf_source(public_schema, *, catalog_version=None):
    from market_data_foundation.historical.etf_kline_postgres import (
        PostgresEtfKlineStore,
    )

    def read(conn, start, end, cutoff):
        return etf_inputs(
            PostgresEtfKlineStore(conn, public_schema),
            start,
            end,
            cutoff,
            catalog_version=catalog_version,
        )

    return read


def index_source(schema, *, catalog_version=None, coverage=None):
    from market_data_foundation.historical.index_kline import IndexKline
    from market_data_foundation.historical.index_kline_store import Store

    def read(conn, start, end, cutoff):
        return index_inputs(
            IndexKline(conn, Store(schema), cutoff),
            start,
            end,
            cutoff,
            catalog_version=catalog_version,
            coverage=coverage,
        )

    return read
