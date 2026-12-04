"""Stock week facts through the already installed public reader."""

import re
from contextlib import contextmanager

from psycopg import sql
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_stock_weekly import StockWeekly

BATCH = """
    SELECT count(*)::integer AS size, jsonb_agg(to_jsonb(w)) AS items
    FROM {schema}.weekly_at(%(cutoff)s,%(market)s,%(instrument)s,%(start)s,%(end)s,
                            %(version)s,{offset},1000) w
"""

# The public function exposes at most 1000 rows per call. Assemble its matching
# pages in SQL so counts, ordering, and the requested page see the same version.
WEEKS = """
    WITH RECURSIVE batches(position, size, items) AS (
        SELECT 0, b.size, b.items FROM ({first}) b
        UNION ALL
        SELECT p.position+1000, b.size, b.items
        FROM batches p CROSS JOIN LATERAL ({next}) b
        WHERE p.size=1000
    ), weeks AS MATERIALIZED (
        SELECT item AS payload, (item->>'market')::integer AS market,
               item->>'instrument' AS instrument, (item->>'ordinal')::bigint AS ordinal,
               (item->>'trading_day')::date AS trading_day,
               (item->>'week_start')::date AS week_start
        FROM batches CROSS JOIN LATERAL jsonb_array_elements(items) item
    )
"""


class PostgresStockWeekly:
    def __init__(self, connection, public_schema):
        self.connection = connection
        self.schema = sql.Identifier(public_schema)
        batch = sql.SQL(BATCH)
        self.weeks = sql.SQL(WEEKS).format(
            first=batch.format(schema=self.schema, offset=sql.Literal(0)),
            next=batch.format(schema=self.schema, offset=sql.SQL("p.position+1000")),
        )

    def fetch(self, statement, params):
        with self.connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(statement, params).fetchall()

    def version(self, cutoff, fixed):
        row = self.fetch(
            sql.SQL(
                """SELECT version_identity FROM {schema}.weekly_at(
                        %s,NULL,NULL,NULL,NULL,%s,0,1)"""
            ).format(schema=self.schema),
            (cutoff, fixed),
        )
        return row[0]["version_identity"] if row else None

    def bars(
        self,
        cutoff,
        version,
        market,
        instrument,
        start,
        end,
        *,
        latest,
        order,
        offset,
        limit,
    ):
        statement = self.weeks + sql.SQL(
            """, matching AS MATERIALIZED (
                SELECT * FROM weeks
                WHERE NOT %(latest)s OR week_start=(SELECT max(week_start) FROM weeks)
            ), page AS (
                SELECT * FROM matching
                ORDER BY trading_day {direction},market,instrument,ordinal
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM matching) AS total,
                   coalesce(jsonb_agg(payload
                       ORDER BY trading_day {direction},market,instrument,ordinal),
                       '[]'::jsonb) AS rows
            FROM page"""
        ).format(direction=sql.SQL("ASC" if order == "asc" else "DESC"))
        return self.fetch(
            statement,
            dict(
                cutoff=cutoff,
                version=version,
                market=market,
                instrument=instrument,
                start=start,
                end=end,
                latest=latest,
                offset=offset,
                limit=limit,
            ),
        )[0]

    def instruments(self, cutoff, version, market, *, search, offset, limit):
        # A full decimal code only matches an exact instrument. An exchange
        # prefix can also constrain the source function before it pages.
        instrument = None
        if re.fullmatch(r"(?:sz|sh|bj)?[0-9]{6}", search):
            instrument = search[-6:]
        exchange = search[:2]
        if market is None and exchange in ("sz", "sh", "bj"):
            market = ("sz", "sh", "bj").index(exchange)
        statement = self.weeks + sql.SQL(
            """, held AS MATERIALIZED (
                SELECT market,instrument, min(trading_day) AS start,
                       max(trading_day) AS "end"
                FROM weeks
                WHERE strpos(
                    (ARRAY['sz','sh','bj'])[market+1] || instrument,%(search)s)>0
                GROUP BY market,instrument
            ), page AS (
                SELECT * FROM held ORDER BY market,instrument
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM held) AS total,
                   coalesce(jsonb_agg(to_jsonb(page) ORDER BY market,instrument),
                            '[]'::jsonb) AS rows
            FROM page"""
        )
        return self.fetch(
            statement,
            dict(
                cutoff=cutoff,
                version=version,
                market=market,
                instrument=instrument,
                start=None,
                end=None,
                search=search,
                offset=offset,
                limit=limit,
            ),
        )[0]


def stock_weekly_session(public_schema, *, connector=None):
    require(
        isinstance(public_schema, str)
        and len(public_schema) <= 63
        and re.fullmatch(r"mdf_stock(?:_[a-z0-9_]+)?", public_schema),
        "unsafe_stock_weekly_public_namespace",
    )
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
            yield StockWeekly(
                PostgresStockWeekly(connection, public_schema), lambda: now
            )

    return read
