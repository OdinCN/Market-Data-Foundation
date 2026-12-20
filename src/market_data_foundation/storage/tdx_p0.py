"DEV TDX storage composition over B1; local queries never construct a source."

import json
import re
import threading
import tomllib
from contextlib import nullcontext
from copy import copy
from datetime import UTC, date, datetime
from functools import cache

from psycopg.errors import UndefinedTable
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import digest, require
from market_data_foundation.historical.tdx_p0_roster import PATTERNS
from market_data_foundation.historical.tdx_trading_calendar import (
    CALENDAR_AUTHORITIES,
    calendar_with_supplements,
    unanimous_legacy_days,
    year_sessions,
)
from market_data_foundation.runtime.release_resources import release_root
from market_data_foundation.storage import tdx_kline_visibility
from market_data_foundation.storage.market_dataset_postgres import (
    connect_dev,
    preflight,
)
from market_data_foundation.storage.tdx_daily_pg import SQL_DIR, Counts, write_batch

P0_SCHEMA = "mdf_tdx_daily"
P0_COMMIT_FAMILY = "stock-p0-daily"
DAILY_CORRECTIONS_SQL = (
    release_root()
    / "db/tdx_stock_daily_corrections/001_access.sql"
)
DAILY_CORRECTIONS_SIGNATURE = (
    "mdf_stock.daily_corrections_at("
    "timestamptz,integer,text,date,date,text,integer,integer)"
)


@cache
def _daily_corrections_body():
    _, body, _ = DAILY_CORRECTIONS_SQL.read_text(encoding="utf-8").split("$$")
    return body


def require_daily_write_ready(conn):
    """Require both the commit clock and the upgraded corrections reader."""
    storage_ready, installed_body = conn.execute(
        """SELECT current_setting('track_commit_timestamp')='on'
                  AND to_regclass('mdf_tdx_daily.p0_visible_batch_publications')
                      IS NOT NULL,
                  (SELECT prosrc FROM pg_proc
                   WHERE oid=to_regprocedure(%s) AND prosecdef AND provolatile='s'
                     AND proconfig=ARRAY['search_path=pg_catalog'])""",
        (DAILY_CORRECTIONS_SIGNATURE,),
    ).fetchone()
    require(storage_ready, "tdx_p0_commit_visibility_unavailable")
    require(
        installed_body == _daily_corrections_body(),
        "tdx_p0_daily_corrections_upgrade_required",
    )


def publication_evidence_key(batch):
    identity = json.dumps([batch.source, batch.batch_id], separators=(",", ":"))
    return digest(identity.encode("ascii"))


def install_publication_visibility(conn):
    tdx_kline_visibility.install(conn, P0_SCHEMA)
    conn.execute((SQL_DIR / "013_p0_commit_visibility.sql").read_text())


def connect():
    with open("/srv/market-data-foundation/config/local/secret.toml", "rb") as stream:
        password = tomllib.load(stream)["postgres"]["password"]
    return connect_dev(password)


def migrate(conn, *, dev_opt_in=False):
    require(dev_opt_in is True, "tdx_dev_migration_opt_in_required")
    preflight(conn)
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(721603,1)")
        if not conn.execute("SELECT to_regnamespace('mdf_tdx_daily')").fetchone()[0]:
            conn.execute((SQL_DIR / "001_current.sql").read_text())
        owner = conn.execute(
            (
                "SELECT pg_get_userbyid(nspowner)=current_user FROM pg_namespace "
                "WHERE nspname='mdf_tdx_daily'"
            )
        ).fetchone()
        require(owner == (True,), "tdx_namespace_owner_mismatch")
        if not conn.execute(
            "SELECT to_regclass('mdf_tdx_daily.p0_schema_revision')"
        ).fetchone()[0]:
            conn.execute((SQL_DIR / "006_p0.sql").read_text())
        if not conn.execute(
            "SELECT to_regclass('mdf_tdx_daily.p0_batch_publications')"
        ).fetchone()[0]:
            conn.execute((SQL_DIR / "007_p0_publication.sql").read_text())
        if not conn.execute(
            "SELECT to_regclass('mdf_tdx_daily.p0_visible_keys_idx')"
        ).fetchone()[0]:
            conn.execute((SQL_DIR / "008_p0_read_index.sql").read_text())

        if not conn.execute(
            "SELECT to_regclass('mdf_tdx_daily.roster_name_changes')"
        ).fetchone()[0]:
            conn.execute((SQL_DIR / "009_name_changes.sql").read_text())
        if not conn.execute(
            "SELECT to_regclass('mdf_tdx_daily.p0_trading_calendar')"
        ).fetchone()[0]:
            conn.execute((SQL_DIR / "010_trading_calendar.sql").read_text())
        if not conn.execute(
            "SELECT to_regclass('mdf_tdx_daily.p0_visible_batch_publications')"
        ).fetchone()[0]:
            install_publication_visibility(conn)


def visible_versions(scope, *, materialize_members=False):
    """Select the newest fact version whose batch was confirmed in PostgreSQL."""
    patterns = " OR ".join(
        f"(market={m} AND instrument ~ '^{pattern}$')"
        for m, pattern in PATTERNS.items()
    )
    # Selective queries retain the membership index; broad summaries evaluate
    # lifecycle dates once per member instead of once per historical bar.
    membership = "MATERIALIZED" if materialize_members else "NOT MATERIALIZED"
    return f"""WITH members AS {membership} (
        SELECT market,instrument,(evidence->>'listing_date')::date AS listing_date,
               (evidence->>'delist_date')::date AS delist_date
        FROM mdf_tdx_daily.p0_members WHERE snapshot_id=%(snapshot)s AND ({patterns})
    ), live AS NOT MATERIALIZED (
        SELECT market,instrument,trading_day,open,high,low,close,volume,amount,
            source_observed_at AS received_at,p.available_at,value_source AS source,
            b.batch_id
        FROM mdf_tdx_daily.bars_daily_current b
        JOIN mdf_tdx_daily.p0_visible_batch_publications p
            ON (p.source,p.batch_id)=(b.value_source,b.batch_id)
        WHERE {scope} AND p.available_at <= %(cutoff)s
    ), archived AS (
        SELECT market,instrument,trading_day,
            old_values[1] AS open,old_values[2] AS high,old_values[3] AS low,
            old_values[4] AS close,old_values[5] AS volume,old_values[6] AS amount,
            old_source_observed_at AS received_at,p.available_at,
            old_source AS source,old_batch_id AS batch_id,
            old_value_changed_at AS value_order
        FROM mdf_tdx_daily.bars_daily_corrections b
        JOIN mdf_tdx_daily.p0_visible_batch_publications p
            ON (p.source,p.batch_id)=(b.old_source,b.old_batch_id)
        WHERE {scope} AND p.available_at <= %(cutoff)s
        AND NOT EXISTS (SELECT 1
            FROM mdf_tdx_daily.p0_visible_batch_publications successor
            WHERE successor.source=b.source AND successor.batch_id=b.batch_id
              AND successor.available_at <= %(cutoff)s)
        AND NOT EXISTS (SELECT 1 FROM live l
            WHERE (l.market,l.instrument,l.trading_day)=
                  (b.market,b.instrument,b.trading_day))
    ), old_versions AS (
        SELECT DISTINCT ON (trading_day,market,instrument)
            market,instrument,trading_day,open,high,low,close,volume,amount,
            received_at,available_at,source,batch_id
        FROM archived
        ORDER BY trading_day,market,instrument,value_order DESC
    ), versions AS (SELECT * FROM live UNION ALL SELECT * FROM old_versions)"""


def member_scope(has_snapshot=True):
    patterns = " OR ".join(
        f"(b.market={m} AND b.instrument ~ '^{pattern}$')"
        for m, pattern in PATTERNS.items()
    )
    if not has_snapshot:
        return "(" + patterns + ")"
    return """EXISTS (
            SELECT 1 FROM members m
            WHERE m.market=b.market
              AND m.instrument=b.instrument
              AND (m.listing_date IS NULL OR b.trading_day >= m.listing_date)
              AND (m.delist_date IS NULL OR b.trading_day < m.delist_date))"""


def summary_statement():
    # Publication visibility is shared by all current bars in one source batch.
    # Reduce each member's eligible dates first, then check the cutoff once per
    # batch. Keep the source in the key. Corrections still resolve per day.
    # The sentinels follow bars_daily_current's enforced 1990..2100 domain.
    member_patterns = " OR ".join(
        f"(m.market={m} AND m.instrument ~ '^{pattern}$')"
        for m, pattern in PATTERNS.items()
    )
    return f"""WITH current_instruments AS MATERIALIZED (
 SELECT m.market,m.instrument,sum(g.rows)::bigint AS rows,min(g.first) AS first,
        max(g.last) AS last,min(p.available_at) AS first_available_at,
        max(g.last_received_at) AS last_received_at
 FROM mdf_tdx_daily.p0_members m
 CROSS JOIN LATERAL (
    SELECT b.value_source,b.batch_id,count(*) AS rows,min(b.trading_day) AS first,
           max(b.trading_day) AS last,max(b.source_observed_at) AS last_received_at
    FROM mdf_tdx_daily.bars_daily_current b
    WHERE b.market=m.market AND b.instrument=m.instrument
      AND b.trading_day>=COALESCE((m.evidence->>'listing_date')::date,DATE '1990-01-01')
      AND b.trading_day<COALESCE((m.evidence->>'delist_date')::date,DATE '2101-01-01')
    GROUP BY b.value_source,b.batch_id
 ) g
 JOIN mdf_tdx_daily.p0_visible_batch_publications p
   ON (p.source,p.batch_id)=(g.value_source,g.batch_id) AND p.available_at<=%(cutoff)s
 WHERE m.snapshot_id=%(snapshot)s AND ({member_patterns})
 GROUP BY m.market,m.instrument
), archived AS (
 SELECT DISTINCT ON (b.trading_day,b.market,b.instrument)
        b.market,b.instrument,b.trading_day,p.available_at,
        b.old_source_observed_at AS received_at
 FROM mdf_tdx_daily.bars_daily_corrections b
 JOIN mdf_tdx_daily.p0_visible_batch_publications p
   ON (p.source,p.batch_id)=(b.old_source,b.old_batch_id) AND p.available_at<=%(cutoff)s
 JOIN mdf_tdx_daily.p0_members m
   ON m.market=b.market AND m.instrument=b.instrument AND m.snapshot_id=%(snapshot)s
 WHERE ({member_patterns})
   AND b.trading_day>=COALESCE((m.evidence->>'listing_date')::date,DATE '1990-01-01')
   AND b.trading_day<COALESCE((m.evidence->>'delist_date')::date,DATE '2101-01-01')
   AND NOT EXISTS (SELECT 1 FROM mdf_tdx_daily.p0_visible_batch_publications successor
       WHERE successor.source=b.source AND successor.batch_id=b.batch_id
         AND successor.available_at<=%(cutoff)s)
   AND NOT EXISTS (SELECT 1 FROM mdf_tdx_daily.bars_daily_current c
       JOIN mdf_tdx_daily.p0_visible_batch_publications cp
         ON (cp.source,cp.batch_id)=(c.value_source,c.batch_id)
       WHERE (c.market,c.instrument,c.trading_day)=(b.market,b.instrument,b.trading_day)
         AND cp.available_at<=%(cutoff)s)
 ORDER BY b.trading_day,b.market,b.instrument,b.old_value_changed_at DESC
), contributions AS (
 SELECT * FROM current_instruments UNION ALL
 SELECT market,instrument,count(*) AS rows,min(trading_day),max(trading_day),
        min(available_at),max(received_at) FROM archived GROUP BY market,instrument
), instruments AS (
 SELECT market,instrument,sum(rows) AS rows,min(first) AS first,max(last) AS last,
        min(first_available_at) AS first_available_at,
        max(last_received_at) AS last_received_at
 FROM contributions GROUP BY market,instrument
)
SELECT market,sum(rows)::bigint AS rows,count(*) AS instruments,min(first) AS first,
       max(last) AS last,min(first_available_at) AS first_available_at,
       max(last_received_at) AS last_received_at
FROM instruments GROUP BY market ORDER BY market
"""


class PgStore:
    def __init__(self, connector=connect, *, calendar_schema=P0_SCHEMA):
        adopted = re.fullmatch(r"mdf_tdx_p0_test_([a-f0-9]{12})", calendar_schema)
        require(
            calendar_schema == P0_SCHEMA or adopted is not None,
            "tdx_live_calendar_namespace",
        )
        self.connector = connector
        self._calendar_table = f"{calendar_schema}.p0_trading_calendar"
        self._calendar_lock = (
            10_000_000 + 3 * int(adopted[1][:6], 16) if adopted else 721603
        )
        self._calendar_snapshot_fallback = adopted is None
        self.writers = threading.local()
        self._summary_lock = threading.Lock()
        self._summary_cache = None

    def on_connection(self, connection):
        """Keep local read helpers in the caller's snapshot without closing it."""
        reader = copy(self)
        reader.connector = lambda: nullcontext(connection)
        return reader

    def close_writer(self):
        connection = getattr(self.writers, "connection", None)
        if connection is not None:
            connection.close()
            self.writers.connection = None

    def publish_stock_status(self, **batch):
        """Advance exchange evidence and recheck only its weekly projections."""
        from market_data_foundation.storage.tdx_stock_status_ingest import (
            publish_stock_status,
        )

        return publish_stock_status(self, **batch)

    def refresh_derived_weeks(self, day=None):
        """Drain locally invalidated weeks after a daily or roster publication."""
        from market_data_foundation.storage.tdx_stock_weekly_derived import (
            StockWeeklyProjector,
        )

        return StockWeeklyProjector(self).drain(limit=20, priority_day=day)

    def write(self, batch):
        conn = getattr(self.writers, "connection", None)
        if conn is None or conn.closed:
            conn = self.writers.connection = self.connector()
        try:
            return self._write(conn, batch)
        except BaseException:
            # An uncertain transaction must be reconciled on a fresh connection.
            self.close_writer()
            raise

    def _write(self, conn, batch):
        require(
            conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE,
            "tdx_p0_publication_requires_idle_connection",
        )
        require_daily_write_ready(conn)
        result = write_batch(conn, batch, independent_instruments=True)
        # Facts must have committed before publishing. An exact retry either
        # publishes the already-committed facts or seals the existing version.
        with conn.transaction():
            evidence_key = self._register_publication(conn, batch)
        if evidence_key is not None:
            require(
                tdx_kline_visibility.seal(
                    conn, P0_SCHEMA, P0_COMMIT_FAMILY, evidence_key
                )
                is not None,
                "tdx_p0_commit_evidence_missing",
            )
        if result.replay:
            row = conn.execute(
                "SELECT sum(new_count),sum(unchanged_count),"
                "sum(changed_count),sum(blocked_count) "
                "FROM mdf_tdx_daily.source_refresh_batches "
                "WHERE source=%s AND batch_id=%s",
                (batch.source, batch.batch_id),
            ).fetchone()
            return Counts(*map(int, row), replay=True)
        return result

    def _register_publication(self, conn, batch):
        evidence_key = publication_evidence_key(batch)
        new = conn.execute(
            "INSERT INTO mdf_tdx_daily.p0_batch_publications "
            "(source,batch_id,available_at,commit_evidence_key) "
            "VALUES (%s,%s,statement_timestamp(),%s) "
            "ON CONFLICT DO NOTHING RETURNING commit_evidence_key",
            (batch.source, batch.batch_id, evidence_key),
        ).fetchone()
        if new is not None:
            tdx_kline_visibility.register(
                conn, P0_SCHEMA, P0_COMMIT_FAMILY, evidence_key
            )
            return evidence_key
        return conn.execute(
            "SELECT commit_evidence_key FROM mdf_tdx_daily.p0_batch_publications "
            "WHERE (source,batch_id)=(%s,%s)",
            (batch.source, batch.batch_id),
        ).fetchone()[0]

    def save_universe(self, snapshot):
        with self.connector() as conn, conn.transaction():
            existing = conn.execute(
                "SELECT 1 FROM mdf_tdx_daily.p0_universes WHERE snapshot_id=%s",
                (snapshot["snapshot_id"],),
            ).fetchone()
            if existing:
                return
            conn.execute(
                "INSERT INTO mdf_tdx_daily.p0_universes VALUES (%s,%s,%s,%s)",
                (
                    snapshot["snapshot_id"],
                    snapshot["observed_at"],
                    snapshot["available_at"],
                    Jsonb(snapshot["details"]),
                ),
            )
            with conn.cursor().copy(
                (
                    "COPY mdf_tdx_daily.p0_members (snapshot_id,market,instrument,nam"
                    "e,evidence) FROM STDIN"
                )
            ) as copy:
                for member in snapshot["members"]:
                    copy.write_row(
                        (
                            snapshot["snapshot_id"],
                            member["market"],
                            member["instrument"],
                            member["name"],
                            Jsonb(member["evidence"]),
                        )
                    )
            # Each publication introduces a new snapshot_id. Until statistics
            # know it, PostgreSQL can estimate one member and perform millions
            # of publication-index probes for a full local summary.
            conn.execute("ANALYZE mdf_tdx_daily.p0_members")

    def name_changes(self, day, cutoff, market):
        with self.connector() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT market,instrument,effective_date,old_name,new_name,source_url,"
                "raw_sha256 FROM mdf_tdx_daily.roster_name_changes "
                "WHERE effective_date <= %s AND available_at <= %s "
                "AND (%s::smallint IS NULL OR market=%s) ORDER BY effective_date DESC",
                (day, cutoff, market, market),
            )
            changes = {}
            for row in cur:
                changes.setdefault(
                    (row.pop("market"), row.pop("instrument")), []
                ).append(row)
            return changes

    def observed_names(self, day, cutoff, market):
        with self.connector() as conn:
            rows = conn.execute(
                "SELECT m.market,m.instrument,n.name,max(u.observed_at) "
                "FROM mdf_tdx_daily.p0_members m JOIN mdf_tdx_daily.p0_universes u "
                "USING(snapshot_id) CROSS JOIN LATERAL "
                "(VALUES (m.name),(m.evidence->>'directory_name')) n(name) "
                "WHERE n.name IS NOT NULL AND u.available_at <= %s "
                "AND (u.observed_at AT TIME ZONE 'Asia/Shanghai')::date <= %s "
                "AND (%s::smallint IS NULL OR m.market=%s) GROUP BY 1,2,3",
                (cutoff, day, market, market),
            )
            names = {}
            for exchange, instrument, name, observed in rows:
                names.setdefault((exchange, instrument), []).append((name, observed))
            return names

    def save_trading_calendar(self, year, holidays, evidence):
        """Publish an annual base and retain discovered exchange amendments."""
        if holidays is not None:
            holidays = sorted(holidays)
            require(
                evidence["source"] in CALENDAR_AUTHORITIES
                and evidence.get("schedulable", True) is True
                and date(year, 1, 1) in holidays
                and all(
                    day.year == year or (day.year == year - 1 and day.month == 12)
                    for day in holidays
                ),
                "tdx_calendar_publication_ineligible",
            )
        incoming = evidence.get("supplements", ())
        with self.connector() as conn, conn.transaction():
            conn.execute(
                f"SELECT pg_advisory_xact_lock({self._calendar_lock},%s)", (year,)
            )
            previous = conn.execute(
                "SELECT holidays,available_at,evidence "
                f"FROM {self._calendar_table} "
                "WHERE year=%s ORDER BY available_at DESC LIMIT 1",
                (year,),
            ).fetchone()
            old_evidence = previous[2] if previous else {}
            old_source = old_evidence.get("source")
            # Keep legacy third-party publications for audit and let an official
            # base supersede them.
            old_rank = CALENDAR_AUTHORITIES.get(
                old_source, 1 if old_source == "timor_holiday_api" else 4
            )
            if holidays is None and old_source not in CALENDAR_AUTHORITIES:
                return None, False
            if previous and (
                holidays is None or old_rank > CALENDAR_AUTHORITIES[evidence["source"]]
            ):
                if not incoming or old_source not in CALENDAR_AUTHORITIES:
                    return previous[1], False
                evidence = old_evidence
                base = old_evidence.get("annual_holidays")
                holidays = (
                    [date.fromisoformat(day) for day in base] if base else previous[0]
                )
            supplements = {n["url"]: n for n in old_evidence.get("supplements", ())}
            supplements.update((n["url"], n) for n in incoming)
            if supplements:
                annual = [day.isoformat() for day in holidays]
                effective, applied, affected = calendar_with_supplements(
                    year,
                    set(holidays),
                    evidence.get("holiday_windows", {}),
                    list(supplements.values()),
                )
                holidays = sorted(effective)
                evidence = dict(
                    evidence,
                    annual_holidays=annual,
                    supplements=[supplements[url] for url in sorted(supplements)],
                    applied_supplements=applied,
                    supplement_days={
                        day.isoformat(): day.weekday() < 5 and day not in effective
                        for day in sorted(affected)
                    },
                )
            if previous and (
                previous[0] == holidays
                and old_source == evidence["source"]
                and old_evidence.get("applied_supplements")
                == evidence.get("applied_supplements")
                and old_evidence.get("supplement_days")
                == evidence.get("supplement_days")
                and {
                    (n["url"], n["published_on"]): n["windows"]
                    for n in old_evidence.get("supplements", ())
                }
                == {
                    (n["url"], n["published_on"]): n["windows"]
                    for n in evidence.get("supplements", ())
                }
            ):
                return previous[1], False
            row = conn.execute(
                f"INSERT INTO {self._calendar_table} "
                "(year,holidays,evidence) "
                "VALUES (%s,%s,%s) RETURNING available_at",
                (year, holidays, Jsonb(evidence)),
            ).fetchone()
            return row[0], True

    def published_calendar_years(self, *, as_of):
        with self.connector() as conn:
            return [
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT year FROM {self._calendar_table} "
                    "WHERE available_at <= %s AND evidence->>'source' IN "
                    "('state_council_holiday_notice','sse_annual_notice') "
                    "ORDER BY year",
                    (as_of,),
                )
            ]

    def trading_calendar_publication(self, year, *, as_of):
        with self.connector() as conn:
            row = conn.execute(
                "SELECT holidays,available_at,evidence "
                f"FROM {self._calendar_table} "
                "WHERE year=%s AND available_at <= %s "
                "ORDER BY available_at DESC LIMIT 1",
                (year, as_of),
            ).fetchone()
        if row:
            return dict(
                year=year, holidays=row[0], available_at=row[1], evidence=row[2]
            )
        return None

    def trading_calendar(self, *, as_of, start, end):
        # Prefer independent publications, with the original snapshot evidence
        # for years that have not been published through the new path yet.
        try:
            with self.connector() as conn, conn.transaction():
                rows = conn.execute(
                    "SELECT DISTINCT ON (year) year,holidays,evidence "
                    f"FROM {self._calendar_table} WHERE "
                    "year BETWEEN %s AND %s AND available_at <= %s "
                    "AND (evidence->>'source') IS DISTINCT FROM 'timor_holiday_api' "
                    "ORDER BY year,available_at DESC",
                    (start.year, end.year + 1, as_of),
                ).fetchall()
        except UndefinedTable:
            rows = []
        days = {
            day: is_open
            for year, holidays, _ in rows
            if year <= end.year
            for day, is_open in year_sessions(year, set(holidays)).items()
            if start <= day <= end
        }
        exchange_authority = CALENDAR_AUTHORITIES["sse_annual_notice"]
        confirmed_years = {
            year
            for year, _, evidence in rows
            if CALENDAR_AUTHORITIES.get(evidence.get("source"), 4) >= exchange_authority
        }
        if self._calendar_snapshot_fallback and any(
            year not in confirmed_years for year in range(start.year, end.year + 1)
        ):
            days.update(
                (day, opened)
                for day, opened in self._legacy_trading_calendar(
                    as_of, start, end
                ).items()
                if day.year not in confirmed_years
            )
        for _, _, evidence in rows:
            for value, opened in evidence.get("supplement_days", {}).items():
                day = date.fromisoformat(value)
                if start <= day <= end:
                    days[day] = opened
        # An explicit New Year's closure can start in the preceding December.
        # Authority retention is scoped to the annual publication above; keep
        # this cross-year correction of the previous year's weekday projection.
        days.update(
            (day, False)
            for year, holidays, _ in rows
            for day in holidays
            if day.year < year and start <= day <= end
        )
        return days

    def _legacy_trading_calendar(self, as_of, start, end):
        with self.connector() as conn:
            row = conn.execute(
                "SELECT details->'calendar' FROM mdf_tdx_daily.p0_universes "
                "WHERE available_at <= %s AND "
                "jsonb_array_length(details->'calendar') > 0 AND "
                "(SELECT count(*)=3 AND bool_and(s->>'state'='COMPLETE') "
                "FROM jsonb_array_elements(details->'markets') s) "
                "ORDER BY (details->>'roster_kind'='exchange_lifecycle') "
                "DESC NULLS LAST, available_at DESC LIMIT 1",
                (as_of,),
            ).fetchone()
        return {
            day: opened
            for day, opened in unanimous_legacy_days(
                row[0] if row else [], as_of=as_of
            ).items()
            if start <= day <= end
        }

    def universe(
        self,
        snapshot_id=None,
        as_of=None,
        *,
        day=None,
        prefer_directory=False,
        with_members=True,
    ):
        # Only the base roster opts into dated directory selection. Daily
        # acquisition and coverage retain the qualified census-day selection.
        directory_day = (
            "CASE WHEN details->>'directory_refreshed_at' IS NOT NULL THEN "
            "((details->>'directory_refreshed_at')::timestamptz "
            "AT TIME ZONE 'Asia/Shanghai')::date "
            "WHEN details->>'valid_through' IS NULL AND "
            "details->>'roster_kind' IS DISTINCT FROM 'exchange_lifecycle' THEN "
            "(observed_at AT TIME ZONE 'Asia/Shanghai')::date END"
        )
        directory_order = (
            directory_day + " DESC NULLS LAST, " if prefer_directory else ""
        )
        directory_filter = (
            f"AND (%s::text IS NOT NULL OR {directory_day} IS NULL "
            f"OR {directory_day} <= %s::date) "
            if prefer_directory and day is not None
            else ""
        )
        day_value = day.isoformat() if day else None
        directory_params = (
            (snapshot_id, day_value) if prefer_directory and day is not None else ()
        )
        with self.connector() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                (
                    "SELECT * FROM mdf_tdx_daily.p0_universes WHERE available_at <= %"
                    "s AND (%s::text IS NULL OR snapshot_id=%s) "
                    "AND (%s::text IS NOT NULL OR "
                    "(SELECT count(*)=3 AND bool_and(s->>'state'='COMPLETE') "
                    "FROM jsonb_array_elements(details->'markets') s)) "
                    + directory_filter
                    + "ORDER BY "
                    + directory_order
                    + "(details->>'valid_through'=%s::text) DESC NULLS LAST, "
                    " (details->>'roster_kind'='exchange_lifecycle') "
                    "DESC NULLS LAST, "
                    "available_at DESC LIMIT 1"
                ),
                (
                    as_of or datetime.now(UTC),
                    snapshot_id,
                    snapshot_id,
                    snapshot_id,
                )
                + directory_params
                + (day_value,),
            )
            snapshot = cur.fetchone()
            if snapshot is None or not with_members:
                return snapshot
            cur.execute(
                (
                    "SELECT market,instrument,name,evidence FROM mdf_tdx_daily.p0_mem"
                    "bers WHERE snapshot_id=%s ORDER BY market,instrument"
                ),
                (snapshot["snapshot_id"],),
            )
            snapshot["members"] = cur.fetchall()
            return snapshot

    def query(
        self,
        *,
        start,
        end,
        market=None,
        instrument=None,
        as_of=None,
        offset=0,
        limit=100,
        order="asc",
        snapshot_id=None,
    ):
        require(
            type(start) is date
            and type(end) is date
            and date(1990, 1, 1) <= start <= end <= date(2100, 12, 31),
            "tdx_query_range",
        )
        require(
            market is None or type(market) is int and market in (0, 1, 2),
            "tdx_query_market",
        )
        require(
            instrument is None
            or market is not None
            and len(instrument) == 6
            and instrument.isascii()
            and instrument.isdigit(),
            "tdx_query_instrument",
        )
        require(
            type(offset) is int
            and 0 <= offset
            and type(limit) is int
            and 1 <= limit <= 10000,
            "tdx_query_page",
        )
        require(order in {"asc", "desc"}, "tdx_query_order")
        ordering = "trading_day DESC" if order == "desc" else "trading_day ASC"
        cutoff = as_of or datetime.now(UTC)
        require(cutoff.utcoffset() is not None, "tdx_query_cutoff")
        params = dict(
            start=start,
            end=end,
            market=market,
            instrument=instrument,
            cutoff=cutoff,
            offset=offset,
            limit=limit,
        )
        scope = (
            "trading_day BETWEEN %(start)s AND %(end)s AND (%(market)s::small"
            "int IS NULL OR market=%(market)s) AND (%(instrument)s::text IS N"
            "ULL OR instrument=%(instrument)s)"
        )
        snapshot = self.universe(
            snapshot_id=snapshot_id, as_of=cutoff, day=start if start == end else None
        )
        params["snapshot"] = (snapshot or {}).get("snapshot_id")
        scope += " AND " + member_scope(snapshot is not None)
        cte = visible_versions(scope)
        with (
            self.connector() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute(cte + " SELECT count(*) AS total FROM versions", params)
            total = cur.fetchone()["total"]
            cur.execute(
                cte
                + (
                    f" SELECT * FROM versions ORDER BY {ordering}, market, instrument"
                    " OFFSET %(offset)s LIMIT %(limit)s"
                ),
                params,
            )
            rows = cur.fetchall()
        return dict(
            rows=rows,
            total=total,
            offset=offset,
            limit=limit,
            next_offset=offset + len(rows) if offset + len(rows) < total else None,
            as_of=cutoff,
            price_basis="native_projection",
            units=dict(price="0.001 CNY", amount="0.001 CNY", volume="hand"),
            source_event_time=None,
            provider_requests=0,
            local_only=True,
            return_qualification="NOT_QUALIFIED",
            snapshot_id=(snapshot or {}).get("snapshot_id"),
            membership=(snapshot or {})
            .get("details", {})
            .get("historical_membership", "UNKNOWN_CURRENT_ROSTER_SURVIVOR_BIAS"),
        )

    def positive_daily_keys(self, day, *, as_of):
        """Read published positive bars without the still-unverified census filter."""
        with self.connector() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = conn.execute(
                visible_versions("trading_day=%(day)s")
                + " SELECT market,instrument FROM versions WHERE volume > 0",
                {"day": day, "cutoff": as_of, "snapshot": None},
            )
            return set(rows.fetchall())

    @staticmethod
    def _retained_suspensions(cur, params):
        statuses = cur.execute(
            """SELECT event AS evidence FROM mdf_tdx_daily.p0_universes u
            CROSS JOIN LATERAL jsonb_array_elements(CASE
              WHEN jsonb_typeof(u.details->'suspensions')='array'
              THEN u.details->'suspensions' ELSE '[]'::jsonb END) AS event
            WHERE u.available_at <= %(cutoff)s
              AND event->>'market' = %(market)s::text
              AND event->>'instrument' = %(instrument)s
              AND event->>'start' <= %(end)s::text
              AND event->>'end' >= %(start)s::text""",
            params,
        ).fetchall()
        return [row["evidence"] for row in statuses]

    def daily_history_coverage(self, *, market, instrument, start, end, as_of):
        """Read published stock dates without a census filter."""
        params = dict(
            market=market,
            instrument=instrument,
            start=start,
            end=end,
            cutoff=as_of,
            snapshot=None,
        )
        scope = (
            "market=%(market)s AND instrument=%(instrument)s "
            "AND trading_day BETWEEN %(start)s AND %(end)s"
        )
        with (
            self.connector() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            days = cur.execute(
                visible_versions(scope) + " SELECT trading_day FROM versions", params
            ).fetchall()
            return {row["trading_day"] for row in days}, self._retained_suspensions(
                cur, params
            )

    def weekly_daily_inputs(self, *, market, instrument, start, end, as_of):
        """Read visible day bars and retained no-trade evidence for one identity."""
        from market_data_foundation.historical.tdx_stock_exchange_status import (
            load_exchange_status,
        )
        from market_data_foundation.storage.tdx_stock_weekly_halts import (
            stock_retained_halts,
        )

        exchange = load_exchange_status(as_of)
        params = dict(
            market=market,
            instrument=instrument,
            start=start,
            end=end,
            cutoff=as_of,
            snapshot=None,
        )
        scope = (
            "market=%(market)s AND instrument=%(instrument)s "
            "AND trading_day BETWEEN %(start)s AND %(end)s"
        )
        with (
            self.connector() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            bars = cur.execute(
                visible_versions(scope)
                + " SELECT * FROM versions ORDER BY trading_day",
                params,
            ).fetchall()
            # Select the listing episode from a complete exchange directory.
            # Its date scopes signed halt evidence; lifecycle trimming still
            # requires its own proof. Daily acquisition keeps its original reader.
            lifecycle = cur.execute(
                """SELECT m.evidence->>'listing_date' AS listed,
                       CASE WHEN m.evidence->>'sha256' ~ '^[0-9a-f]{64}$'
                          OR m.evidence#>>'{listing_evidence,sha256}' ~ '^[0-9a-f]{64}$'
                       THEN m.evidence END AS evidence
                FROM mdf_tdx_daily.p0_members m
                JOIN mdf_tdx_daily.p0_universes u USING (snapshot_id)
                WHERE (m.market,m.instrument)=(%(market)s,%(instrument)s)
                  AND u.available_at <= %(cutoff)s
                  AND u.details->>'roster_kind'='exchange_lifecycle'
                  AND (SELECT count(*)=3 AND bool_and((s->>'state'='COMPLETE') IS TRUE)
                       FROM jsonb_array_elements(u.details->'markets') s)
                ORDER BY u.available_at DESC,u.snapshot_id DESC LIMIT 1""",
                params,
            ).fetchone()
            evidence = lifecycle["evidence"] if lifecycle else None
            calendar = self.on_connection(conn).trading_calendar(
                as_of=as_of, start=start, end=end
            )
            sessions = {day for day, opened in calendar.items() if opened}
            sessions.update(row["trading_day"] for row in bars)
            key = market, instrument
            suspensions = stock_retained_halts(
                cur,
                key,
                lifecycle.get("listed") if lifecycle else None,
                sorted(sessions),
                as_of,
            )
            if exchange is not None:
                suspensions.extend(exchange.suspensions(key, start, end))
            return dict(
                rows=bars,
                calendar=calendar,
                suspensions=suspensions,
                lifecycle=evidence,
                exchange=exchange,
            )

    def weekly_daily_instruments(self, *, market, search, as_of, offset, limit):
        """Page the published directory and find visible daily bounds per member."""
        snapshot = self.universe(as_of=as_of)
        members = [
            row
            for row in (snapshot or {}).get("members", ())
            if (market is None or row["market"] == market)
            and re.fullmatch(PATTERNS[row["market"]], row["instrument"])
            and search in ("sz", "sh", "bj")[row["market"]] + row["instrument"]
        ]
        page = members[offset : offset + limit]
        if page:
            with (
                self.connector() as conn,
                conn.transaction(),
                conn.cursor(row_factory=dict_row) as cur,
            ):
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                bounds = cur.execute(
                    """WITH page AS (
                        SELECT * FROM unnest(%(markets)s::smallint[],
                            %(instruments)s::text[]) AS key(market,instrument)
                    ) SELECT k.market,k.instrument,known.start,known."end"
                    FROM page AS k LEFT JOIN LATERAL (
                        SELECT min(trading_day) AS start,max(trading_day) AS "end"
                        FROM (
                          (SELECT b.trading_day FROM mdf_tdx_daily.bars_daily_current b
                           JOIN mdf_tdx_daily.p0_visible_batch_publications p
                             ON (p.source,p.batch_id)=(b.value_source,b.batch_id)
                           WHERE (b.market,b.instrument)=(k.market,k.instrument)
                             AND b.period='1d' AND b.basis='native_projection'
                             AND p.available_at<=%(cutoff)s
                           ORDER BY b.trading_day LIMIT 1)
                          UNION ALL
                          (SELECT b.trading_day FROM mdf_tdx_daily.bars_daily_current b
                           JOIN mdf_tdx_daily.p0_visible_batch_publications p
                             ON (p.source,p.batch_id)=(b.value_source,b.batch_id)
                           WHERE (b.market,b.instrument)=(k.market,k.instrument)
                             AND b.period='1d' AND b.basis='native_projection'
                             AND p.available_at<=%(cutoff)s
                           ORDER BY b.trading_day DESC LIMIT 1)
                          UNION ALL
                          SELECT b.trading_day
                          FROM mdf_tdx_daily.bars_daily_corrections b
                          JOIN mdf_tdx_daily.p0_visible_batch_publications p
                            ON (p.source,p.batch_id)=(b.old_source,b.old_batch_id)
                          WHERE (b.market,b.instrument)=(k.market,k.instrument)
                            AND b.period='1d' AND b.basis='native_projection'
                            AND p.available_at<=%(cutoff)s
                        ) AS days
                    ) AS known ON true""",
                    dict(
                        markets=[row["market"] for row in page],
                        instruments=[row["instrument"] for row in page],
                        cutoff=as_of,
                    ),
                ).fetchall()
            dates = {(row["market"], row["instrument"]): row for row in bounds}
        else:
            dates = {}
        return dict(
            total=len(members),
            rows=[
                {
                    **dates[(row["market"], row["instrument"])],
                    "name": row["name"],
                }
                for row in page
            ],
        )

    def market_trade_counts(self, *, as_of, start, end):
        """Aggregate published positive-volume cash-equity bars across markets."""
        scope = "trading_day BETWEEN %(start)s AND %(end)s AND " + member_scope(False)
        with self.connector() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = conn.execute(
                visible_versions(scope)
                + " SELECT trading_day,market,count(*) FROM versions WHERE volume > 0"
                " GROUP BY trading_day,market ORDER BY trading_day,market",
                {"start": start, "end": end, "cutoff": as_of, "snapshot": None},
            ).fetchall()
        counts = {}
        for day, market, instruments in rows:
            counts.setdefault(day, {})[{0: "sz", 1: "sh", 2: "bj"}[market]] = (
                instruments
            )
        return counts

    def has_data(self, as_of=None):
        cutoff = as_of or datetime.now(UTC)
        require(cutoff.utcoffset() is not None, "tdx_query_cutoff")
        snapshot = self.universe(as_of=cutoff)
        with self.connector() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return conn.execute(
                visible_versions(member_scope(snapshot is not None))
                + " SELECT EXISTS(SELECT 1 FROM versions)",
                {"cutoff": cutoff, "snapshot": (snapshot or {}).get("snapshot_id")},
            ).fetchone()[0]

    def summary(self, as_of=None):
        if as_of is not None:
            return self._summary(as_of)
        # Coalesce expensive default summaries in this existing request host.
        # Append-only publications and immutable roster identity invalidate the
        # result even when another process writes. Retain its actual as_of clock.
        with self._summary_lock:
            cutoff = datetime.now(UTC)
            snapshot = self.universe(as_of=cutoff)
            with self.connector() as conn:
                publications = conn.execute(
                    "SELECT count(*),max(available_at) "
                    "FROM mdf_tdx_daily.p0_visible_batch_publications "
                    "WHERE available_at<=%s",
                    (cutoff,),
                ).fetchone()
            key = (snapshot or {}).get("snapshot_id"), *publications
            if self._summary_cache and self._summary_cache[0] == key:
                return self._summary_cache[1]
            value = self._summary(cutoff, snapshot=snapshot)
            self._summary_cache = key, value
            return value

    def _summary(self, as_of, *, snapshot=None):
        cutoff = as_of or datetime.now(UTC)
        require(cutoff.utcoffset() is not None, "tdx_query_cutoff")
        snapshot = snapshot or self.universe(as_of=cutoff)
        with (
            self.connector() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute("SET LOCAL jit = off")
            cur.execute(
                (
                    summary_statement()
                    if snapshot is not None
                    else visible_versions(member_scope(False), materialize_members=True)
                    + """
                , instruments AS (
                SELECT market,instrument,count(*) AS rows,
                       min(trading_day) AS first,max(trading_day) AS last,
                       min(available_at) AS first_available_at,
                       max(received_at) AS last_received_at
                FROM versions GROUP BY market,instrument)
                SELECT market,sum(rows)::bigint AS rows,count(*) AS instruments,
                       min(first) AS first,max(last) AS last,
                       min(first_available_at) AS first_available_at,
                       max(last_received_at) AS last_received_at
                FROM instruments GROUP BY market ORDER BY market"""
                ),
                {"cutoff": cutoff, "snapshot": (snapshot or {}).get("snapshot_id")},
            )
            return dict(
                markets=cur.fetchall(),
                as_of=cutoff,
                provider_requests=0,
                price_basis="native_projection",
                snapshot_id=(snapshot or {}).get("snapshot_id"),
                historical_membership=(snapshot or {})
                .get("details", {})
                .get("historical_membership", "UNKNOWN_CURRENT_ROSTER_SURVIVOR_BIAS"),
                suspension_evidence=(snapshot or {})
                .get("details", {})
                .get("suspension_status", "NOT_BOUND"),
            )
