"""Explicit build and read entry points for local, immutable weekly projections."""

import json
import re
from datetime import UTC, date
from decimal import Decimal

from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import digest, instant, require
from market_data_foundation.historical.tdx_weekly_cross_section import (
    FAMILIES,
    build_week,
    closed_sessions,
    week_range,
)
from market_data_foundation.runtime.release_resources import release_root
from market_data_foundation.storage import tdx_kline_visibility

MIGRATION = (
    release_root()
    / "db"
    / "tdx_weekly_cross_section"
    / "001_projection.sql"
)
VISIBLE_FAMILY = "market-derived-weekly"
INPUT_FAMILY = "market-derived-weekly-input"
DEFAULT_SCHEMA = "mdf_tdx_daily"


def _namespace(schema):
    require(
        isinstance(schema, str)
        and len(schema) <= 63
        and re.fullmatch(r"mdf_[a-z0-9_]+", schema),
        "tdx_weekly_cross_schema",
    )
    return schema


def _json_scalar(value):
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(type(value).__name__)


def _encode(value):
    return json.dumps(
        value,
        default=_json_scalar,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def install(connection, schema):
    _namespace(schema)
    with connection.transaction():
        owned, tracked, existing = connection.execute(
            """SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname=%s
                               AND pg_get_userbyid(nspowner)=current_user) AS owned,
                      current_setting('track_commit_timestamp')='on' AS tracked,
                      to_regprocedure(%s) IS NOT NULL AS installed""",
            (schema, schema + ".kline_visible_at(text,text,timestamptz)"),
        ).fetchone()
        require(owned and tracked, "tdx_weekly_cross_storage_precondition")
        if not existing:
            tdx_kline_visibility.install(connection, schema)
        connection.execute(
            MIGRATION.read_text().replace(
                "__SCHEMA__", sql.Identifier(schema).as_string(connection)
            )
        )


def invalidate(connection, schema, family, week_start, source_identity):
    """Register an input change in the same transaction as the source release."""
    _namespace(schema)
    require(
        connection.info.transaction_status == TransactionStatus.INTRANS,
        "tdx_weekly_cross_input_requires_transaction",
    )
    require(family in FAMILIES, "tdx_weekly_cross_family")
    require(
        type(week_start) is date
        and week_start.weekday() == 0
        and isinstance(source_identity, str)
        and source_identity,
        "tdx_weekly_cross_input_identity",
    )
    identity = digest(_encode([family, week_start, source_identity]).encode())
    inserted = connection.execute(
        sql.SQL(
            """INSERT INTO {} (identity,family,week_start) VALUES (%s,%s,%s)
            ON CONFLICT (identity) DO NOTHING RETURNING identity"""
        ).format(sql.Identifier(schema, "market_weekly_derived_invalidation")),
        (identity, family, week_start),
    ).fetchone()
    if inserted:
        tdx_kline_visibility.register(connection, schema, INPUT_FAMILY, identity)
    return identity


class WeeklyCrossSection:
    def __init__(self, connector=None, schema=DEFAULT_SCHEMA, *, tracked_since=None):
        self.connector = connector
        self.schema = _namespace(schema)
        self.tracked_since = dict(tracked_since or {})
        for family, started in self.tracked_since.items():
            require(family in FAMILIES, "tdx_weekly_cross_family")
            instant(started)

    def tracking_bound(self, family):
        return family in self.tracked_since

    def _statement(self, query):
        return sql.SQL(query).format(s=sql.Identifier(self.schema))

    def _calendar(self, cursor, start, end, cutoff):
        evidence = cursor.execute(
            """SELECT day,is_open,reason,evidence_state,source,available_at
            FROM mdf_calendar.days_at(%s,%s,%s) ORDER BY day""",
            (start, end, cutoff),
        ).fetchall()
        return {row["day"]: row["is_open"] for row in evidence}, evidence

    def refresh(self, family, week_start, source_cutoff, source):
        """Publish one explicitly scoped closed week from a local daily reader."""
        require(family in FAMILIES, "tdx_weekly_cross_family")
        start, end = week_range(week_start, source_cutoff)
        source_cutoff = source_cutoff.astimezone(UTC)
        with self.connector() as conn:
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute("SET LOCAL statement_timeout='30s'")
                gate = cur.execute(
                    """SELECT pg_try_advisory_xact_lock(721607,%s) AS locked,
                              transaction_timestamp() AS entered""",
                    (start.toordinal() * len(FAMILIES) + FAMILIES.index(family),),
                ).fetchone()
                require(gate["locked"], "tdx_weekly_cross_refresh_in_progress")
                require(
                    source_cutoff <= gate["entered"], "tdx_weekly_cross_future_cutoff"
                )
                calendar, calendar_evidence = self._calendar(
                    cur, start, end, source_cutoff
                )
                _, sessions = closed_sessions(start, source_cutoff, calendar)
                inputs = source(conn, start, sessions[-1], source_cutoff)
                require(inputs.family == family, "tdx_weekly_cross_binding")
                scope, rows = build_week(start, source_cutoff, calendar, inputs)
                scope["calendar_version"] = digest(_encode(calendar_evidence).encode())
                scope["input_versions"] = sorted(
                    {
                        version
                        for row in rows
                        for version in row.get("input_versions", ())
                    }
                )
                version = digest(
                    _encode([family, start, source_cutoff, scope, rows]).encode()
                )
                inserted = cur.execute(
                    self._statement(
                        """INSERT INTO {s}.market_weekly_derived_generation
                           (version,family,week_start,source_cutoff,scope)
                           VALUES (%s,%s,%s,%s,%s) ON CONFLICT (version) DO NOTHING
                           RETURNING version"""
                    ),
                    (
                        version,
                        family,
                        start,
                        source_cutoff,
                        Jsonb(scope, dumps=_encode),
                    ),
                ).fetchone()
                if inserted:
                    with cur.copy(
                        self._statement(
                            "COPY {s}.market_weekly_derived_member"
                            " (version,member_key,fact) FROM STDIN"
                        )
                    ) as copy:
                        for row in rows:
                            copy.write_row(
                                (version, row["member_key"], Jsonb(row, dumps=_encode))
                            )
                    tdx_kline_visibility.register(
                        conn, self.schema, VISIBLE_FAMILY, version
                    )
            proof = tdx_kline_visibility.seal(
                conn, self.schema, VISIBLE_FAMILY, version
            )
            require(proof is not None, "tdx_weekly_cross_commit_evidence_missing")
        return dict(version=version, published_at=proof[0], source_cutoff=source_cutoff)

    def read(self, family, week_start, as_of, *, version=None, offset=0, limit=100):
        """Read only a stored generation visible at the specified cutoff."""
        with self.connector() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SET LOCAL statement_timeout='5s'")
            return self.read_at(
                conn,
                family,
                week_start,
                as_of,
                version=version,
                offset=offset,
                limit=limit,
            )

    def read_at(
        self,
        conn,
        family,
        week_start,
        as_of,
        *,
        version=None,
        offset=0,
        limit=100,
        catalog_version=None,
        coverage_version=None,
        market=None,
        require_tracking=False,
    ):
        """A bounded read within the same published-data snapshot as the caller."""
        require(family in FAMILIES, "tdx_weekly_cross_family")
        start, end = week_range(week_start, as_of)
        require(
            type(offset) is int
            and 0 <= offset <= 2147483647
            and type(limit) is int
            and 1 <= limit <= 1000,
            "tdx_weekly_cross_page",
        )
        require(
            market is None or type(market) is int and market in (0, 1),
            "tdx_weekly_cross_market",
        )
        tracked_since = self.tracked_since.get(family) if require_tracking else None
        if require_tracking and (tracked_since is None or tracked_since > as_of):
            return None
        params = dict(
            family=family,
            start=start,
            cutoff=as_of,
            version=version,
            catalog=catalog_version,
            coverage=coverage_version,
            market=market,
            tracked_since=tracked_since,
            offset=offset,
            limit=limit,
        )
        with conn.cursor(row_factory=dict_row) as cur:
            exists = cur.execute(
                "SELECT to_regclass(%s) IS NOT NULL AS ready",
                (self.schema + ".market_weekly_derived_generation",),
            ).fetchone()
            if not exists["ready"]:
                return None
            if version is None:
                _, evidence = self._calendar(cur, start, end, as_of)
                params["calendar"] = digest(_encode(evidence).encode())
            else:
                params["calendar"] = None
            release = cur.execute(
                self._statement(
                    """WITH changes AS MATERIALIZED (
                        SELECT {s}.kline_visible_at(
                            'market-derived-weekly-input',identity,NULL
                        ) AS changed_at
                        FROM {s}.market_weekly_derived_invalidation
                        WHERE family=%(family)s AND week_start=%(start)s
                    ), gated AS (
                        SELECT g.*,{s}.kline_visible_at(
                            'market-derived-weekly',version,NULL
                        ) AS published_at
                        FROM {s}.market_weekly_derived_generation g
                        WHERE family=%(family)s AND week_start=%(start)s
                          AND source_cutoff<=%(cutoff)s
                          AND (%(tracked_since)s::timestamptz IS NULL
                               OR source_cutoff >= %(tracked_since)s)
                          AND (%(version)s::text IS NULL OR version=%(version)s)
                          AND (%(catalog)s::text IS NULL
                               OR scope->>'catalog_version'=%(catalog)s)
                          AND (%(coverage)s::text IS NULL
                               OR scope->>'coverage_version'=%(coverage)s)
                          AND (%(calendar)s::text IS NULL
                               OR scope->>'calendar_version'=%(calendar)s)
                          AND (%(version)s::text IS NOT NULL OR NOT EXISTS(
                              SELECT FROM changes c WHERE c.changed_at IS NULL
                               OR c.changed_at>g.source_cutoff
                                  AND c.changed_at<=%(cutoff)s))
                    )
                    SELECT version,source_cutoff,scope,published_at FROM gated
                    WHERE published_at<=%(cutoff)s
                    ORDER BY source_cutoff DESC,published_at DESC,version DESC
                    LIMIT 1"""
                ),
                params,
            ).fetchone()
            if release is None:
                return None
            subset = """FROM {s}.market_weekly_derived_member
                WHERE version=%(version)s
                AND (%(market)s::int IS NULL OR fact->>'market'=%(market)s::text)
            """
            params["version"] = release["version"]
            total = cur.execute(
                self._statement("SELECT count(*) AS total " + subset), params
            ).fetchone()["total"]
            rows = cur.execute(
                self._statement(
                    "SELECT fact "
                    + subset
                    + " ORDER BY member_key OFFSET %(offset)s LIMIT %(limit)s"
                ),
                params,
            ).fetchall()
        return dict(
            release,
            family=family,
            week_start=start,
            as_of=as_of,
            total=total,
            rows=[row["fact"] for row in rows],
            offset=offset,
            limit=limit,
            next_offset=offset + len(rows) if offset + len(rows) < total else None,
            provider_requests=0,
        )
