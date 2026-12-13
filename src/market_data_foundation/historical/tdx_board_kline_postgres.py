"""Publication-bound reads through the already installed board SQL functions."""

import re
from contextlib import contextmanager
from datetime import timedelta

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_board_kline import (
    CATEGORIES,
    BoardKline,
    weekly_row_key,
)
from market_data_foundation.historical.tdx_derived_weekly_query import (
    read_calendar,
    read_input_calendar,
)

# Only the source's classified views are used for names and ordinary board identity.
# Their union includes research identities missing from the default combined view.
CATALOG = """
    WITH ORDINALITY AS views(view_name, view_order)
    CROSS JOIN LATERAL {schema}.members_at(
        %(cutoff)s, views.view_name, %(day)s, %(catalog)s) m
"""

MEMBERS = (
    """
    SELECT DISTINCT ON (m.sector_id)
        m.sector_id, m.code, m.name, m.category
    FROM unnest(ARRAY['industry:ordinary_detail','industry:ordinary_l2',
        'industry:research_l1','industry:research_l2','industry:research_l3',
        'concept','style','region'])
"""
    + CATALOG
    + """
    WHERE %(catalog)s <> 'none' AND m.quote_state='NATIVE_CODE'
      AND (%(category)s::text IS NULL OR m.category=%(category)s)
      AND (%(sector_id)s::text IS NULL OR m.sector_id=%(sector_id)s)
    ORDER BY m.sector_id, views.view_order, m.ordinal
"""
)

STATISTICS = """
    SELECT sector_id FROM {schema}.members_at(
        %(cutoff)s, 'statistics', %(day)s, NULLIF(%(catalog)s,'none'))
"""

DAILY = """
    SELECT to_jsonb(d) - 'evidence_ref' AS payload, d.trading_day,
           d.trading_day AS period_day, d.sector_id, d.quote_code, d.category
    FROM {schema}.daily_at(%(cutoff)s,%(sector_id)s,%(start)s,%(end)s,
                           %(category)s,%(version)s,%(day)s) d
    WHERE d.category IN ('industry','concept','style','region')
"""

# The public weekly function caps each batch. Fetch its complete scoped relation
# inside SQL before computing the requested order, exact count and outer page.
WEEKLY_BATCH = """
    SELECT count(*)::integer AS size, jsonb_agg(to_jsonb(w)) AS items
    FROM {schema}.weekly_at(%(cutoff)s,%(sector_id)s,%(start)s,%(end)s,
                            %(category)s,%(version)s,{offset},1000) w
"""

WEEKLY_CHUNKS = """
    chunks(position, size, items) AS (
        SELECT 0, batch.size, batch.items FROM ({first}) batch
        UNION ALL
        SELECT c.position+1000, batch.size, batch.items
        FROM chunks c CROSS JOIN LATERAL ({next}) batch
        WHERE c.size=1000
    ),
"""

WEEKLY = """
    SELECT item AS payload, (item->>'trading_day')::date AS trading_day,
           (item->>'week_start')::date AS period_day, item->>'sector_id' AS sector_id,
           item->>'quote_code' AS quote_code, item->'categories'->>0 AS category
    FROM chunks c CROSS JOIN LATERAL jsonb_array_elements(c.items) item
    WHERE item->'categories' ?| ARRAY['industry','concept','style','region']
      AND NOT (item->'categories' ? 'statistics')
"""


class PostgresBoardKlineStore:
    def __init__(
        self,
        connection,
        schema,
        *,
        canonical_schema=None,
        weekly_projection=None,
        daily_derivation_enabled=False,
    ):
        self.connection, self.schema = connection, sql.Identifier(schema)
        self.canonical = sql.Identifier(canonical_schema) if canonical_schema else None
        self.weekly_projection = weekly_projection
        self.daily_derivation_enabled = daily_derivation_enabled is True

    def fetch(self, statement, params):
        with self.connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(statement, params).fetchall()

    def sql(self, statement):
        return sql.SQL(statement).format(schema=self.schema)

    def projected_week(self, week, cutoff, catalog, *, offset, limit):
        if self.weekly_projection is None:
            return None
        calendar = read_calendar(
            self.connection, week, week + timedelta(days=6), cutoff
        )
        sessions = [day for day, opened in calendar.items() if opened is True]
        if not sessions:
            return None
        selected = self.catalog(cutoff, max(sessions), catalog)
        return self.weekly_projection.read_at(
            self.connection,
            "sector",
            week,
            cutoff,
            catalog_version=selected,
            offset=offset,
            limit=limit,
            require_tracking=True,
        )

    def projection_status(self):
        return (
            "missing_or_stale"
            if self.weekly_projection
            and self.weekly_projection.tracking_bound("sector")
            else "unbound"
        )

    def weekly_daily_inputs(self, params, start, end):
        rows = self.bars(
            params,
            start=start,
            end=end,
            offset=0,
            limit=((end - start).days + 1) * len(CATEGORIES),
            order="asc",
        )["rows"]
        return rows, read_input_calendar(self.connection, rows, params["cutoff"])

    def catalog(self, cutoff, day, fixed):
        rows = self.fetch(
            self.sql(
                "SELECT version_id FROM {schema}.members_at"
                "(%s,'all:ordinary_detail',%s,%s) LIMIT 1"
            ),
            (cutoff, day, None if fixed == "none" else fixed),
        )
        if fixed == "none":
            require(not rows, "tdx_board_kline_catalog_unavailable")
        else:
            require(fixed is None or rows, "tdx_board_kline_catalog_unavailable")
        return rows[0]["version_id"] if rows else "none"

    def is_statistics(self, params):
        # Check the pinned directory and the historically qualified statistics
        # view even when no specific ordinary directory pin was requested.
        return bool(
            self.fetch(
                self.sql(
                    """SELECT 1 FROM {schema}.members_at(
                    %(cutoff)s, 'statistics', %(day)s, NULLIF(%(catalog)s,'none'))
                WHERE sector_id=%(sector_id)s LIMIT 1"""
                ),
                params,
            )
        )

    def selected_version(self, params, fixed):
        if params["period"] == "1d":
            if fixed is not None:
                rows = self.fetch(
                    self.sql(
                        """SELECT snapshot_id FROM {schema}.daily_at(
                            %(cutoff)s,NULL,NULL,NULL,%(category)s,%(fixed)s,%(day)s
                        ) LIMIT 1"""
                    ),
                    dict(params, fixed=fixed),
                )
                require(rows, "tdx_board_kline_version_unavailable")
            return fixed
        rows = self.fetch(
            self.sql(
                """SELECT version_identity FROM {schema}.weekly_at(
                    %(cutoff)s,NULL,NULL,NULL,NULL,%(fixed)s,0,1)"""
            ),
            dict(params, fixed=fixed),
        )
        require(fixed is None or rows, "tdx_board_kline_version_unavailable")
        return rows[0]["version_identity"] if rows else None

    def has_data(self, cutoff):
        return self.fetch(
            self.sql(
                """SELECT EXISTS (SELECT FROM {schema}.weekly_at(
                        %s,NULL,NULL,NULL,NULL,NULL,0,1))
                    OR EXISTS (SELECT FROM {schema}.daily_at(%s) LIMIT 1) AS present"""
            ),
            (cutoff, cutoff),
        )[0]["present"]

    def common(self, period):
        if period == "1d":
            prefix, native = sql.SQL(""), self.sql(DAILY)
        else:
            batch = sql.SQL(WEEKLY_BATCH)
            prefix = sql.SQL(WEEKLY_CHUNKS).format(
                first=batch.format(schema=self.schema, offset=sql.Literal(0)),
                next=batch.format(
                    schema=self.schema, offset=sql.SQL("c.position+1000")
                ),
            )
            native = sql.SQL(WEEKLY)
        return sql.SQL(
            """WITH RECURSIVE {chunks}
                statistics AS MATERIALIZED ({statistics}),
                members AS MATERIALIZED ({members}),
                raw AS ({native}),
                native AS MATERIALIZED (
                    SELECT raw.* FROM raw
                    WHERE NOT EXISTS (
                        SELECT FROM statistics s WHERE s.sector_id=raw.sector_id
                    )
                )"""
        ).format(
            chunks=prefix,
            statistics=self.sql(STATISTICS),
            members=self.sql(MEMBERS),
            native=native,
        )

    def bars(self, params, *, start, end, offset, limit, order):
        statement = self.common(params["period"]) + sql.SQL(
            """, scoped AS MATERIALIZED (
                SELECT n.*,m.name,
                    CASE WHEN m.sector_id IS NULL THEN 'retained_identity'
                         ELSE 'published_directory' END AS identity_evidence
                FROM native n LEFT JOIN members m USING(sector_id)
                WHERE %(start)s::date IS NOT NULL
                   OR n.period_day=(SELECT max(period_day) FROM native)
            ), page AS (
                SELECT * FROM scoped ORDER BY trading_day {direction},sector_id,category
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM scoped) AS total,
               COALESCE(jsonb_agg(payload || jsonb_build_object(
                         'name',name,'identity_evidence',identity_evidence)
                         ORDER BY trading_day {direction},sector_id,category),
                         '[]'::jsonb) AS rows
            FROM page"""
        ).format(direction=sql.SQL("ASC" if order == "asc" else "DESC"))
        return self.fetch(
            statement, dict(params, start=start, end=end, offset=offset, limit=limit)
        )[0]

    def legacy_weekly_evidence(self, rows):
        if not rows or self.canonical is None:
            return {}
        fields = (
            "version_identity",
            "ordinal",
            "trading_day",
            "quote_code",
            "raw_sha256",
            "snapshot_available_at",
            "first_available_at",
        )
        selected = [{key: row[key] for key in fields} for row in rows]
        retained = self.fetch(
            sql.SQL(
                """SELECT b.version_identity,b.ordinal,q.quote_code,b.extra,
                       published.usable_iso AS snapshot_available_at,
                       CASE WHEN q.first_available_at=q.snapshot_available_at
                            THEN published.usable_iso ELSE first.usable_iso
                       END AS first_available_at
                   FROM jsonb_to_recordset(%s) AS q(
                       version_identity text,ordinal bigint,trading_day date,
                       quote_code text,raw_sha256 text,
                       snapshot_available_at timestamptz,first_available_at timestamptz
                   )
                   JOIN {schema}.weekly_bar b ON b.family='sector' AND b.market=1
                       AND b.version_identity=q.version_identity AND b.ordinal=q.ordinal
                       AND b.trading_day=q.trading_day
                       AND 'sh' || b.instrument=q.quote_code
                       AND b.extra->>'raw_sha256' IS NOT DISTINCT FROM q.raw_sha256
                   LEFT JOIN LATERAL (
                       SELECT p.usable_iso FROM {schema}.weekly_publication p
                       WHERE p.family=b.family AND p.version_identity=b.version_identity
                           AND p.usable_at=q.snapshot_available_at
                       ORDER BY p.decision_at,p.publication_id LIMIT 1
                   ) published ON true
                   LEFT JOIN LATERAL (
                       SELECT p.usable_iso
                       FROM {schema}.weekly_bar earlier
                       JOIN {schema}.weekly_publication p USING(family,version_identity)
                       WHERE q.first_available_at<q.snapshot_available_at
                           AND p.usable_at=q.first_available_at
                           AND (earlier.family,earlier.market,
                                earlier.instrument,earlier.trading_day)
                               =(b.family,b.market,b.instrument,b.trading_day)
                           AND (earlier.open,earlier.high,earlier.low,
                                earlier.close,earlier.volume,earlier.amount)
                               =(b.open,b.high,b.low,b.close,b.volume,b.amount)
                           AND earlier.extra::jsonb=b.extra::jsonb
                       ORDER BY p.version_identity COLLATE "C",
                                p.decision_at,p.publication_id
                       LIMIT 1
                   ) first ON true"""
            ).format(schema=self.canonical),
            (Jsonb(selected),),
        )
        fallback = [
            row
            for row in retained
            if not (
                row["extra"].get("native_context_summary")
                or row["extra"].get("native_context_checks")
            )
        ]
        if fallback:
            release_context = {
                row["version_identity"]: row["context"] or {}
                for row in self.fetch(
                    sql.SQL(
                        """SELECT version_identity,
                                  provenance->'native_context' AS context
                           FROM {schema}.weekly_release
                           WHERE family='sector' AND version_identity=ANY(%s)"""
                    ).format(schema=self.canonical),
                    (sorted({row["version_identity"] for row in fallback}),),
                )
            }
            for row in fallback:
                row["native_context_checks"] = release_context.get(
                    row["version_identity"], {}
                ).get(row["quote_code"], [])
        return {weekly_row_key(row): row for row in retained}

    def instruments(self, params, *, search, offset, limit):
        statement = self.common(params["period"]) + sql.SQL(
            """, held AS (
                SELECT sector_id, min(quote_code) AS quote_code,
                    min(category) AS category, min(trading_day) AS start,
                    max(trading_day) AS "end"
                FROM native GROUP BY sector_id
            ), candidates AS (
                SELECT coalesce(m.sector_id,h.sector_id) sector_id, m.name,
                       coalesce(h.quote_code,'sh' || m.code) AS code,
                       coalesce(h.quote_code,'sh' || m.code) AS quote_code,
                       coalesce(m.category,h.category) AS category,
                       CASE WHEN m.sector_id IS NULL THEN '[]'::jsonb
                            ELSE jsonb_build_array(jsonb_build_object(
                                'sector_id',m.sector_id,'category',m.category,
                                'name',m.name)) END AS memberships,
                       h.start,h."end",
                       CASE WHEN m.sector_id IS NULL THEN 'retained_identity'
                            ELSE 'published_directory' END AS identity_evidence
                FROM held h FULL JOIN members m USING(sector_id)
            ), matching AS MATERIALIZED (
                SELECT * FROM candidates WHERE %(search)s=''
                OR strpos(lower(sector_id || ' ' || coalesce(name,'')),
                          lower(%(search)s))>0
            ), page AS (
                SELECT * FROM matching ORDER BY sector_id
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM matching) AS total,
                   coalesce(jsonb_agg(to_jsonb(page) ORDER BY sector_id),
                            '[]'::jsonb) AS rows
            FROM page"""
        )
        return self.fetch(
            statement,
            dict(
                params,
                search=search.strip(),
                start=None,
                end=None,
                offset=offset,
                limit=limit,
            ),
        )[0]


def board_kline_session(
    public_schema,
    *,
    canonical_schema=None,
    connector=None,
    weekly_projection=None,
    daily_derivation_enabled=False,
):
    require(
        isinstance(public_schema, str)
        and len(public_schema) <= 63
        and re.fullmatch(r"mdf_sector(?:_[a-z0-9_]+)?", public_schema),
        "unsafe_board_kline_public_namespace",
    )
    require(
        canonical_schema is None
        or (
            isinstance(canonical_schema, str)
            and len(canonical_schema) <= 63
            and re.fullmatch(r"mdf_[a-z0-9_]+", canonical_schema)
        ),
        "unsafe_board_kline_canonical_namespace",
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
            yield BoardKline(
                PostgresBoardKlineStore(
                    connection,
                    public_schema,
                    canonical_schema=canonical_schema,
                    weekly_projection=weekly_projection,
                    daily_derivation_enabled=daily_derivation_enabled,
                ),
                lambda: now,
            )

    return read
