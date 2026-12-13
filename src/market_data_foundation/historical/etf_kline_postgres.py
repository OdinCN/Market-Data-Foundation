"""Inspected public SQL functions only, bounded results in a read-only snapshot."""

from contextlib import contextmanager
from datetime import date, timedelta

import psycopg
from psycopg import sql

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.etf_kline import EtfKline
from market_data_foundation.historical.fund_roster_postgres import PostgresFundStore
from market_data_foundation.historical.tdx_derived_weekly_query import (
    read_input_calendar,
)
from market_data_foundation.historical.tdx_stock_weekly_postgres import (
    supplement_weekly_rows,
)

MEMBERS = """
    SELECT market,instrument,name FROM {s}.members_at(%(cutoff)s,%(catalog)s)
    WHERE category='ETF' AND fund_type='ETF'
"""
NO_MEMBERS = (
    "SELECT NULL::smallint market,NULL::text instrument,NULL::text name WHERE false"
)
NATIVE = """
    SELECT * FROM {s}.{function}(
        %(cutoff)s,%(start)s::date,%(end)s::date,%(market)s::integer,
        %(instrument)s::text,%(version)s::text)
"""


class PostgresEtfKlineStore(PostgresFundStore):
    def __init__(
        self,
        connection,
        public_schema,
        index_schema=None,
        *,
        weekly_projection=None,
        daily_derivation_enabled=False,
    ):
        super().__init__(connection, public_schema, index_schema)
        self.weekly_projection = weekly_projection
        self.daily_derivation_enabled = daily_derivation_enabled is True

    def projected_week(self, week, params):
        if self.weekly_projection is None:
            return None
        return self.weekly_projection.read_at(
            self.connection,
            "etf",
            week,
            params["cutoff"],
            catalog_version=params["catalog"],
            market=params["market"],
            offset=params["offset"],
            limit=params["limit"],
            require_tracking=True,
        )

    def projection_status(self):
        return (
            "missing_or_stale"
            if self.weekly_projection and self.weekly_projection.tracking_bound("etf")
            else "unbound"
        )

    def weekly_daily_inputs(self, params, start, end):
        daily = self.page(
            **(
                params
                | dict(
                    period="1d",
                    start=start,
                    end=end,
                    offset=0,
                    limit=(end - start).days + 1,
                )
            )
        )["rows"]
        return daily, read_input_calendar(self.connection, daily, params["cutoff"])

    def weekly_evidence(self, rows):
        try:
            with self.connection.transaction():
                bindings = self.fetch("SELECT canonical_schema FROM {s}.binding")
                require(len(bindings) == 1, "fund_lineage_binding_not_unique")
                schema = validate_schema(bindings[0]["canonical_schema"])
                return supplement_weekly_rows(
                    self.connection, sql.Identifier(schema), "etf", rows
                )
        except psycopg.Error, ContractError, KeyError, ValueError, TypeError:
            return rows

    def catalog(self, cutoff, fixed):
        if fixed == "none":
            return "none"
        rows = self.fetch(
            "SELECT version_identity FROM {s}.release_at(%s,%s)", (cutoff, fixed)
        )
        return rows[0]["version_identity"] if rows else "none"

    def selected_version(self, period, cutoff, version):
        if period == "1d" and version is None:
            return None
        function = "etf_weekly_at" if period == "1w" else "etf_daily_at"
        rows = self.fetch(
            "SELECT version_identity FROM {s}."
            + function
            + "(%s,NULL,NULL,NULL,NULL,%s) LIMIT 1",
            (cutoff, version),
        )
        require(not version or rows, "tdx_etf_version_unavailable")
        return rows[0]["version_identity"] if rows else None

    def has_data(self, cutoff):
        return self.fetch(
            """SELECT EXISTS(SELECT FROM {s}.etf_daily_at(%s) LIMIT 1)
            OR EXISTS(SELECT FROM {s}.etf_weekly_at(%s) LIMIT 1) present""",
            (cutoff, cutoff),
        )[0]["present"]

    def page(
        self,
        *,
        period,
        cutoff,
        version,
        catalog,
        market,
        instrument,
        start,
        end,
        offset,
        limit,
        search,
        order,
    ):
        selected = self.selected_version(period, cutoff, version)
        function = "etf_weekly_at" if period == "1w" else "etf_daily_at"
        # All cardinality, ordering and paging happen inside PostgreSQL. The
        # function receives the requested identity/range before any aggregation.
        statement = (
            """
            WITH native AS MATERIALIZED ("""
            + NATIVE
            + """),
            members AS MATERIALIZED ("""
            + (MEMBERS if catalog != "none" else NO_MEMBERS)
            + """),
            matches AS MATERIALIZED (
                SELECT b.*,m.name FROM native b LEFT JOIN members m
                USING(market,instrument)
                WHERE %(search)s='' OR strpos(lower(b.instrument || ' ' ||
                    coalesce(m.name,'')),lower(%(search)s))>0
            ), selected AS MATERIALIZED (
                SELECT * FROM matches WHERE %(period)s='1w'
                    OR %(start)s::date IS NOT NULL
                  OR trading_day=(SELECT max(trading_day) FROM matches)
            ), page AS (
                SELECT * FROM selected
                ORDER BY trading_day {direction},market,instrument
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM selected) total,
                coalesce((SELECT jsonb_agg(to_jsonb(p)
                ORDER BY p.trading_day {direction},p.market,p.instrument)
                FROM page p),'[]'::jsonb) rows
        """
        )
        params = dict(
            period=period,
            cutoff=cutoff,
            version=selected,
            catalog=catalog,
            market=market,
            instrument=instrument,
            start=start,
            end=end,
            offset=offset,
            limit=limit,
            search=search,
        )
        statement = (
            sql.SQL(statement)
            .format(
                s=sql.Identifier(self.schema),
                function=sql.Identifier(function),
                direction=sql.SQL("ASC" if order == "asc" else "DESC"),
            )
            .as_string()
        )
        result = self.fetch(statement, params)[0]
        # Daily reads can merge publications; never advertise the newest row
        # version as the version for the whole result.
        return dict(result, version=selected)

    def instruments(self, period, cutoff, catalog, version, search, offset, limit):
        selected = self.selected_version(period, cutoff, version)
        function = "etf_weekly_at" if period == "1w" else "etf_daily_at"
        statement = (
            """
            WITH held AS MATERIALIZED (
                SELECT market,instrument,min(trading_day) start,max(trading_day) end
                FROM {s}.{function}(%(cutoff)s,NULL,NULL,NULL,NULL,%(version)s)
                GROUP BY market,instrument
            ), members AS MATERIALIZED ("""
            + (MEMBERS if catalog != "none" else NO_MEMBERS)
            + """),
            matches AS MATERIALIZED (
                SELECT coalesce(h.market,m.market) market,
                    coalesce(h.instrument,m.instrument) instrument,
                    m.name,h.start,h.end,
                    CASE WHEN m.instrument IS NULL THEN 'retained_identity'
                         ELSE 'published_directory' END identity_evidence
                FROM held h FULL JOIN members m USING(market,instrument)
                WHERE %(search)s='' OR strpos(lower(coalesce(h.instrument,
                    m.instrument) || ' ' || coalesce(m.name,'')),
                    lower(%(search)s))>0
            ), page AS (
                SELECT * FROM matches ORDER BY market,instrument
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM matches) total,
                coalesce((SELECT jsonb_agg(to_jsonb(p) ORDER BY market,instrument)
                    FROM page p),'[]'::jsonb) rows
        """
        )
        statement = (
            sql.SQL(statement)
            .format(s=sql.Identifier(self.schema), function=sql.Identifier(function))
            .as_string()
        )
        result = self.fetch(
            statement,
            dict(
                cutoff=cutoff,
                catalog=catalog,
                version=selected,
                search=search,
                offset=offset,
                limit=limit,
            ),
        )[0]
        return dict(result, version=selected)

    def weekly_readthrough_context(
        self, cutoff, catalog, market, instrument, start, end
    ):
        members = self.fetch(
            """SELECT 1 FROM {s}.members_at(%s,%s)
                WHERE market=%s AND instrument=%s
                  AND category='ETF' AND fund_type='ETF' LIMIT 1""",
            (cutoff, catalog, market, instrument),
        )
        if not members:
            return None
        return {
            row["day"]: row["is_open"]
            for row in self.fetch(
                "SELECT day,is_open FROM mdf_calendar.days_at(%s,%s,%s)",
                (start, end, cutoff),
            )
        }

    def schedule(self, start, end, cutoff, period):
        if period == "1w":
            start -= timedelta(days=start.weekday())
            end += timedelta(days=6 - end.weekday())
        # No guessed weekday calendar and no current calendar injected into a
        # historical query. Missing schedule evidence stays unknown.
        return self.fetch(
            """SELECT count(*) FILTER(WHERE is_open) open_sessions,
                count(*) FILTER(WHERE is_open IS NULL) unknown_days,
                count(*) FILTER(WHERE is_open AND
                    day + time '15:05' > %s AT TIME ZONE 'Asia/Shanghai')
                    unclosed_sessions,
                max(available_at) available_at,
                array_agg(DISTINCT reason) FILTER(WHERE NOT is_open) closure_reasons
                FROM mdf_calendar.days_at(%s,%s,%s)""",
            (
                cutoff,
                max(start, date(1990, 1, 1)),
                min(end, date(2100, 12, 31)),
                cutoff,
            ),
        )[0]


def etf_kline_session(
    public_schema,
    *,
    connector=None,
    weekly_projection=None,
    daily_derivation_enabled=False,
):
    from market_data_foundation.historical.fund_roster_postgres import public_namespace

    public_namespace(public_schema)
    if connector is None:
        from market_data_foundation.storage.tdx_p0 import connect

        connector = connect

    @contextmanager
    def read():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            connection.execute("SET LOCAL statement_timeout = '15s'")
            now = connection.execute("SELECT transaction_timestamp()").fetchone()[0]
            yield EtfKline(
                PostgresEtfKlineStore(
                    connection,
                    public_schema,
                    weekly_projection=weekly_projection,
                    daily_derivation_enabled=daily_derivation_enabled,
                ),
                lambda: now,
            )

    return read
