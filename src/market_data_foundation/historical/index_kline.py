"""Point-in-time reads of retained native day and week bars."""

import re
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.canonical.postgres import PostgresLedger
from market_data_foundation.historical.index_kline_store import Page, Store
from market_data_foundation.historical.index_relational_reader import (
    RelationalIndexCatalogReader,
)
from market_data_foundation.historical.tdx_derived_weekly_query import derived_weeks

SHANGHAI = ZoneInfo("Asia/Shanghai")
SID = re.compile(r"(?:index:[012]:[0-9]{6}|tdx-ex:[0-9]+:[0-9]+:[A-Za-z0-9]{1,9})")
FIRST = date(1990, 1, 1)
LAST = date(2100, 12, 31)


def monday(day):
    return day - timedelta(days=day.weekday())


def calendar_slots(calendar, start, end, period, cutoff):
    first, last = (
        (monday(start), monday(end) + timedelta(days=6))
        if period == "1w"
        else (start, end)
    )
    states = calendar(as_of=cutoff, start=max(first, FIRST), end=min(last, LAST))
    finished, ongoing, unknown = {}, [], []
    step = 7 if period == "1w" else 1
    for n in range(0, (last - first).days + 1, step):
        slot = first + timedelta(days=n)
        days = [slot + timedelta(days=i) for i in range(step)]
        if any(type(states.get(day)) is not bool for day in days):
            unknown.append(slot)
            continue
        sessions = [day for day in days if states[day]]
        if sessions:
            if datetime.combine(sessions[-1], time(15, 5), SHANGHAI) <= cutoff:
                finished[slot] = sessions
            else:
                ongoing.append(slot)
    return finished, ongoing, unknown


def missing_windows(slots, covered, state):
    windows = []
    window = None
    for slot in slots:
        if slot in covered:
            window = None
        elif window is None:
            window = dict(start=slot, end=slot, slots=1, state=state)
            windows.append(window)
        else:
            window["end"] = slot
            window["slots"] += 1
    return windows


def public_row(row):
    result = {
        field: row[field]
        for field in (
            "official_id",
            "security_id",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
            "available_at",
            "observed_at",
            "source_available_at",
            "identity_snapshot",
            "identity_verified_at",
            "units",
            "evidence_ref",
        )
    }
    result["raw_sha256"] = row["evidence_sha256"]
    result["version"] = row["source_version"]
    if row["period"] == "1w":
        result.update(
            date=row["week_end"],
            week_start=row["slot"],
            week_end=row["week_end"],
            source_date=row["source_date"],
            is_complete=row["is_complete"],
        )
        for key in ("source", "source_mode", "derived_coverage", "input_versions"):
            if key in row:
                result[key] = row[key]
    else:
        result["date"] = row["slot"]
    return result


@dataclass(frozen=True)
class Selection:
    cutoff: datetime
    snapshot: str | None
    coverage: str
    upper_at: datetime | None
    routes: list
    official_catalog: bool = False

    def pins(self):
        return dict(
            as_of=self.cutoff,
            snapshot_id=self.snapshot,
            coverage_snapshot_id=self.coverage,
        )

    def read_filters(self):
        return dict(
            cutoff=self.cutoff,
            upper=self.coverage,
            upper_at=self.upper_at,
            official_ids=[route["official_id"] for route in self.routes],
            security_ids=[route["security_id"] for route in self.routes],
            source_version=None,
            source_run=None,
        )


class IndexKline:
    def __init__(
        self,
        conn,
        store,
        head,
        calendar=None,
        *,
        weekly_projection=None,
        daily_derivation_enabled=False,
    ):
        self.conn = conn
        self.store = store
        self.head = head
        self.catalog = RelationalIndexCatalogReader(PostgresLedger(conn, store.schema))
        self.calendar = calendar.trading_calendar if calendar else self.read_calendar
        self.weekly_projection = weekly_projection
        self.daily_derivation_enabled = daily_derivation_enabled is True

    def has_data(self):
        return self.store.has_data(self.conn, self.head)

    def read_calendar(self, *, as_of, start, end):
        function = "mdf_calendar.days_at(date,date,timestamptz)"
        allowed = self.conn.execute(
            """SELECT has_schema_privilege(to_regnamespace('mdf_calendar'), 'USAGE')
                AND has_function_privilege(to_regprocedure(%s), 'EXECUTE')""",
            (function,),
        ).fetchone()
        if not allowed[0]:
            return {}
        return dict(
            self.conn.execute(
                "SELECT day,is_open FROM mdf_calendar.days_at(%s,%s,%s)",
                (start, end, as_of),
            ).fetchall()
        )

    def selection(self, period, identity, as_of, snapshot_id, upper):
        require(period in {"1d", "1w"}, "tdx_index_quote_period")
        require(
            all(
                value is None or 0 < len(value) <= 160
                for value in (identity, snapshot_id, upper)
            ),
            "tdx_index_quote_identity",
        )
        cutoff = as_of if as_of is not None else self.head
        instant(cutoff)
        require(cutoff <= self.head, "tdx_index_cutoff_in_future")
        self.store.ensure_ready(self.conn)
        reader = self.catalog
        latest = reader.select(cutoff, None, projection="summary")
        snapshot = (
            reader.select(cutoff, snapshot_id, projection="summary")
            if snapshot_id and (not latest or snapshot_id != latest["version_identity"])
            else latest
        )
        vid = snapshot["version_identity"] if snapshot else None
        if snapshot and vid != latest["version_identity"]:
            successor = reader.fetch(
                """SELECT min(e.available_at) bound
                FROM __SCHEMA__.index_eligible_snapshots(%s) e
                JOIN __SCHEMA__.index_snapshot s USING (version_identity)
                WHERE s.definition_identity='mdf.market.tdx.index.roster'
                AND (e.available_at,e.version_identity)>(%s,%s)""",
                (cutoff, snapshot["available_at"], vid),
            )[0]["bound"]
            cutoff = max(
                snapshot["available_at"], successor - timedelta(microseconds=1)
            )
        coverage = reader.coverage_context(cutoff, upper)
        args = dict(
            vid=vid,
            cutoff=cutoff,
            period=period,
            upper=coverage["coverage_snapshot_id"],
        )
        if snapshot and snapshot["has_official_series"]:
            routes = reader.fetch(
                """SELECT official_id,security_id FROM __SCHEMA__.index_resolved_routes(
                    %(vid)s,%(cutoff)s,%(upper)s)
                ORDER BY official_id,security_id""",
                args,
            )
            blocked = reader.revoked_periods(args)
            routes = [
                route
                for route in routes
                if (route["security_id"], period) not in blocked
            ]
        else:
            # Older standardized backfill is admitted only with a recorded
            # identity snapshot. Through historical cutoffs, no names are inferred.
            routes = self.store.execute(
                self.conn,
                """SELECT DISTINCT r.official_id,r.security_id
                FROM __SCHEMA__.index_kline_release r
                WHERE r.period=%(period)s AND r.available_at<=%(cutoff)s
                AND r.identity_snapshot IS NOT NULL
                AND r.security_id ~ '^index:[01]:[0-9]{6}$'""",
                args,
            )
        routes = self.admitted_identity(routes, identity, vid)
        return Selection(
            cutoff,
            vid,
            args["upper"],
            coverage["coverage_available_at"],
            routes,
            bool(snapshot and snapshot["has_official_series"]),
        )

    def admitted_identity(self, routes, identity, vid):
        if not identity:
            return routes
        if SID.fullmatch(identity):
            matched = [route for route in routes if route["security_id"] == identity]
            require(
                len({route["official_id"] for route in matched}) == 1,
                "tdx_index_quote_identity_unverified",
            )
            return matched
        if not any(route["official_id"] == identity for route in routes):
            if vid is not None:
                matches = self.catalog.fetch(
                    """SELECT official_id FROM __SCHEMA__.index_primary
                    WHERE version_identity=%s AND official_id=%s
                    UNION
                    SELECT official_id FROM __SCHEMA__.index_related_code
                    WHERE version_identity=%s AND relation_kind='source_official_ids'
                    AND code=%s""",
                    (vid, identity, vid, identity),
                )
                require(len(matches) == 1, "tdx_index_quote_identity_unverified")
                identity = matches[0]["official_id"]
            else:
                require(
                    re.fullmatch(
                        r"(?:series|index):[a-zA-Z0-9]+:[a-zA-Z0-9]+", identity
                    ),
                    "tdx_index_quote_identity_unverified",
                )
        return [route for route in routes if route["official_id"] == identity]

    def derived_weekly_inputs(self, identity, as_of, snapshot_id, upper):
        weekly = self.selection("1w", None, as_of, snapshot_id, upper)
        daily = self.selection(
            "1d", None, weekly.cutoff, weekly.snapshot, weekly.coverage
        )
        admitted = self.admitted_identity(
            weekly.routes + daily.routes, identity, weekly.snapshot
        )
        weekly = replace(
            weekly, routes=[route for route in weekly.routes if route in admitted]
        )
        daily = replace(
            daily, routes=[route for route in daily.routes if route in admitted]
        )
        return weekly, daily

    def derive_range(self, weekly, daily, *, exact, start, end, offset, limit):
        cutoff = weekly.cutoff

        def inputs(state, period, first=None, last=None):
            latest = first is None
            return dict(
                state.read_filters(),
                period=period,
                exact_sid=exact,
                latest=latest,
                start=first,
                end=last,
                offset=0,
                limit=1 if latest else (last - first).days + 1,
            )

        if start is None:
            starts = [
                page.last
                for page in (
                    self.store.read(self.conn, inputs(weekly, "1w")),
                    self.store.read(self.conn, inputs(daily, "1d")),
                )
                if page.last is not None
            ]
            if not starts:
                return Page([], 0, None, None, set(), set(), set(), set())
            start = end = max(starts)
        first_week, last_week = monday(start), monday(end)
        last_date = min(last_week + timedelta(days=6), LAST)
        retained = self.store.read(
            self.conn, inputs(weekly, "1w", first_week, last_week), slots=True
        )
        day_rows = self.store.read(
            self.conn, inputs(daily, "1d", max(first_week, FIRST), last_date)
        ).rows
        calendar = self.calendar(
            as_of=cutoff, start=max(first_week, FIRST), end=last_date
        )
        latest = {}
        for row in day_rows:
            week = monday(row["slot"])
            if week not in latest or row["slot"] > latest[week]["slot"]:
                latest[week] = row
        rows = {
            row["slot"]: dict(row, source_mode="native_retained")
            for row in retained.rows
        }
        for bar in derived_weeks(day_rows, calendar, cutoff, date_key="slot"):
            week = bar["week_start"]
            previous = rows.get(week)
            if previous and previous["is_complete"] is True and not bar["is_complete"]:
                continue
            day = latest[week]
            rows[week] = dict(
                bar,
                period="1w",
                slot=week,
                source_date=bar["source_trading_day"],
                official_id=day["official_id"],
                security_id=day["security_id"],
                units=day["units"],
                identity_snapshot=day["identity_snapshot"],
                identity_verified_at=day["identity_verified_at"],
                observed_at=None,
                source_available_at=None,
                evidence_ref=None,
                evidence_sha256=None,
                source_version=None,
            )
        ordered = [rows[key] for key in sorted(rows, reverse=True)]
        return Page(
            rows=ordered[offset : offset + limit],
            total=len(ordered),
            first=ordered[-1]["week_end"] if ordered else None,
            last=ordered[0]["week_end"] if ordered else None,
            held={week for week, row in rows.items() if row["is_complete"] is True},
            observed=set(rows),
            fresh=retained.fresh,
            empty=retained.empty,
        )

    def query(
        self,
        *,
        period,
        mode="range",
        identity=None,
        start=None,
        end=None,
        day=None,
        snapshot_id=None,
        as_of=None,
        upper=None,
        offset=0,
        limit=100,
        weekly_source="native",
    ):
        require(mode in {"range", "latest", "cross-section"}, "tdx_index_kline_mode")
        require(
            mode != "range" or (identity and start is not None and end is not None),
            "tdx_index_kline_range_identity",
        )
        require(
            (mode == "cross-section") == (day is not None)
            and (mode == "range" or start is None and end is None),
            "tdx_index_range",
        )
        if day is not None:
            start = end = day
        if start is not None:
            require(FIRST <= start <= end <= LAST, "tdx_index_range")
        require(0 <= offset <= 2147483647 and 1 <= limit <= 10000, "tdx_index_page")
        require(weekly_source in {"auto", "native"}, "tdx_index_weekly_source")
        derived = (
            period == "1w"
            and getattr(self, "daily_derivation_enabled", False) is True
            and identity is not None
            and mode != "cross-section"
            and weekly_source == "auto"
        )
        cross = (
            period == "1w"
            and mode == "cross-section"
            and weekly_source == "auto"
            and identity is None
            and limit <= 1000
        )
        projection_reader = getattr(self, "weekly_projection", None)
        bound = (
            cross
            and projection_reader is not None
            and projection_reader.tracking_bound("index")
        )
        exact = bool(identity and SID.fullmatch(identity))
        if derived:
            state, daily = self.derived_weekly_inputs(
                identity, as_of, snapshot_id, upper
            )
            page = self.derive_range(
                state,
                daily,
                exact=exact,
                start=start,
                end=end,
                offset=offset,
                limit=limit,
            )
        else:
            state = self.selection(period, identity, as_of, snapshot_id, upper)
            if bound:
                projection = projection_reader.read_at(
                    self.conn,
                    "index",
                    monday(day),
                    state.cutoff,
                    catalog_version=state.snapshot,
                    coverage_version=state.coverage,
                    offset=offset,
                    limit=limit,
                    require_tracking=True,
                )
                if projection:
                    rows = [
                        dict(
                            row,
                            date=row["week_end"],
                            source_date=row.get("source_trading_day"),
                            version=None,
                            raw_sha256=None,
                        )
                        for row in projection["rows"]
                    ]
                    return dict(
                        **state.pins(),
                        rows=rows,
                        total=projection["total"],
                        limit=limit,
                        offset=offset,
                        next_offset=projection["next_offset"],
                        period=period,
                        coverage_status="partial",
                        coverage_reason=projection["scope"]["state"],
                        coverage_start=None,
                        coverage_end=None,
                        missing_windows=[],
                        provider_requests=0,
                        provider_requests_complete=True,
                        source_mode="derived_daily",
                        projection_state="ready",
                        projection_version=projection["version"],
                        projection_published_at=projection["published_at"],
                        projection_source_cutoff=projection["source_cutoff"],
                        projection_scope=projection["scope"],
                    )
            args = dict(
                state.read_filters(),
                period=period,
                exact_sid=exact,
                latest=mode == "latest",
                start=monday(start) if period == "1w" and start else start,
                end=monday(end) if period == "1w" and end else end,
                offset=offset,
                limit=limit,
            )
            page = self.store.read(self.conn, args, slots=mode == "range")
        if mode == "range":
            coverage = self.range_coverage(period, start, end, state.cutoff, page)
        elif derived and page.last is not None:
            coverage = self.range_coverage(
                period, page.last, page.last, state.cutoff, page
            )
        else:
            coverage = dict(
                coverage_status="complete" if page.total else "empty",
                coverage_reason=None,
                coverage_start=page.first,
                coverage_end=page.last,
                missing_windows=[],
            )
        rows = [public_row(row) for row in page.rows]
        if period == "1w":
            for row in rows:
                row.setdefault("source_mode", "native_retained")
        return dict(
            **state.pins(),
            **coverage,
            rows=rows,
            total=page.total,
            limit=limit,
            offset=offset,
            next_offset=offset + limit if offset + limit < page.total else None,
            period=period,
            provider_requests=0,
            provider_requests_complete=True,
            **(
                dict(
                    projection_state="missing_or_stale" if bound else "unbound",
                    source_mode="native_retained",
                )
                if cross
                else {}
            ),
        )

    def range_coverage(self, period, start, end, cutoff, page):
        finished, ongoing, unknown = calendar_slots(
            self.calendar, start, end, period, cutoff
        )
        covered = page.held | (page.empty - page.observed)
        confirmed = [slot for slot in finished if slot in covered]
        gaps = missing_windows(finished, covered, "uncovered_slots")
        missing = (
            gaps
            + missing_windows(unknown, page.observed, "calendar_coverage_unknown")
            + missing_windows(ongoing, set(), "session_not_closed")
        )
        if unknown:
            reason = "calendar_coverage_unknown"
        elif ongoing:
            reason = "session_not_closed"
        elif gaps:
            reason = "uncovered_slots"
        else:
            reason = "verified_empty" if not page.total else None
        return dict(
            coverage_status=(
                "empty"
                if not page.total
                else "partial"
                if missing or unknown
                else "complete"
            ),
            coverage_reason=reason,
            coverage_start=finished[confirmed[0]][0] if confirmed else page.first,
            coverage_end=finished[confirmed[-1]][-1] if confirmed else page.last,
            missing_windows=sorted(missing, key=lambda window: window["start"]),
        )

    def instruments(self, *, as_of=None, snapshot_id=None, upper=None, period="1d"):
        state = self.selection(period, None, as_of, snapshot_id, upper)
        rows = self.store.instruments(
            self.conn,
            dict(
                state.read_filters(), period=period, start=None, end=None, latest=False
            ),
        )
        return dict(**state.pins(), rows=rows, period=period, provider_requests=0)


def index_kline_session(
    schema,
    *,
    connector=None,
    calendar=None,
    weekly_projection=None,
    daily_derivation_enabled=False,
):
    """Use the same local connection binding as the official index directory."""
    store = Store(schema)
    if connector is None:
        from market_data_foundation.storage.tdx_p0 import connect

        connector = connect

    @contextmanager
    def read():
        with connector() as connection:
            key = (schema + ":index-kline-publish",)
            with connection.transaction():
                connection.execute(
                    "SELECT pg_advisory_lock_shared(hashtextextended(%s,0))", key
                )
            released = False
            try:
                with connection.transaction():
                    connection.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                    )
                    # Capture the MVCC snapshot and time under the same publication
                    # lock as the existing native writer. Reads release it immediately.
                    now = PostgresLedger(connection, schema).server_now()
                    connection.execute(
                        "SELECT pg_advisory_unlock_shared(hashtextextended(%s,0))", key
                    )
                    released = True
                    yield IndexKline(
                        connection,
                        store,
                        now,
                        calendar,
                        weekly_projection=weekly_projection,
                        daily_derivation_enabled=daily_derivation_enabled,
                    )
            finally:
                if not released:
                    with connection.transaction():
                        connection.execute(
                            "SELECT pg_advisory_unlock_shared(hashtextextended(%s,0))",
                            key,
                        )

    return read
