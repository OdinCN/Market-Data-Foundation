"""Read ordinary market statistics through the installed public SQL function."""

import re
from contextlib import contextmanager

from psycopg import sql
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_board_statistics import (
    PUBLIC_FIELDS,
    BoardStatistics,
)


class PostgresBoardStatistics:
    def __init__(self, connection, public_schema):
        self.connection = connection
        self.statement = sql.SQL(
            """
            WITH filtered AS MATERIALIZED (
                SELECT {fields} FROM {schema}.statistics_at(%s,%s,%s,%s,%s)
            ), page AS (
                SELECT * FROM filtered ORDER BY source_day DESC,code
                LIMIT %s OFFSET %s
            )
            SELECT page.*,counts.total
            FROM (SELECT count(*) AS total FROM filtered) counts
            LEFT JOIN page ON true
            ORDER BY page.source_day DESC,page.code
            """
        ).format(
            schema=sql.Identifier(public_schema),
            fields=sql.SQL(",").join(sql.Identifier(field) for field in PUBLIC_FIELDS),
        )

    def page(self, cutoff, code, period, start, end, offset, limit):
        with self.connection.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(
                self.statement, (cutoff, code, period, start, end, limit, offset)
            ).fetchall()
        return [row for row in rows if row["code"] is not None], rows[0]["total"]


def board_statistics_session(public_schema, *, connector=None):
    require(
        isinstance(public_schema, str)
        and len(public_schema) <= 63
        and re.fullmatch(r"mdf_sector(?:_[a-z0-9_]+)?", public_schema),
        "unsafe_board_statistics_public_namespace",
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
            yield BoardStatistics(
                PostgresBoardStatistics(connection, public_schema), lambda: now
            )

    return read
