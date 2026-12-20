"""Read the existing native index PostgreSQL projection without a writer."""

from dataclasses import dataclass
from datetime import date

from psycopg import sql
from psycopg.rows import dict_row

from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)

ACTIVE = """AND coalesce((
    SELECT i.decision FROM __SCHEMA__.index_kline_ingest i
    WHERE i.source_version=r.source_version AND i.visible_at<=%(cutoff)s
    ORDER BY i.decision_at DESC,i.publication_id DESC LIMIT 1
), 'publish') IN ('publish','restore')"""

COVERAGE_PIN = """AND (
    %(upper)s::text IS NULL OR (
        r.source_version NOT LIKE 'tdx-index-kline-coverage-%%'
        OR r.available_at <= %(upper_at)s::timestamptz
    )
)"""


_ADMITTED = """
    WITH admitted AS (
        SELECT * FROM unnest(%(official_ids)s::text[], %(security_ids)s::text[])
        AS a(official_id,security_id)
    ),"""


def _visibility_sql(coverage_pin):
    return (
        _ADMITTED
        + """ selected AS (
        SELECT DISTINCT ON ({identity},b.slot)
            b.*,r.observed_at,r.available_at,r.source_available_at,
            r.identity_snapshot,r.identity_verified_at,r.source_version,r.source_run,
            r.evidence_ref,r.evidence_sha256,r.units
        FROM __SCHEMA__.index_kline_bar b
        JOIN admitted a USING(official_id,security_id)
        JOIN __SCHEMA__.index_kline_release r USING(release_id)
        WHERE b.period=%(period)s AND r.available_at<=%(cutoff)s
        AND (%(start)s::date IS NULL OR b.slot>=%(start)s)
        AND (%(end)s::date IS NULL OR b.slot<=%(end)s)
        AND (%(source_version)s::text IS NULL OR r.source_version=%(source_version)s)
        AND (%(source_run)s::text IS NULL OR r.source_run=%(source_run)s)
        """
        + ACTIVE
        + coverage_pin
        + """
        ORDER BY {identity},b.slot,b.is_complete DESC NULLS LAST,
            coalesce(r.observed_at,r.source_available_at) DESC,
            (b.volume IS NOT NULL)::integer+(b.amount IS NOT NULL)::integer DESC,
            r.observed_at DESC NULLS LAST,r.available_at DESC,r.release_id DESC
    ), filtered AS (
        SELECT * FROM selected WHERE NOT %(latest)s
            OR slot=(SELECT max(slot) FROM selected)
    )
        """
    )


VISIBLE = _visibility_sql(COVERAGE_PIN)
ROSTER_PINNED_VISIBLE = _visibility_sql(
    COVERAGE_PIN + " AND r.source_version NOT LIKE 'read-through:%%'\n"
)


# Keep one relation boundary for the query, its counts and previews, route
# inventory, and lineage pins. These are fixed SQL templates, never user input.
_RELEASE = "__SCHEMA__.index_kline_release"
_INGEST = "__SCHEMA__.index_kline_ingest"
_CLOCKS = """
    SELECT event_id,source_version,publication_id,decision,declared_at,
        coalesce(committed_at, CASE WHEN current_setting('track_commit_timestamp')='on'
            THEN pg_xact_commit_timestamp(xmin) END) AS actual
    FROM __SCHEMA__.index_projection_change
"""
_TRACKED_RELEASE = f"""(
    SELECT k.* FROM {_RELEASE} k
    LEFT JOIN LATERAL (
        {_CLOCKS} WHERE event_id='release:'||k.release_id LIMIT 1
    ) c ON k.period='1d'
    WHERE c.event_id IS NULL OR (
        c.source_version=k.source_version AND c.decision='publish'
        AND c.declared_at=k.available_at AND c.actual<=%(cutoff)s
    )
)"""


# Bound daily pages can span many bars per release and releases per version.
# Qualify just the requested releases, then apply the same latest-decision
# rule once per version, *before* joining bars. The limits on clock lookups
# keep each unique event_id probe parameterized, including unsealed events.
_DAILY_RELEASES = f"""
    eligible AS MATERIALIZED (
        SELECT r.* FROM {_TRACKED_RELEASE} r
        WHERE r.period=%(period)s AND r.available_at<=%(cutoff)s
        AND (%(source_version)s::text IS NULL OR r.source_version=%(source_version)s)
        AND (%(source_run)s::text IS NULL OR r.source_run=%(source_run)s)
        AND (r.official_id,r.security_id) IN (SELECT * FROM admitted)
    ), versions AS MATERIALIZED (
        SELECT DISTINCT source_version FROM eligible
    ), active_versions AS MATERIALIZED (
        SELECT r.source_version FROM versions r WHERE TRUE {ACTIVE}
    ), active_release AS (
        SELECT e.* FROM eligible e JOIN active_versions USING(source_version)
    ),"""


def _tracked_sql(source):
    # A missing event is historical, not an event with an unknown clock.
    # A known future decision is not yet effective. An *unknown* decision
    # must stay in the ordering as a veto: removing it might revive a
    # withdrawn version via ACTIVE's no-decision default.
    if source.startswith(_ADMITTED):
        # Also covers lineage pins, inventory and the empty-slot query.
        page = source.removeprefix(_ADMITTED).replace(ACTIVE, "")
        source = _ADMITTED + _DAILY_RELEASES + page.replace(_RELEASE, "active_release")
        daily = "TRUE"
    else:
        daily = "r.period='1d'" if _RELEASE in source else "TRUE"
        source = source.replace(_RELEASE, _TRACKED_RELEASE)
    decisions = f"""(
        SELECT d.publication_id,d.source_version,d.decision_at,d.visible_at,
            d.imported_at,
            CASE WHEN c.event_id IS NULL OR (
                c.actual IS NOT NULL AND c.source_version=d.source_version
                AND c.publication_id=d.publication_id AND c.decision=d.decision
                AND c.declared_at=d.visible_at
            ) THEN d.decision ELSE 'unknown' END AS decision
        FROM {_INGEST} d
        LEFT JOIN LATERAL (
            {_CLOCKS} WHERE event_id='publication:'||d.publication_id LIMIT 1
        ) c ON {daily}
        WHERE c.actual IS NULL OR c.actual<=%(cutoff)s
    )"""
    return source.replace(_INGEST, decisions)


class Store:
    def __init__(self, schema):
        self.schema = validate_schema(schema)

    def _tracking_bound(self, conn):
        # Probe in the reader's snapshot, not on the shared Store: binding
        # may be installed between requests. Do not reference 004 on old DBs.
        binding = self.schema + ".index_projection_binding"
        if conn.execute("SELECT to_regclass(%s)", (binding,)).fetchone()[0] is None:
            return False
        return bool(
            self.execute(
                conn,
                "SELECT 1 FROM __SCHEMA__.index_projection_binding WHERE singleton",
            )
        )

    def execute(self, conn, source, params=None):
        if (
            (_RELEASE in source or _INGEST in source)
            and params
            and "cutoff" in params
            and params.get("period") != "1w"
            and self._tracking_bound(conn)
        ):
            source = _tracked_sql(source)
        statement = sql.SQL(
            source.replace("__SCHEMA__", sql.Identifier(self.schema).as_string())
        )
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(statement, params, prepare=False)
            return cursor.fetchall()

    def ensure_ready(self, conn):
        state = conn.execute(
            "SELECT to_regclass(%s)", (self.schema + ".index_kline_state",)
        ).fetchone()
        if state[0] is None:
            raise IndexRelationalUnavailable("index_kline_not_installed")
        if not self.execute(
            conn, "SELECT 1 FROM __SCHEMA__.index_kline_state WHERE revision=1"
        ):
            raise IndexRelationalUnavailable("index_kline_seed_not_sealed")

    def has_data(self, conn, cutoff):
        self.ensure_ready(conn)
        return self.execute(
            conn,
            """SELECT EXISTS(
                SELECT FROM __SCHEMA__.index_kline_release r
                WHERE r.available_at<=%(cutoff)s
                AND EXISTS(SELECT FROM __SCHEMA__.index_kline_bar b
                           WHERE b.release_id=r.release_id)
            """
            + ACTIVE
            + ") AS present",
            dict(cutoff=cutoff),
        )[0]["present"]

    def read(self, conn, args, *, slots=False, order="desc"):
        direction = "ASC" if order == "asc" else "DESC"
        period = args["period"]
        identity = (
            "b.official_id,b.security_id" if args["exact_sid"] else "b.official_id"
        )
        source = ROSTER_PINNED_VISIBLE if args.get("exclude_read_through") else VISIBLE
        visible = source.format(identity=identity)
        summary = self.execute(
            conn,
            visible
            + """SELECT count(*) total,
            min(CASE WHEN period='1d' THEN slot ELSE week_end END) first,
            max(CASE WHEN period='1d' THEN slot ELSE week_end END) last
            FROM filtered""",
            args,
        )[0]
        rows = self.execute(
            conn,
            visible
            + f"""SELECT * FROM filtered ORDER BY slot {direction},official_id
            OFFSET %(offset)s LIMIT %(limit)s""",
            args,
        )
        held, observed, fresh, empty = set(), set(), set(), set()
        if slots:
            for item in self.execute(
                conn,
                visible
                + """SELECT slot,is_complete,observed_at,
                %(cutoff)s - interval '15 minutes' freshness FROM selected""",
                args,
            ):
                slot = item["slot"]
                observed.add(slot)
                if item["is_complete"] is True or (
                    period == "1d" and item["is_complete"] is None
                ):
                    held.add(slot)
                if item["observed_at"] and item["observed_at"] >= item["freshness"]:
                    fresh.add(slot)
            empty = {
                r["slot"]
                for r in self.execute(
                    conn,
                    visible
                    + """SELECT DISTINCT e.slot FROM __SCHEMA__.index_kline_empty e
                    JOIN __SCHEMA__.index_kline_release r USING(release_id)
                    JOIN admitted a USING(official_id,security_id)
                    WHERE r.period=%(period)s AND r.available_at<=%(cutoff)s
                    AND %(cutoff)s < r.available_at + interval '24 hours'
                    AND e.slot BETWEEN %(start)s AND %(end)s
                    AND (%(source_version)s::text IS NULL
                        OR r.source_version=%(source_version)s)
                    AND (%(source_run)s::text IS NULL OR r.source_run=%(source_run)s)"""
                    + ACTIVE
                    + COVERAGE_PIN,
                    args,
                )
            }
        return Page(
            rows,
            summary["total"],
            summary["first"],
            summary["last"],
            held,
            observed,
            fresh,
            empty,
        )

    def daily_holdings(self, conn, routes, *, cutoff, upper, upper_at):
        self.ensure_ready(conn)
        rows = self.execute(
            conn,
            """SELECT a.official_id,a.security_id
            FROM unnest(%(official_ids)s::text[], %(security_ids)s::text[])
                AS a(official_id,security_id)
            WHERE EXISTS (
                SELECT FROM __SCHEMA__.index_kline_release r
                WHERE r.period='1d'
                AND (r.official_id,r.security_id)=(a.official_id,a.security_id)
                AND r.available_at<=%(cutoff)s
                AND EXISTS(SELECT FROM __SCHEMA__.index_kline_bar b
                           WHERE b.release_id=r.release_id)
            """
            + ACTIVE
            + COVERAGE_PIN
            + ")",
            dict(
                cutoff=cutoff,
                upper=upper,
                upper_at=upper_at,
                official_ids=[route["official_id"] for route in routes],
                security_ids=[route["security_id"] for route in routes],
            ),
        )
        return {(row["official_id"], row["security_id"]) for row in rows}

    def instruments(self, conn, args):
        return self.execute(
            conn,
            VISIBLE.format(identity="b.official_id,b.security_id")
            + """
            SELECT official_id,security_id,
                CASE WHEN security_id LIKE 'tdx-ex:%%' THEN 'exhq' ELSE 'standard'
                    END quote_channel,
                split_part(security_id,':',2)::integer market,
                CASE WHEN security_id LIKE 'tdx-ex:%%'
                    THEN split_part(security_id,':',3)::integer END quote_category,
                regexp_replace(security_id,'^.*:','') instrument,
                count(*) count,min(slot) start,max(slot) end
            FROM filtered
            GROUP BY official_id,security_id
            ORDER BY market DESC,instrument,security_id,official_id
            """,
            args,
        )


@dataclass(frozen=True)
class Page:
    rows: list
    total: int
    first: date | None
    last: date | None
    held: set
    observed: set
    fresh: set
    empty: set
