"""Local stock weekly cross-sections derived from published daily versions."""

import json
from collections import defaultdict, deque
from contextlib import contextmanager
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
from market_data_foundation.storage import (
    tdx_kline_visibility,
)
from market_data_foundation.storage import (
    tdx_stock_weekly_basis as basis,
)
from market_data_foundation.storage import (
    tdx_stock_weekly_proof as proof,
)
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
SELECT version,scope - '_exchange' AS scope,scope->'_exchange' AS exchange_binding,
    source_cutoff,published_at,
    (SELECT encode(sha256(convert_to(COALESCE(string_agg(
       d.xmin::text || ':' || d.ctid::text, ',' ORDER BY d.ctid),''),'UTF8')),'hex')
     FROM mdf_tdx_daily.stock_weekly_daily_changes d
     WHERE d.week_start=%(week)s AND
       (d.available_at IS NULL OR d.available_at<=%(cutoff)s)) AS daily_key
FROM candidates
WHERE published_at <= %(cutoff)s
ORDER BY source_cutoff DESC,published_at DESC,version DESC LIMIT 1
"""
CURRENT_GENERATION = _GENERATION.format(context="g.context_key=%(context)s")
ROSTER_REUSE_GENERATION = _GENERATION.format(
    context="g.scope - '_exchange' - 'snapshot_id' = %(scope)s "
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


def _bar_key(row):
    return row["market"], row["instrument"], row["trading_day"]


def _suspended_sessions(events, sessions, cutoff):
    return (
        frozenset(confirmed_no_trade(sessions, (), events, cutoff=cutoff))
        if events
        else frozenset()
    )


def _roster_inputs(snapshot, sessions, cutoff, exchange, *, pending=frozenset()):
    """An unobserved future day is not a gap in the elapsed membership record."""
    if len(pending) == len(sessions):
        return None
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
        # Keep every state (including UNKNOWN) in the proof. Never extend
        # valid_through or promote a pending session to confirmed membership.
        if key in inputs or (
            "UNKNOWN" in eligibility
            and any(
                state == "UNKNOWN" and day not in pending
                for day, state in zip(sessions, eligibility, strict=True)
            )
        ):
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
    with_proof=False,
):
    """Keep the public membership flag distinct from elapsed-day proof."""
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
        elapsed_verified = True
        for day, lifecycle in zip(sessions, eligibility, strict=True):
            if lifecycle in ("NOT_YET_LISTED", "DELISTED_OR_TERMINATED"):
                continue
            expected.append(day)
            membership_verified &= lifecycle == "ACTIVE"
            if day not in pending:
                elapsed_verified &= lifecycle == "ACTIVE"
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
        row = dict(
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
        if with_proof:
            # A missing source bar is different from a malformed one. Never
            # certify an unknown elapsed membership, price or priced turnover.
            missing = row["missing_sessions"]
            valid_inputs = elapsed_verified and (
                not row["priced_sessions"]
                or (row["amount"] is not None and row["volume"] is not None)
            )
            if missing and any(str(r["trading_day"]) in missing for r in daily):
                valid_inputs = False
            yield row, valid_inputs
        else:
            yield row


def _proof_snapshot(cur, snapshot, sessions, cutoff, memo, history):
    from market_data_foundation.storage.tdx_stock_weekly_halts import (
        with_retained_halts,
    )

    # A drain may inspect many weeks using the same immutable roster in one
    # REPEATABLE READ transaction. Do not cache the as-of event resolution.
    key = snapshot["snapshot_id"]
    if key not in memo:
        if len(memo) >= 8:
            memo.pop(next(iter(memo)))
        memo[key] = _replay_members(cur, snapshot)["members"]
    return with_retained_halts(
        cur, dict(snapshot, members=memo[key]), sessions, cutoff, history=history
    )


def _week_members(inputs, sessions):
    """Keep the listing episode and membership actually applicable this week."""
    if not inputs:
        return None
    last = sessions[-1].isoformat()
    members = {}
    for key, (listed, end, states, exchange_end, roster, status) in inputs.items():
        if listed and end and end <= listed:
            return None
        # A pending listing with an uncertain endpoint still contributes
        # to the unfinished projection. Do not discard that member.
        if "ACTIVE" not in states and "UNKNOWN" not in states:
            # No bar can result from a later listing or an earlier termination.
            # An exchange revision that could reopen the episode needs a rebuild.
            if (
                exchange_end != end
                and exchange_end
                and "DELISTED_OR_TERMINATED" in states
            ):
                return None
            continue
        # Compare sessions rather than the raw future end of an active listing.
        # Keep the independent cutoff: activity can disprove an exchange date.
        applicable_end = exchange_end if exchange_end and exchange_end <= last else None
        members[key] = listed, states, applicable_end, roster, status
    return members or None


def _week_proof(old, current, sessions):
    previous = _week_members(old, sessions)
    selected = _week_members(current, sessions)
    if not previous or not selected or previous.keys() != selected.keys():
        return None
    confirmed = {}
    for key, (listed, states, end, roster, status) in previous.items():
        new_listed, new_states, new_end, new_roster, new_status = selected[key]
        if (listed, states, end) != (new_listed, new_states, new_end):
            return None
        former, visible = roster | status, new_roster | new_status
        # Later independent exchange confirmation is allowed only if the
        # retained result already recorded these days as no-trade (checked below).
        if not former <= visible or not new_roster <= former:
            return None
        if visible:
            confirmed[key] = {
                day.isoformat()
                for day, state in zip(sessions, states, strict=True)
                if state == "ACTIVE" and day in visible
            }
    return confirmed


def _same_halts(cur, snapshot, sessions, source, cutoff, memo, *, pinned=False):
    """A week-ending roster can still win selection after a later correction."""
    if not snapshot.get("details"):
        return True  # No roster events or retained exchange directories.
    history = None
    members = memo.setdefault("members", {})
    if snapshot["details"].get("roster_kind") == "exchange_lifecycle":
        from market_data_foundation.storage.tdx_stock_weekly_halts import (
            visible_halt_history,
        )

        if "history" not in memo:
            memo["history"] = visible_halt_history(cur, cutoff)
        history = memo["history"]
        if not any(
            row["through_day"] >= sessions[0].isoformat()
            and row["event"]["start"] <= sessions[-1].isoformat()
            and (
                row["available_at"] > source
                or datetime.fromisoformat(row["event"]["available_at"]) > source
            )
            for row in history.rows
        ):
            return True

    def facts(at, history=history):
        data = snapshot
        if history:
            if "members" in snapshot or snapshot["snapshot_id"] in members:
                data = _proof_snapshot(cur, snapshot, sessions, at, members, history)
            else:
                from market_data_foundation.storage.tdx_stock_weekly_halts import (
                    halt_listings,
                    with_retained_halts,
                )

                data = with_retained_halts(
                    cur,
                    snapshot,
                    sessions,
                    at,
                    history=history,
                    listings=halt_listings(cur, snapshot, history, memo),
                )
        return {
            (event["market"], event["instrument"], day)
            for event in data["details"].get("suspensions", [])
            for day in _suspended_sessions([event], sessions, at)
        }

    original, visible = facts(source), facts(cutoff)
    if pinned and history and original < visible:
        # An explicit roster freezes its directory, not a withdrawn halt.
        # Ignore only additions from other directories published later.
        prior = history._replace(
            rows=tuple(
                row
                for row in history.rows
                if row["available_at"] <= source
                or row["snapshot_id"] == snapshot["snapshot_id"]
            )
        )
        return original == facts(cutoff, prior)
    return original == visible


class StockWeeklyProjector:
    def __init__(self, store):
        self.store = store
        self._verified_rosters = deque(maxlen=128)
        self._replay_lock = Lock()
        self._read_inputs = proof.ReadInputs()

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

    def _same_revised_week(self, cur, exact, binding, context, cutoff, memo):
        """A status edit need not change this generation's actual sessions.

        Only relax a raw status-key miss on a verified same-roster prefix.
        The caller checks the daily frontier, retained halts and original
        publisher proofs as before. Never transfer this result to another week.
        """
        scope, snapshot, sessions, _ = context
        if not binding.roster or not binding.facts or exact["scope"] != scope:
            return False
        source = exact["source_cutoff"]
        current = load_exchange_status(cutoff)
        revised = current and current.revised_week(source, sessions)
        if not revised:
            return False
        previous, changed = revised
        if (
            previous.sha256 != binding.sha256
            or previous.published_at > source
            or (binding.next and datetime.fromisoformat(binding.next) <= cutoff)
        ):
            return False
        snapshot = _proof_snapshot(
            cur,
            snapshot,
            sessions,
            source,
            memo.setdefault("members", {}),
            memo.get("history"),
        )
        if binding != proof.PublishedStatus.bind(
            snapshot, scope, previous, sessions, source
        ):
            return False

        # Keep the builder's input predicate. When the first or last
        # delisting changes that predicate, both input sets must agree.
        rows = self._daily_inputs(cur, snapshot, sessions, cutoff, current, changed)
        if previous.has_delistings != current.has_delistings:
            prior_rows = self._daily_inputs(
                cur, snapshot, sessions, cutoff, previous, changed
            )
            if sorted(rows, key=_bar_key) != sorted(prior_rows, key=_bar_key):
                return False
        daily = defaultdict(list)
        for row in rows:
            key = row["market"], row["instrument"]
            if key in changed:
                daily[key].append(row)
        for member in snapshot["members"]:
            key = member["market"], member["instrument"]
            if key not in changed:
                continue
            bars = daily[key]
            dates = {row["trading_day"] for row in bars}
            if (
                len(dates) != len(bars)
                or not dates.issubset(sessions)
                or any(
                    row[field] is None or row[field] < 0
                    for row in bars
                    for field in ("volume", "amount")
                )
            ):
                return False
            # lifecycle resolves the listing episode and vetoes an endpoint
            # on either positive volume or positive turnover.
            old = previous.lifecycle(key, member["evidence"], bars)
            new = current.lifecycle(key, member["evidence"], bars)
            active = []
            for day in sessions:
                state = stock_session_lifecycle(day, old)
                now = stock_session_lifecycle(day, new)
                if "UNKNOWN" in (state, now):
                    return False
                if state != now:
                    memo["status_change"] = True
                    return False
                if state == "ACTIVE":
                    active.append(day)
            retained = [
                event
                for event in snapshot["details"].get("suspensions", ())
                if (event["market"], event["instrument"]) == key
            ]
            no_trade = [
                confirmed_no_trade(
                    active,
                    bars,
                    retained + status.suspensions(key, sessions[0], sessions[-1]),
                    cutoff=clock,
                )
                for status, clock in ((previous, source), (current, cutoff))
            ]
            if no_trade[0] != no_trade[1]:
                memo["status_change"] = True
                return False
            changed.remove(key)
        return not changed

    def _selected_generation(
        self,
        conn,
        cur,
        week_start,
        cutoff,
        context,
        *,
        allow_roster_reuse,
        page=None,
        memo=None,
        read_inputs=None,
    ):
        exact = self._generation(
            cur, week_start=week_start, cutoff=cutoff, scope=context[0]
        )
        if exact is None and not allow_roster_reuse:
            return None

        scope, snapshot, sessions, pending = context
        inspection = memo if memo is not None else read_inputs or {}
        if exact is not None:
            if not sessions:
                return exact
            try:
                issued = (
                    basis.receipt(cur, exact["version"], inspection)
                    if pending and allow_roster_reuse
                    else None
                )
                if issued is False:
                    inspection["unbound_gap"] = True
                    return None
                binding = exact.get("exchange_binding")
                if not _same_halts(
                    cur,
                    snapshot,
                    sessions,
                    exact["source_cutoff"],
                    cutoff,
                    inspection,
                    pinned=not allow_roster_reuse,
                ):
                    return None
                if binding:
                    exchange = proof.PublishedStatus(**binding)
                    try:
                        if not exchange.current(
                            sessions, cutoff
                        ) and not self._same_revised_week(
                            cur, exact, exchange, context, cutoff, inspection
                        ):
                            return None
                    except ContractError:
                        # A *different*, unverified binding is not a correction.
                        inspection["unbound_gap"] = True
                        return None
                elif not proof.proof_namespace(cur, inspection):
                    # Legacy exact match with no publisher or comparison store.
                    return exact
                else:
                    # Pre-binding generations retain their exact read contract.
                    # Don't infer a new origin from a replacement publication.
                    try:
                        exchange = load_exchange_status(cutoff)
                    except ContractError as exc:
                        if str(exc) in (
                            "tdx_stock_status_digest",
                            "tdx_stock_status_unreadable",
                        ):
                            return exact
                        raise
                    if exchange and exchange.published_at > cutoff:
                        return exact
                    if exchange and exchange.published_at > exact["source_cutoff"]:
                        # A strict comparison is not an original binding. Only
                        # the same generation and roster may reuse it, and only
                        # after its separate 015 transaction actually committed.
                        cert = None
                        if (
                            inspection.get("persistent_namespace")
                            and inspection["namespace"][-1]
                            and exact["scope"] == scope
                        ):
                            cert = proof.certificate(
                                cur,
                                week_start,
                                exact,
                                scope,
                                exchange,
                                cutoff,
                                inspection,
                                self.store._calendar_table,
                                sessions,
                                snapshot=snapshot,
                            )
                        if proof.legacy_match(cur, cert, exchange, cutoff):
                            return exact
                        checked = self._check_legacy_rows(
                            cur, week_start, exact, context, cutoff, exchange
                        )
                        # 015 has one slot per version. A pinned refresh can
                        # use an exact match, but must never evict the default
                        # roster's comparison after replaying its own rows.
                        if (
                            checked is not None
                            and memo is not None
                            and allow_roster_reuse
                        ):
                            proof.legacy_match(
                                cur, cert, exchange, cutoff, verified=memo
                            )
                        return checked
                if not allow_roster_reuse:
                    return exact
                if issued is not None:
                    cert = proof.certificate(
                        cur,
                        week_start,
                        exact,
                        scope,
                        exchange,
                        cutoff,
                        inspection,
                        self.store._calendar_table,
                        sessions,
                        snapshot=snapshot,
                    )
                    if not basis.matches(issued, cert):
                        return None
                elif not proof.matching_origin(
                    cur,
                    exact["version"],
                    exchange,
                    sessions,
                    inspection,
                    snapshot=snapshot,
                    cutoff=cutoff,
                    scope=scope,
                ):
                    return None
            except AttributeError, KeyError, TypeError, ValueError, ContractError:
                return None
            return exact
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
            inspection["unbound_gap"] = True
            return None
        original_status = candidate.get("exchange_binding")
        if original_status and (
            exchange is None
            or exchange.sha256 != original_status["sha256"]
            and exchange.published_at > cutoff
        ):
            inspection["unbound_gap"] = True
            return None
        binding = exchange.sha256 if exchange else None
        # A certificate only proves the comparison. Selection and all real
        # COMMIT, daily, session and scope gates above still run on every read.
        cert = proof.certificate(
            cur,
            week_start,
            candidate,
            scope,
            exchange,
            cutoff,
            inspection,
            self.store._calendar_table,
            sessions,
            snapshot=snapshot,
        )
        issued = (
            basis.receipt(cur, candidate["version"], inspection) if pending else None
        )
        if basis.matches(issued, cert) or (
            issued is None and proof.proven(cur, cert, memo, cutoff)
        ):
            return candidate
        identity = (candidate["version"], snapshot_id, binding, cert)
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

        try:
            history = None
            if (
                memo is not None
                and snapshot["details"].get("roster_kind") == "exchange_lifecycle"
            ):
                from market_data_foundation.storage.tdx_stock_weekly_halts import (
                    visible_halt_history,
                )

                if "history" not in memo:
                    memo["history"] = visible_halt_history(cur, cutoff)
                history = memo["history"]
            members = memo.setdefault("members", {}) if memo is not None else {}
            original = _proof_snapshot(
                cur, published[1], sessions, source_cutoff, members, history
            )
            snapshot = _proof_snapshot(
                cur, snapshot, sessions, cutoff, members, history
            )
            old = _roster_inputs(
                original,
                sessions,
                source_cutoff,
                load_exchange_status(source_cutoff),
                pending=pending,
            )
            current = _roster_inputs(
                snapshot, sessions, cutoff, exchange, pending=pending
            )
            confirmed = _week_proof(old, current, sessions)
        except AttributeError, KeyError, TypeError, ValueError, ContractError:
            return None
        if confirmed is None:
            return None

        # A new cutoff always re-evaluates both rosters and dated evidence.
        # Only reuse a successful full comparison for the same immutable inputs.
        evidence = _version(
            [
                bool(exchange and exchange.has_delistings),
                [
                    (key, listing, end, states, exchange_end)
                    for key, (listing, end, states, exchange_end, _, _) in sorted(
                        current.items()
                    )
                ],
                [(key, sorted(days)) for key, days in sorted(confirmed.items())],
            ]
        )
        with self._replay_lock:
            if any(
                key == identity and token == evidence
                for key, _, token in self._verified_rosters
            ):
                self._verified_rosters.append((identity, cutoff, evidence))
                return candidate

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
            inspection,
        )
        if replayed is None:
            return None
        proof.proven(cur, cert, memo, cutoff, verified=True)
        with self._replay_lock:
            self._verified_rosters.append((identity, cutoff, evidence))
        return (
            dict(candidate, replayed_page=replayed) if page is not None else candidate
        )

    def _check_legacy_rows(self, cur, week, exact, context, cutoff, exchange):
        """A newer visible file can revoke a halt even on a pre-binding 014.

        Compare only the exact generation. This is not a cross-roster proof,
        and never assigns an origin or changes a row.
        """
        from market_data_foundation.storage.tdx_stock_weekly_halts import (
            with_retained_halts,
        )

        _, snapshot, sessions, pending = context
        snapshot = with_retained_halts(
            cur, _replay_members(cur, snapshot), sessions, cutoff
        )
        daily = self._daily_inputs(cur, snapshot, sessions, cutoff, exchange)
        retained = {
            (row["market"], row["instrument"]): row["result"]
            for row in cur.execute(
                "SELECT market,instrument,result "
                "FROM mdf_tdx_daily.stock_derived_weekly_bar WHERE version=%s",
                (exact["version"],),
            )
        }
        for row in _stock_rows(
            snapshot,
            daily,
            week_start=week,
            sessions=sessions,
            pending=pending,
            cutoff=cutoff,
            exchange=exchange,
        ):
            if retained.pop((row["market"], row["instrument"]), None) != row:
                return None
        return None if retained else exact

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
        inspection,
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
        missing = False
        for expected, provable in _stock_rows(
            snapshot,
            inputs,
            week_start=week_start,
            sessions=sessions,
            pending=pending,
            cutoff=cutoff,
            exchange=exchange,
            roster_inputs=roster_inputs,
            with_proof=True,
        ):
            key = expected["market"], expected["instrument"]
            missing |= bool(expected["missing_sessions"])
            if retained.pop(key, None) != expected or not provable:
                matches = False
            days = confirmed.pop(key, None)
            if days is not None and not days.issubset(expected["no_trade_sessions"]):
                matches = False
        if matches and not retained and not confirmed:
            if missing:
                # Equal gaps authorize neither reuse nor a new publication.
                # Only a real input change should unblock a refresh.
                if pending:
                    inspection["unbound_gap"] = True
                return None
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
            with (
                conn.cursor(row_factory=dict_row) as cur,
                self._read_inputs.at(cur, cutoff, snapshot_id) as inputs,
            ):
                result = self._selected_generation(
                    conn,
                    cur,
                    week_start,
                    cutoff,
                    context,
                    allow_roster_reuse=snapshot_id is None,
                    read_inputs=inputs,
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

    @staticmethod
    @contextmanager
    def _builder(conn, week_start):
        # A transaction lock taken after a REPEATABLE READ snapshot can wait
        # for another publisher and then miss its commit, creating a duplicate.
        # Acquire the same per-week key before opening the reader/writer snapshot.
        require(type(week_start) is date, "tdx_week_start")
        key = (week_start.toordinal(),)
        with conn.transaction():
            conn.execute("SET LOCAL lock_timeout='5s'")
            conn.execute("SELECT pg_advisory_lock(721606,%s)", key)

        def unlock():
            with conn.transaction():
                row = conn.execute(
                    "SELECT pg_advisory_unlock(721606,%s)", key
                ).fetchone()
                require(row and row[0], "tdx_stock_weekly_unlock_failed")

        try:
            yield
        except BaseException as primary:
            # A closed session cannot unlock. A second fault during cleanup
            # must not replace the build error or its original cause.
            try:
                if not conn.closed:
                    unlock()
            except Exception as cleanup:
                primary.weekly_unlock_error = cleanup
                primary.add_note(
                    f"tdx_stock_weekly_unlock_failed: {type(cleanup).__name__}"
                )
            raise
        else:
            unlock()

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
        with self.store.connector() as conn, self._builder(conn, week_start):
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                # Use the actual transaction start, not a clock sampled after
                # the first MVCC snapshot or an earlier daily job timestamp.
                now = cur.execute("SELECT transaction_timestamp() AS now").fetchone()[
                    "now"
                ]
                cutoff = (source_cutoff or now).astimezone(UTC)
                _scope_clock(week_start, cutoff)
                cur.execute("SET LOCAL lock_timeout='5s'")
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
                inspection = {}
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
                        memo=inspection,
                    )
                if inspection.get("unbound_gap"):
                    return None
                if cached is not None:
                    name, cutoff, scope = (
                        cached["version"],
                        cached["source_cutoff"],
                        cached["scope"],
                    )
                else:
                    # A missing reuse proof is not itself evidence to publish.
                    # Unknown future sessions are normal in an unfinished week.
                    if (
                        source_cutoff is None
                        and snapshot_id is None
                        and not rebuild_for_status
                    ):
                        elapsed = tuple(day for day in sessions if day not in pending)
                        if not elapsed or not _roster_inputs(
                            snapshot, elapsed, cutoff, None
                        ):
                            return None
                    name = self._publish(
                        conn,
                        cur,
                        week_start,
                        cutoff,
                        scope,
                        snapshot,
                        sessions,
                        pending,
                        snapshot_id is None,
                    )
            evidence = tdx_kline_visibility.seal(conn, P0_SCHEMA, FAMILY, name)
            require(
                evidence is not None, "tdx_stock_derived_weekly_commit_evidence_missing"
            )
            if (
                inspection.get("proof_updates")
                and cached is not None
                and cached["scope"] == context[0]
            ):
                # A direct refresh can verify an exact legacy version too.
                proof.persist_proofs(conn, inspection)
        return dict(
            version=name, source_cutoff=cutoff, published_at=evidence[0], scope=scope
        )

    def _publish(
        self,
        conn,
        cur,
        week_start,
        cutoff,
        scope,
        snapshot,
        sessions,
        pending,
        bind_default=False,
    ):
        from market_data_foundation.storage.tdx_stock_weekly_halts import (
            with_retained_halts,
        )

        exchange = load_exchange_status(cutoff)
        snapshot = with_retained_halts(cur, snapshot, sessions, cutoff)
        stored = scope
        if exchange:
            binding = proof.PublishedStatus.bind(
                snapshot, scope, exchange, sessions, cutoff
            )
            # Keep private metadata out of public scope, context and version.
            stored = dict(scope, _exchange=binding._asdict())
        name = _version([FAMILY, week_start.isoformat(), scope, cutoff.isoformat()])
        inserted = cur.execute(
            """INSERT INTO mdf_tdx_daily.stock_derived_weekly_generation
               (version,week_start,source_cutoff,context_key,scope)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT (version) DO NOTHING
               RETURNING version""",
            (name, week_start, cutoff, _version([FAMILY, scope]), Jsonb(stored)),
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
            with_proof=True,
        )
        published_rows = 0
        has_missing = False
        with cur.copy("""COPY mdf_tdx_daily.stock_derived_weekly_bar
                     (version,market,instrument,result) FROM STDIN""") as copy:
            for row, provable in results:
                copy.write_row((name, row["market"], row["instrument"], Jsonb(row)))
                published_rows += 1
                has_missing |= bool(row["missing_sessions"])
                # Only the original publisher can bind a known open-week
                # gap to its daily change frontier. Never infer that proof
                # later by comparing two incomplete results.
                bind_default &= provable and (
                    bool(pending) or not row["missing_sessions"]
                )
        proof.publication_status(
            cur,
            name,
            exchange,
            sessions,
            snapshot=snapshot,
            cutoff=cutoff,
            scope=scope,
            calendar=self.store._calendar_table,
            has_missing=has_missing,
            bind_default=bind_default
            and published_rows > 0
            and len(pending) < len(sessions),
        )
        tdx_kline_visibility.register(conn, P0_SCHEMA, FAMILY, name)
        return name

    @staticmethod
    def _daily_inputs(cur, snapshot, sessions, cutoff, exchange, changed=None):
        bounded = "trading_day BETWEEN %(start)s AND %(end)s AND " + (
            "EXISTS (SELECT 1 FROM members m WHERE (m.market,m.instrument)="
            "(b.market,b.instrument))"
            if exchange is not None and exchange.has_delistings
            else member_scope()
        )
        params = dict(
            start=sessions[0],
            end=sessions[-1],
            cutoff=cutoff,
            snapshot=snapshot["snapshot_id"],
        )
        if changed is not None:
            # Eligibility comparisons need trading activity only for revised
            # identities. Apply the same filter to current and corrected bars.
            markets, codes = zip(*sorted(changed), strict=True)
            params.update(markets=list(markets), codes=list(codes))
            bounded += (
                " AND (b.market,b.instrument) IN (SELECT * FROM unnest("
                "%(markets)s::smallint[],%(codes)s::text[]))"
            )
        return cur.execute(
            visible_versions(bounded, materialize_members=changed is None)
            + " SELECT market,instrument,trading_day,open,high,low,close,volume,amount"
            " FROM versions",
            params,
        ).fetchall()

    @contextmanager
    def _inspection(self, memo):
        with self.store.connector() as conn:
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                yield conn, cur
            if memo.get("proof_updates"):
                from market_data_foundation.storage.tdx_stock_weekly_proof import (
                    persist_proofs,
                )

                # Never write on GET or in the inspection snapshot. Keep the
                # same database connection for the independent proof commit.
                persist_proofs(conn, memo)

    def drain(self, *, limit=4, priority_day=None):
        """Refresh weeks with stale daily inputs, roster, or calendar context."""
        require(type(limit) is int and 1 <= limit <= 20, "tdx_weekly_refresh_limit")
        require(priority_day is None or type(priority_day) is date, "tdx_weekly_day")
        from market_data_foundation.storage.tdx_stock_weekly_refresh import (
            already_checked,
            confirmed_key,
            inspection_keys,
            remember_checked,
        )

        pending, unsealed, checked, memo = [], [], [], {}
        with self._inspection(memo) as (conn, cur):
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
                """SELECT week_start, ARRAY(
                    SELECT g.version
                    FROM mdf_tdx_daily.stock_derived_weekly_generation g
                    JOIN mdf_tdx_daily.kline_commit_evidence e
                      ON e.family='stock-derived-weekly' AND e.version_id=g.version
                    WHERE g.week_start=changed.week_start AND e.committed_at IS NULL
                      AND mdf_tdx_daily.kline_visible_at(
                        'stock-derived-weekly',g.version,NULL) <= %(cutoff)s
                ) AS unsealed,
                -- Only immutable publication metadata, never daily/bar rows.
                -- Bind every visible version and commit, not just max/count.
                (SELECT sha256(convert_to(jsonb_agg(
                    (g.version,g.context_key,g.source_cutoff,g.scope,v.committed,
                     g.xmin::text,g.ctid::text)
                    ORDER BY g.version)::text,'UTF8'))
                 FROM mdf_tdx_daily.stock_derived_weekly_generation g
                 CROSS JOIN LATERAL (SELECT mdf_tdx_daily.kline_visible_at(
                    'stock-derived-weekly',g.version,NULL) AS committed) v
                 WHERE g.week_start=changed.week_start
                   AND g.source_cutoff <= %(cutoff)s AND v.committed <= %(cutoff)s
                ) AS generations,
                (SELECT sha256(convert_to(jsonb_agg(
                    (d.source,d.batch_id,d.available_at,d.xmin::text,d.ctid::text)
                    ORDER BY d.source,d.batch_id)::text,'UTF8'))
                 FROM mdf_tdx_daily.stock_weekly_daily_changes d
                 WHERE d.week_start=changed.week_start
                   AND d.available_at <= %(cutoff)s
                ) AS daily,
                EXISTS (SELECT FROM mdf_tdx_daily.stock_weekly_daily_changes d
                        WHERE d.week_start=changed.week_start
                          AND d.available_at IS NULL) AS uncertain
                FROM (
                SELECT week_start FROM mdf_tdx_daily.stock_weekly_daily_changes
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
                ) changed ORDER BY week_start DESC""",
                dict(cutoff=cutoff, archive=ARCHIVE_SOURCE),
            ).fetchall()
            if priority_day is not None:
                target = priority_day - timedelta(days=priority_day.weekday())
                weeks.sort(key=lambda row: row["week_start"] != target)
            keys = inspection_keys(self.store, conn, cur, weeks, cutoff, floor, memo)
            for row in weeks:
                week = row["week_start"]
                unsealed.extend(row.get("unsealed", ()))
                key = keys.get(week)
                if already_checked(key):
                    checked.append(key)
                    continue
                context = self._context(
                    week, cutoff, None, with_members=False, connection=conn
                )
                if context is None:
                    continue
                selected = self._selected_generation(
                    conn,
                    cur,
                    week,
                    cutoff,
                    context,
                    allow_roster_reuse=True,
                    memo=memo,
                )
                if selected is None:
                    pending.append(week)
                elif key is not None:
                    confirmed = confirmed_key(cur, key, context, selected, memo)
                    if confirmed is not None:
                        checked.append(confirmed)
        remember_checked(checked)

        # A crash between COMMIT and seal leaves a readable but short-lived
        # pg_xact_commit_timestamp. Seal that original version, never reissue it.
        if unsealed:
            with self.store.connector() as conn:
                for version in unsealed[:limit]:
                    require(
                        tdx_kline_visibility.seal(conn, P0_SCHEMA, FAMILY, version)
                        is not None,
                        "tdx_stock_derived_weekly_commit_evidence_missing",
                    )

        # Recheck on the writer's own snapshot after releasing the inspection one.
        # A bounded pass leaves all remaining invalidations in the existing
        # change ledger and generation context for the next drain or publication.
        rebuilt = []
        for week in pending:
            projection = self.refresh(week)
            if projection is not None:
                rebuilt.append(dict(week_start=week.isoformat(), projection=projection))
                if len(rebuilt) == limit:
                    break
        return rebuilt
