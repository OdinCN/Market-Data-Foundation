"""Local stock weekly cross-sections derived from published daily versions."""

import json
from collections import defaultdict, deque
from datetime import UTC, date, datetime, timedelta
from threading import Lock
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.historical.tdx_stock_weekly_daily import (
    SESSION_END,
    confirmed_no_trade,
    stock_session_lifecycle,
)
from market_data_foundation.historical.tdx_weekly_aggregate import aggregate_week
from market_data_foundation.storage import tdx_kline_visibility
from market_data_foundation.storage.tdx_daily_pg import ARCHIVE_SOURCE, SQL_DIR
from market_data_foundation.storage.tdx_p0 import (
    P0_SCHEMA,
    member_scope,
    visible_versions,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
FAMILY = "stock-derived-weekly"
TRACKING_VERSION = "change-tracking-v1"
MIGRATION = SQL_DIR / "014_stock_derived_weekly.sql"
RELATION_QUERY = "SELECT to_regclass('mdf_tdx_daily.stock_derived_weekly_generation')"

# Compare all applicable batches, including corrections that committed while
# a worker was building this projection. Unknown clocks are never accepted.
_GENERATION = """
WITH sealed AS (
    SELECT max(available_at) AS available_at
    FROM mdf_tdx_daily.stock_weekly_daily_changes
    WHERE week_start=%(week)s AND available_at <= %(cutoff)s
), pending AS (
    SELECT max(COALESCE(p.available_at,%(cutoff)s::timestamptz)) AS available_at
    FROM mdf_tdx_daily.stock_weekly_daily_changes d
    JOIN mdf_tdx_daily.p0_batch_publications registered USING (source,batch_id)
    JOIN mdf_tdx_daily.p0_visible_batch_publications p USING (source,batch_id)
    WHERE d.week_start=%(week)s AND d.available_at IS NULL AND (
        p.available_at <= %(cutoff)s OR
        (p.available_at IS NULL AND registered.available_at <= %(cutoff)s)
    )
), latest_change AS MATERIALIZED (
    SELECT GREATEST(sealed.available_at,pending.available_at) AS available_at
    FROM sealed CROSS JOIN pending
), candidates AS NOT MATERIALIZED (
    SELECT g.*,mdf_tdx_daily.kline_visible_at(
        'stock-derived-weekly',g.version,NULL) AS published_at
    FROM mdf_tdx_daily.stock_derived_weekly_generation g CROSS JOIN latest_change c
    WHERE g.week_start=%(week)s AND {context}
      AND g.source_cutoff <= %(cutoff)s
      AND g.source_cutoff >= mdf_tdx_daily.kline_visible_at(
        'stock-derived-weekly','change-tracking-v1',NULL)
      AND (c.available_at IS NULL OR g.source_cutoff >= c.available_at)
)
SELECT version,scope,source_cutoff,published_at FROM candidates
WHERE published_at <= %(cutoff)s
ORDER BY source_cutoff DESC,published_at DESC,version DESC LIMIT 1
"""
CURRENT_GENERATION = _GENERATION.format(context="g.context_key=%(context)s")
ROSTER_REUSE_GENERATION = _GENERATION.format(
    context="g.scope - 'snapshot_id' = %(scope)s "
    "AND g.scope->>'snapshot_id' <> %(snapshot)s"
)


def install(conn):
    """Install a projection and its change trigger without modifying daily facts."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(721603,1)")
        owner, ready = conn.execute(
            """SELECT (SELECT pg_get_userbyid(nspowner)=current_user FROM pg_namespace
                       WHERE nspname='mdf_tdx_daily'),
                      current_setting('track_commit_timestamp')='on'
                      AND to_regclass('mdf_tdx_daily.p0_visible_batch_publications')
                          IS NOT NULL"""
        ).fetchone()
        require(owner and ready, "tdx_stock_derived_weekly_storage_precondition")
        conn.execute(MIGRATION.read_text())
    require(
        tdx_kline_visibility.seal(conn, P0_SCHEMA, FAMILY, TRACKING_VERSION)
        is not None,
        "tdx_stock_derived_weekly_tracking_commit_missing",
    )


def installed(conn):
    return conn.execute(RELATION_QUERY).fetchone()[0] is not None


def _scope_clock(week_start, cutoff):
    require(
        type(week_start) is date
        and week_start.weekday() == 0
        and date(1990, 1, 1) <= week_start <= date(2100, 12, 27),
        "tdx_week_start",
    )
    require(
        isinstance(cutoff, datetime) and cutoff.utcoffset() is not None,
        "tdx_weekly_cutoff",
    )


def _version(parts):
    payload = json.dumps(parts, separators=(",", ":"), sort_keys=True)
    return digest(payload.encode())


def _suspended_sessions(events, sessions, cutoff):
    return (
        frozenset(confirmed_no_trade(sessions, (), events, cutoff=cutoff))
        if events
        else frozenset()
    )


def _roster_inputs(snapshot, sessions, cutoff, exchange):
    """Compare lifecycle bounds, per-session eligibility and visible full-day halts."""
    suspensions = defaultdict(list)
    for event in snapshot["details"].get("suspensions", ()):
        suspensions[event["market"], event["instrument"]].append(event)
    inputs = {}
    for member in snapshot["members"]:
        key = member["market"], member["instrument"]
        if not a_share(*key):
            continue
        evidence = member["evidence"]
        eligibility = tuple(stock_session_lifecycle(day, evidence) for day in sessions)
        if key in inputs or "UNKNOWN" in eligibility:
            return None
        listed = evidence.get("listing_date")
        delisted = evidence.get("delist_date")
        exchange_end = (
            exchange.lifecycle(key, evidence).get("delist_date") if exchange else None
        )
        roster_events = suspensions.get(key)
        exchange_events = (
            exchange.suspensions(key, sessions[0], sessions[-1]) if exchange else ()
        )
        inputs[key] = (
            listed,
            delisted,
            eligibility,
            exchange_end,
            _suspended_sessions(roster_events, sessions, cutoff),
            _suspended_sessions(exchange_events, sessions, cutoff),
        )
    return inputs or None


def _replay_members(cur, snapshot):
    if "members" in snapshot:
        return snapshot
    # The proof and aggregation use only these lifecycle fields. Preserve
    # malformed evidence so the same eligibility checks still reject it.
    members = cur.execute(
        """SELECT market,instrument,
            CASE WHEN jsonb_typeof(evidence)='object' THEN jsonb_build_object(
                'listing_date', evidence->'listing_date',
                'delist_date', evidence->'delist_date',
                'valid_through', evidence->'valid_through'
            ) ELSE evidence END AS evidence
        FROM mdf_tdx_daily.p0_members WHERE snapshot_id=%s""",
        (snapshot["snapshot_id"],),
    ).fetchall()
    return dict(snapshot, members=members)


def _stock_rows(
    snapshot,
    rows,
    *,
    week_start,
    sessions,
    pending,
    cutoff,
    exchange=None,
    roster_inputs=None,
):
    by_symbol = defaultdict(list)
    for row in rows:
        by_symbol[row["market"], row["instrument"]].append(row)
    suspensions = defaultdict(list)
    for event in snapshot["details"].get("suspensions", ()):
        suspensions[event["market"], event["instrument"]].append(event)
    week_start_iso, week_end_iso = week_start.isoformat(), sessions[-1].isoformat()
    for member in snapshot["members"]:
        market, instrument = key = member["market"], member["instrument"]
        eligibility = None
        if roster_inputs is None:
            if not a_share(*key):
                continue
        else:
            prepared = roster_inputs.get(key)
            if prepared is None:
                continue
            _, delisted, eligibility, exchange_end, _, _ = prepared
        evidence = member.get("evidence")
        daily = by_symbol.get(key, ())
        events = suspensions.get(key, ())
        if exchange is not None:
            # Only an exchange endpoint that differs from the roster can
            # change eligibility. Positive daily activity can disprove it.
            if eligibility is None or delisted != exchange_end:
                adjusted = exchange.lifecycle(key, evidence, daily)
                if adjusted is not evidence:
                    evidence = adjusted
                    eligibility = None
            exchange_events = exchange.suspensions(key, sessions[0], sessions[-1])
            if exchange_events:
                events = (*events, *exchange_events)
        if eligibility is None:
            eligibility = (stock_session_lifecycle(day, evidence) for day in sessions)
        expected = []
        membership_verified = True
        for day, lifecycle in zip(sessions, eligibility, strict=True):
            if lifecycle in ("NOT_YET_LISTED", "DELISTED_OR_TERMINATED"):
                continue
            expected.append(day)
            membership_verified &= lifecycle == "ACTIVE"
        if not expected:
            continue
        no_trade = confirmed_no_trade(expected, daily, events, cutoff=cutoff)
        evaluated = aggregate_week(
            daily,
            expected,
            no_trade_sessions=no_trade,
            pending_sessions=pending.intersection(expected).difference(no_trade),
        )
        if pending and evaluated["is_complete"]:
            evaluated.update(state="WEEK_NOT_CLOSED", is_complete=False)
        aggregate = evaluated.pop("aggregate")
        yield dict(
            market=market,
            instrument=instrument,
            week_start=week_start_iso,
            week_end=week_end_iso,
            source_trading_day=evaluated["priced_sessions"][-1]
            if evaluated["priced_sessions"]
            else None,
            source="derived_weekly_projection",
            membership_verified=membership_verified,
            **evaluated,
            **(
                aggregate
                or dict.fromkeys(("open", "high", "low", "close", "volume", "amount"))
            ),
        )


class StockWeeklyProjector:
    def __init__(self, store):
        self.store = store
        self._verified_rosters = deque(maxlen=32)
        self._replay_lock = Lock()

    def _context(
        self, week_start, cutoff, snapshot_id, *, with_members, connection=None
    ):
        _scope_clock(week_start, cutoff)
        store = (
            self.store.on_connection(connection)
            if connection is not None
            else self.store
        )
        through = week_start + timedelta(days=6)
        calendar = store.trading_calendar(as_of=cutoff, start=week_start, end=through)
        if len(calendar) != 7 or not all(type(v) is bool for v in calendar.values()):
            return None
        sessions = tuple(sorted(day for day, is_open in calendar.items() if is_open))
        if not sessions:
            return None
        pending = {
            day
            for day in sessions
            if datetime.combine(day, SESSION_END, SHANGHAI) > cutoff
        }
        snapshot = store.universe(
            snapshot_id=snapshot_id,
            as_of=cutoff,
            day=sessions[-1],
            with_members=with_members,
        )
        if snapshot is None:
            return None
        scope = dict(
            sessions=[day.isoformat() for day in sessions],
            pending_sessions=sorted(day.isoformat() for day in pending),
            snapshot_id=snapshot["snapshot_id"],
            historical_membership=snapshot["details"].get(
                "historical_membership", "UNKNOWN_CURRENT_ROSTER_SURVIVOR_BIAS"
            ),
        )
        return scope, snapshot, sessions, pending

    @staticmethod
    def _generation(cur, *, week_start, cutoff, scope):
        return cur.execute(
            CURRENT_GENERATION,
            dict(week=week_start, context=_version([FAMILY, scope]), cutoff=cutoff),
        ).fetchone()

    def _selected_generation(
        self, conn, cur, week_start, cutoff, context, *, allow_roster_reuse, page=None
    ):
        exact = self._generation(
            cur, week_start=week_start, cutoff=cutoff, scope=context[0]
        )
        if exact is not None or not allow_roster_reuse:
            return exact

        scope, snapshot, sessions, pending = context
        snapshot_id = scope["snapshot_id"]
        candidate = cur.execute(
            ROSTER_REUSE_GENERATION,
            dict(
                week=week_start,
                cutoff=cutoff,
                snapshot=snapshot_id,
                scope=Jsonb(
                    {key: value for key, value in scope.items() if key != "snapshot_id"}
                ),
            ),
        ).fetchone()
        if candidate is None:
            return None

        try:
            exchange = load_exchange_status(cutoff)
        except ContractError:
            return None
        binding = exchange.sha256 if exchange else None
        proof = (candidate["version"], snapshot_id, cutoff, binding)
        # Both roster IDs and the generation are immutable. For fixed-as-of
        # pages, recheck freshness in SQL before reusing the same input proof.
        with self._replay_lock:
            if proof in self._verified_rosters:
                return candidate

        source_cutoff = candidate["source_cutoff"]
        published = self._context(
            week_start,
            source_cutoff,
            None,  # Only reuse a roster eligible for default selection at publication.
            with_members=False,
            connection=conn,
        )
        if published is None or published[0] != candidate["scope"]:
            return None
        original = _replay_members(cur, published[1])
        snapshot = _replay_members(cur, snapshot)

        try:
            old = _roster_inputs(
                original,
                sessions,
                source_cutoff,
                load_exchange_status(source_cutoff),
            )
            current = _roster_inputs(snapshot, sessions, cutoff, exchange)
        except AttributeError, KeyError, TypeError, ValueError, ContractError:
            return None
        if not old or not current or old.keys() != current.keys():
            return None

        # A generation can predate the consolidated exchange file. An added
        # confirmation is safe only if that session was already reported as
        # no-trade. Never discard a halt or change a listing interval.
        confirmed = {}
        for key, inputs in old.items():
            latest = current[key]
            if inputs[:-1] != latest[:-1] or not inputs[-1] <= latest[-1]:
                return None
            added = latest[-1] - inputs[-1]
            if added:
                confirmed[key] = {day.isoformat() for day in added}

        # Replay at the requested instant, using its actual roster and status.
        # Publication time, scope and version still belong to the original.
        replayed = self._replay_published_rows(
            cur,
            week_start,
            candidate["version"],
            (scope, snapshot, sessions, pending),
            cutoff,
            exchange,
            confirmed,
            current,
            page,
        )
        if replayed is None:
            return None
        with self._replay_lock:
            self._verified_rosters.append(proof)
        return (
            dict(candidate, replayed_page=replayed) if page is not None else candidate
        )

    def _replay_published_rows(
        self,
        cur,
        week_start,
        version,
        context,
        cutoff,
        exchange,
        confirmed,
        roster_inputs,
        page,
    ):
        _, snapshot, sessions, pending = context
        inputs = self._daily_inputs(cur, snapshot, sessions, cutoff, exchange)
        retained = {}
        retained_count = 0
        rows, total = [], 0
        market, offset, limit = page if page is not None else (None, 0, 0)
        order = " ORDER BY market,instrument" if page is not None else ""
        for row in cur.execute(
            "SELECT market,instrument,result "
            "FROM mdf_tdx_daily.stock_derived_weekly_bar WHERE version=%s" + order,
            (version,),
        ):
            key, result = (row["market"], row["instrument"]), row["result"]
            retained[key] = result
            retained_count += 1
            if page is not None and market in (None, key[0]):
                if offset <= total < offset + limit:
                    rows.append(result)
                total += 1

        matches = retained_count == len(retained)
        for expected in _stock_rows(
            snapshot,
            inputs,
            week_start=week_start,
            sessions=sessions,
            pending=pending,
            cutoff=cutoff,
            exchange=exchange,
            roster_inputs=roster_inputs,
        ):
            key = expected["market"], expected["instrument"]
            if retained.pop(key, None) != expected:
                matches = False
            days = confirmed.pop(key, None)
            if days is not None and not days.issubset(expected["no_trade_sessions"]):
                matches = False
        if matches and not retained and not confirmed:
            return rows, total

    def read(
        self, week_start, cutoff, *, market=None, offset=0, limit=100, snapshot_id=None
    ):
        """Return a matching, complete projection revision or a missing/stale result."""
        require(
            market is None or type(market) is int and market in (0, 1, 2),
            "tdx_weekly_market",
        )
        require(
            type(offset) is int
            and offset >= 0
            and type(limit) is int
            and 1 <= limit <= 1000,
            "tdx_weekly_page",
        )
        with self.store.connector() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if not installed(conn):
                return None
            context = self._context(
                week_start, cutoff, snapshot_id, with_members=False, connection=conn
            )
            if context is None:
                return None
            with conn.cursor(row_factory=dict_row) as cur:
                result = self._selected_generation(
                    conn,
                    cur,
                    week_start,
                    cutoff,
                    context,
                    allow_roster_reuse=snapshot_id is None,
                    # Preserve PostgreSQL's bigint OFFSET handling for oversized input.
                    page=(market, offset, limit) if offset <= 2**63 - 1 else None,
                )
                if result is None:
                    return None
                if "replayed_page" in result:
                    rows, total = result["replayed_page"]
                else:
                    params = dict(
                        version=result["version"],
                        market=market,
                        offset=offset,
                        limit=limit,
                    )
                    source = """FROM mdf_tdx_daily.stock_derived_weekly_bar
                        WHERE version=%(version)s
                          AND (%(market)s::smallint IS NULL OR market=%(market)s)
                    """
                    total = cur.execute(
                        "SELECT count(*) AS total " + source, params
                    ).fetchone()["total"]
                    rows = [
                        row["result"]
                        for row in cur.execute(
                            "SELECT result " + source + " ORDER BY market,instrument"
                            " OFFSET %(offset)s LIMIT %(limit)s",
                            params,
                        ).fetchall()
                    ]
        return dict(
            rows=rows,
            total=total,
            scope=result["scope"],
            version=result["version"],
            source_cutoff=result["source_cutoff"],
            published_at=result["published_at"],
            offset=offset,
            limit=limit,
            next_offset=offset + len(rows) if offset + len(rows) < total else None,
            provider_requests=0,
        )

    def refresh(
        self,
        week_start,
        *,
        source_cutoff=None,
        snapshot_id=None,
        rebuild_for_status=False,
    ):
        """Allow explicit rebuilds of weeks affected by a status correction."""
        require(type(rebuild_for_status) is bool, "tdx_stock_status_rebuild")
        with self.store.connector() as conn:
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                # The cutoff must precede the first MVCC snapshot. A clock read
                # after waiting for the builder lock could include a daily COMMIT
                # that this transaction's snapshot cannot see.
                now = cur.execute("SELECT transaction_timestamp() AS now").fetchone()[
                    "now"
                ]
                cutoff = (source_cutoff or now).astimezone(UTC)
                _scope_clock(week_start, cutoff)
                # This lock only serializes projected weeks, never daily writers.
                cur.execute("SET LOCAL lock_timeout='5s'")
                cur.execute(
                    "SELECT pg_advisory_xact_lock(721606,%s)", (week_start.toordinal(),)
                )
                require(cutoff <= now, "tdx_stock_derived_weekly_future_cutoff")
                floor = cur.execute(
                    "SELECT mdf_tdx_daily.kline_visible_at(%s,%s,NULL) AS floor",
                    (FAMILY, TRACKING_VERSION),
                ).fetchone()["floor"]
                require(
                    floor is not None and cutoff >= floor,
                    "tdx_stock_derived_weekly_before_change_tracking",
                )
                context = self._context(
                    week_start,
                    cutoff,
                    snapshot_id,
                    with_members=True,
                    connection=conn,
                )
                if context is None:
                    return None
                scope, snapshot, sessions, pending = context
                if rebuild_for_status:
                    status = load_exchange_status(cutoff)
                    require(
                        status is not None and status.published_at <= cutoff,
                        "tdx_stock_status_unpublished",
                    )
                    cached = None
                else:
                    cached = self._selected_generation(
                        conn,
                        cur,
                        week_start,
                        cutoff,
                        context,
                        allow_roster_reuse=snapshot_id is None,
                    )
                if cached is not None:
                    name, cutoff, scope = (
                        cached["version"],
                        cached["source_cutoff"],
                        cached["scope"],
                    )
                else:
                    name = self._publish(
                        conn,
                        cur,
                        week_start,
                        cutoff,
                        scope,
                        snapshot,
                        sessions,
                        pending,
                    )
            evidence = tdx_kline_visibility.seal(conn, P0_SCHEMA, FAMILY, name)
            require(
                evidence is not None, "tdx_stock_derived_weekly_commit_evidence_missing"
            )
        return dict(
            version=name, source_cutoff=cutoff, published_at=evidence[0], scope=scope
        )

    def _publish(
        self, conn, cur, week_start, cutoff, scope, snapshot, sessions, pending
    ):
        exchange = load_exchange_status(cutoff)
        name = _version([FAMILY, week_start.isoformat(), scope, cutoff.isoformat()])
        inserted = cur.execute(
            """INSERT INTO mdf_tdx_daily.stock_derived_weekly_generation
               (version,week_start,source_cutoff,context_key,scope)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT (version) DO NOTHING
               RETURNING version""",
            (name, week_start, cutoff, _version([FAMILY, scope]), Jsonb(scope)),
        ).fetchone()
        if inserted is None:
            return name
        inputs = self._daily_inputs(cur, snapshot, sessions, cutoff, exchange)
        results = _stock_rows(
            snapshot,
            inputs,
            week_start=week_start,
            sessions=sessions,
            pending=pending,
            cutoff=cutoff,
            exchange=exchange,
        )
        with cur.copy("""COPY mdf_tdx_daily.stock_derived_weekly_bar
                     (version,market,instrument,result) FROM STDIN""") as copy:
            for row in results:
                copy.write_row((name, row["market"], row["instrument"], Jsonb(row)))
        tdx_kline_visibility.register(conn, P0_SCHEMA, FAMILY, name)
        return name

    @staticmethod
    def _daily_inputs(cur, snapshot, sessions, cutoff, exchange):
        bounded = "trading_day BETWEEN %(start)s AND %(end)s AND " + (
            "EXISTS (SELECT 1 FROM members m WHERE (m.market,m.instrument)="
            "(b.market,b.instrument))"
            if exchange is not None and exchange.has_delistings
            else member_scope()
        )
        return cur.execute(
            visible_versions(bounded, materialize_members=True)
            + " SELECT market,instrument,trading_day,open,high,low,close,volume,amount"
            " FROM versions",
            dict(
                start=sessions[0],
                end=sessions[-1],
                cutoff=cutoff,
                snapshot=snapshot["snapshot_id"],
            ),
        ).fetchall()

    def drain(self, *, limit=4):
        """Refresh weeks with stale daily inputs, roster, or calendar context."""
        require(type(limit) is int and 1 <= limit <= 20, "tdx_weekly_refresh_limit")
        pending = []
        with (
            self.store.connector() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            # Keep the clock, candidate weeks, and their validity in one snapshot.
            cutoff = cur.execute("SELECT transaction_timestamp() AS now").fetchone()[
                "now"
            ]
            if not installed(conn):
                return []
            floor = cur.execute(
                "SELECT mdf_tdx_daily.kline_visible_at(%s,%s,NULL) AS floor",
                (FAMILY, TRACKING_VERSION),
            ).fetchone()["floor"]
            if floor is None or cutoff < floor:
                return []
            # Archive fills invalidate published weeks. Only ordinary changes
            # can schedule a first generation without an explicit refresh.
            weeks = cur.execute(
                """SELECT week_start FROM mdf_tdx_daily.stock_weekly_daily_changes
                WHERE source <> %(archive)s AND available_at <= %(cutoff)s
                UNION
                SELECT d.week_start FROM mdf_tdx_daily.stock_weekly_daily_changes d
                JOIN mdf_tdx_daily.p0_visible_batch_publications p
                  USING (source,batch_id)
                WHERE d.source <> %(archive)s AND d.available_at IS NULL
                  AND p.available_at <= %(cutoff)s
                UNION
                SELECT week_start FROM mdf_tdx_daily.stock_derived_weekly_generation
                WHERE source_cutoff <= %(cutoff)s
                  AND mdf_tdx_daily.kline_visible_at(
                    'stock-derived-weekly',version,NULL) <= %(cutoff)s
                ORDER BY week_start DESC""",
                dict(cutoff=cutoff, archive=ARCHIVE_SOURCE),
            ).fetchall()
            for row in weeks:
                week = row["week_start"]
                context = self._context(
                    week, cutoff, None, with_members=False, connection=conn
                )
                if (
                    context is not None
                    and self._selected_generation(
                        conn, cur, week, cutoff, context, allow_roster_reuse=True
                    )
                    is None
                ):
                    pending.append(week)

        # Recheck on the writer's own snapshot after releasing the inspection one.
        rebuilt = []
        for week in pending:
            projection = self.refresh(week)
            if projection is not None:
                rebuilt.append(dict(week_start=week.isoformat(), projection=projection))
                if len(rebuilt) == limit:
                    break
        return rebuilt
