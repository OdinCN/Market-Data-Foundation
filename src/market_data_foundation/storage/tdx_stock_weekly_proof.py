"""Optional bounded certificates for strictly verified weekly generations.

Only the publisher records an original status binding; the inspector may save
one successful comparison per immutable generation. Nothing here
substitutes for generation selection, calendar, or COMMIT visibility checks.
"""

import json
import os
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from threading import Lock
from types import MappingProxyType
from typing import NamedTuple
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.historical.tdx_stock_weekly_daily import (
    confirmed_no_trade,
    stock_session_lifecycle,
)

_ZONE = ZoneInfo("Asia/Shanghai")
_FACTS = OrderedDict()
_ROSTERS = OrderedDict()
_CACHE = OrderedDict()
_LOCK = Lock()


def _hash(value):
    return sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


# Never authenticate a copied certificate just because its version and the
# database OID coincide. These are inexpensive catalog identities, not a
# substitute for validating the changing data *inside* those relations.
_SOURCES = (
    "stock_derived_weekly_generation",
    "stock_derived_weekly_bar",
    "stock_weekly_daily_changes",
    "p0_batch_publications",
    "bars_daily_current",
    "bars_daily_corrections",
    "source_refresh_batches",
    "kline_commit_evidence",
    "p0_members",
    "p0_universes",
    "p0_trading_calendar",
)


def _incarnation(cur, row, local):
    """PG18 primary only; no elevated monitoring role or server-side installer.

    The system identifier survives a clean restart. The live WAL timeline
    changes on promotion/PITR; a checkpoint's timeline can lag promotion.
    Identical physical copies behind the same endpoint on the same timeline
    cannot be told apart by SQL; they need a separate endpoint or a new timeline.
    """
    if not row["observable"] or len(row["sources"]) != len(_SOURCES):
        return None
    # Check the ACLs *before* preparing this statement. In particular a
    # hardened 014-only reader need not have access to pg_control_system().
    epoch = cur.execute("""
        SELECT (pg_catalog.pg_control_system()).system_identifier AS system_id,
               pg_catalog.left(pg_catalog.pg_walfile_name(
                   pg_catalog.pg_current_wal_insert_lsn()),8) AS timeline
        WHERE NOT pg_catalog.pg_is_in_recovery()
    """).fetchone()
    if not epoch or not epoch["system_id"] or not epoch["timeline"]:
        return None
    return (*local, epoch["system_id"], epoch["timeline"])


def proof_namespace(cur, memo):
    """Process hints must still be invalidated at *every* postmaster start."""
    if not isinstance(cur.connection, Connection):
        return None
    if "namespace" not in memo:
        info = cur.connection.info
        row = cur.execute(
            """
            SELECT pg_postmaster_start_time() AS boot,current_user AS reader,
                   session_user AS login, g.relowner AS owner,
                   CASE WHEN current_setting('transaction_read_only')='on'
                          AND current_setting('transaction_isolation')='repeatable read'
                          AND pg_current_xact_id_if_assigned() IS NULL
                     THEN pg_current_snapshot()::text END AS read_snapshot,
                   d.oid AS db, g.oid AS generation, g.relfilenode AS generation_file,
                   p.oid AS proof, p.relfilenode AS proof_file,
                   (p.relkind='r' AND NOT p.relrowsecurity AND NOT p.relhassubclass
                    AND p.relowner=g.relowner
                    AND pg_get_userbyid(p.relowner)=current_user
                    AND has_table_privilege(p.oid,'SELECT')
                    AND has_table_privilege(p.oid,'INSERT')
                    AND has_table_privilege(p.oid,'UPDATE')
                    AND NOT EXISTS (
                        SELECT FROM aclexplode(p.relacl) a
                        WHERE a.grantee<>p.relowner AND a.privilege_type IN
                          ('INSERT','UPDATE','DELETE','TRUNCATE','TRIGGER')
                    )) AS writable,
                   (pg_get_userbyid(g.relowner)=current_user
                    AND has_function_privilege('pg_catalog.pg_control_system()',
                                               'EXECUTE')
                    AND has_function_privilege('pg_catalog.pg_is_in_recovery()',
                                               'EXECUTE')
                    AND has_function_privilege(
                        'pg_catalog.pg_current_wal_insert_lsn()', 'EXECUTE')
                    AND has_function_privilege(
                        'pg_catalog.pg_walfile_name(pg_lsn)', 'EXECUTE')
                   ) AS observable,
                   ARRAY(
                       SELECT c.relname::text||':'||c.oid::text||':'||c.relfilenode
                       FROM pg_catalog.pg_class c
                       WHERE c.relnamespace=g.relnamespace AND c.relname=ANY(%s)
                         AND c.relkind='r' AND c.relpersistence='p'
                         AND NOT c.relrowsecurity AND NOT c.relhassubclass
                         AND c.relowner=g.relowner
                         AND NOT EXISTS (
                             SELECT FROM aclexplode(c.relacl) a
                             WHERE a.grantee<>c.relowner AND a.privilege_type IN
                               ('INSERT','UPDATE','DELETE','TRUNCATE','TRIGGER')
                         )
                       ORDER BY c.relname
                   ) AS sources
            FROM pg_catalog.pg_database d
            JOIN pg_catalog.pg_class g
              ON g.oid='mdf_tdx_daily.stock_derived_weekly_generation'::regclass
            LEFT JOIN pg_catalog.pg_class p
              ON p.oid=to_regclass('mdf_tdx_daily.stock_derived_weekly_proof')
            WHERE d.datname=current_database()
            """,
            (list(_SOURCES),),
        ).fetchone()
        if not row or not info.host or not info.port or not info.dbname:
            memo["namespace"] = None
            return None
        local = (
            info.host,
            info.port,
            info.dbname,
            row["login"],
            row["reader"],
            row["owner"],
            row["db"],
            row["generation"],
            row["generation_file"],
            tuple(row["sources"]),
        )
        durable = _incarnation(cur, row, local)
        memo["persistent_namespace"] = durable
        memo["read_snapshot"] = row.get("read_snapshot")
        memo["namespace"] = (
            durable or local,
            row["boot"].astimezone(UTC).isoformat(),
            row["proof"],
            row["proof_file"],
            bool(row["writable"]),
        )
    return memo["namespace"]


class ReadInputs:
    """Reuse *inputs*, never decisions, across one projector's successive GETs.

    Each GET still selects the roster, calendar, generation and daily frontier,
    verifies commit times and actual 015/017 records, resolves exchange facts,
    and pages the selected version in its own new read-only transaction.
    """

    def __init__(self):
        self._lock = Lock()
        self._last = None

    @contextmanager
    def at(self, cur, cutoff, snapshot_id):
        if snapshot_id is not None:
            yield None
            return
        memo = {}
        namespace = proof_namespace(cur, memo)
        visibility = memo.get("read_snapshot")
        if (
            not memo.get("persistent_namespace")
            or not visibility
            or len(visibility) > 4096
        ):
            yield memo
            return

        # Match the entire PG snapshot, including in-flight XIDs: max(xmin)
        # alone misses an earlier writer committing after a later writer.
        # Also pin the reader, instance/boot, physical relations and *instant*.
        key = (os.getpid(), namespace, visibility, cutoff.astimezone(UTC))
        with self._lock:
            saved = self._last
        if saved and saved[0] == key:
            memo.update(saved[1])
            if saved[2] is not None:
                from market_data_foundation.storage.tdx_stock_weekly_halts import (
                    _History,
                )

                # Only the raw visible observations cross connections. Bind
                # this scan to its own cursor; resolve each week independently.
                memo["history"] = _History(cur.connection, cutoff, deepcopy(saved[2]))

        yield memo

        # Whitelist immutable SQL fingerprints and raw halt inputs. Never
        # retain a connection, member documents, a proof verdict or any page.
        seals = {
            k: v
            for k, v in memo.items()
            if isinstance(k, tuple) and k[0] in ("members-seal", "rosters")
        }
        history = memo.get("history")
        if len(seals) <= 32 and (history is None or len(history.rows) <= 4096):
            rows = deepcopy(history.rows) if history else None
            with self._lock:
                self._last = (key, seals, rows)


def persistent_namespace(cur, memo):
    """Validated issuer, independent of startup and the optional 015 cache."""
    proof_namespace(cur, memo)
    return memo.get("persistent_namespace")


def _cache_key(namespace, token):
    # Replacing the 015 cache invalidates its contents, not the original
    # publication in a separately authenticated relation.
    return _hash(["weekly-cache-v3", namespace[-3:-1], token]) if token else None


def proof_rosters(cur, cutoff, memo):
    """Fingerprint all published headers, including a correction in an
    unselected directory, and the visibility of their dated event evidence.
    Header generations (xmin,ctid) also change for withdrawal or replacement.
    """
    if not proof_namespace(cur, memo):
        return None
    key = ("rosters", cutoff)
    if key not in memo:
        rows = cur.execute(
            """
            SELECT snapshot_id,xmin::text AS xid,ctid::text AS tid,
                ARRAY(SELECT stamp FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(details->'suspensions')='array'
                    THEN details->'suspensions' ELSE '[]'::jsonb END
                ) e CROSS JOIN LATERAL (VALUES(e->>'available_at'),
                        (e#>>'{evidence,received_at}')) v(stamp)
                        WHERE stamp IS NOT NULL) AS clocks
            FROM mdf_tdx_daily.p0_universes
            WHERE available_at <= %s ORDER BY snapshot_id
        """,
            (cutoff,),
        ).fetchall()
        memo["visible_directories"] = tuple(r["snapshot_id"] for r in rows)
        try:
            memo[key] = (
                _hash(
                    [
                        (
                            r["snapshot_id"],
                            r["xid"],
                            r["tid"],
                            [datetime.fromisoformat(v) <= cutoff for v in r["clocks"]],
                        )
                        for r in rows
                    ]
                )
                if rows
                else None
            )
        except ValueError, TypeError:
            memo[key] = None
    return memo[key]


def _members(cur, snapshot, memo):
    # Each roster is immutable once published. Detect even in-place member
    # replacement under the same snapshot id without loading member documents.
    key = ("members-seal", snapshot)
    if key not in memo:
        row = cur.execute(
            """
            SELECT encode(sha256(convert_to(string_agg(
                xmin::text || ':' || ctid::text, ',' ORDER BY ctid
            ),'UTF8')),'hex') AS seal
            FROM mdf_tdx_daily.p0_members WHERE snapshot_id=%s
        """,
            (snapshot,),
        ).fetchone()
        memo[key] = row["seal"]
    return memo[key]


def proof_exchange(cutoff):
    status = load_exchange_status(cutoff)
    return status.visibility_key() if status else None


def _remember(key):
    with _LOCK:
        _CACHE[key] = None
        _CACHE.move_to_end(key)
        if len(_CACHE) > 128:
            _CACHE.popitem(last=False)


class _Roster(NamedTuple):
    listings: MappingProxyType
    intervals: tuple


def _prepare(members, status):
    # Only the lifecycle projection is reusable. Never cache an as-of answer,
    # which sessions have elapsed, or the outcome of a halt correction.
    listings = {}
    intervals = []
    for row in members:
        key = row["market"], row["instrument"]
        evidence = row["evidence"]
        listed = evidence.get("listing_date")
        if key in listings:
            return None
        listings[key] = listed
        if not a_share(*key):
            continue
        end = evidence.get("delist_date")
        through = evidence.get("valid_through")
        if not listed or (end and end <= listed):
            return None
        if date.fromisoformat(listed).isoformat() != listed or (
            end and date.fromisoformat(end).isoformat() != end
        ):
            return None
        if not end and through and date.fromisoformat(through).isoformat() != through:
            return None
        endpoint = (
            status.lifecycle(key, evidence).get("delist_date") if status else None
        )
        intervals.append((key, listed, end, through, endpoint))
    return _Roster(MappingProxyType(listings), tuple(intervals))


def _prepared_roster(cur, snapshot, status, memo, key):
    from market_data_foundation.storage.tdx_stock_weekly_derived import _replay_members

    if "members" in snapshot:
        return _prepare(snapshot["members"], status)
    with _LOCK:
        hit = _ROSTERS.get(key)
        if hit is not None:
            _ROSTERS.move_to_end(key)
            return hit
    members = memo.setdefault("members", {})
    sid = snapshot["snapshot_id"]
    if sid not in members:
        if len(members) >= 8:
            members.pop(next(iter(members)))
        members[sid] = _replay_members(cur, snapshot)["members"]
    roster = _prepare(members[sid], status)
    if roster:
        with _LOCK:
            _ROSTERS[key] = roster
            if len(_ROSTERS) > 4:
                _ROSTERS.popitem(last=False)
    return roster


def _week_facts(snapshot, scope, status, sessions, cutoff, *, roster=None):
    """Fingerprint only effective inputs. A missing proof is never a match.

    `snapshot` already carries the as-of resolver's retained halt observations.
    Keep the listing episode and every session's eligibility, including the
    distinction between a pending unknown day and a known future termination.
    """
    pending = set(scope["pending_sessions"])
    days = tuple(d.isoformat() for d in sessions)
    first, last = days[0], days[-1]
    if (
        tuple(scope["sessions"]) != days
        or snapshot["snapshot_id"] != scope["snapshot_id"]
    ):
        return None
    if not pending.issubset(days) or len(pending) == len(days):
        return None
    intervals = {}
    active = ("ACTIVE",) * len(days)
    if roster is None:
        roster = _prepare(snapshot["members"], status)
    if not roster:
        return None
    for key, listed, end, through, endpoint in roster.intervals:
        if listed > last:
            continue
        if end and end <= first:
            # A revised independent endpoint could reopen this episode.
            if status and endpoint != end:
                return None
            continue
        if listed <= first and (
            (end and end > last) or (not end and through and through >= last)
        ):
            states = active
        else:
            evidence = dict(listing_date=listed, delist_date=end, valid_through=through)
            states = tuple(stock_session_lifecycle(d, evidence) for d in sessions)
            if any(
                state == "UNKNOWN" and day not in pending
                for day, state in zip(days, states, strict=True)
            ):
                return None
            if all(s in ("NOT_YET_LISTED", "DELISTED_OR_TERMINATED") for s in states):
                continue
        # An independent endpoint is applied before synthesis unless trading
        # disproves it. Keep the endpoint alongside the unmodified eligibility.
        intervals[key] = (
            listed,
            states,
            endpoint if endpoint and endpoint <= last else None,
        )
    if not intervals:
        return None
    halts = set()
    for event in snapshot["details"].get("suspensions", ()):
        key = event["market"], event["instrument"]
        if key in intervals:
            for day in confirmed_no_trade(sessions, (), [event], cutoff=cutoff):
                halts.add((key, day.isoformat()))
    return _hash(
        [
            sorted(intervals.items()),
            sorted(halts),
            status.visibility_key(sessions) if status else None,
            bool(status and status.has_delistings),
        ]
    )


class PublishedStatus(NamedTuple):
    """A generation-local comparison only. Never an input to cross-roster reuse."""

    sha256: str
    effective: str
    next: str | None
    roster: str | None
    facts: str | None

    @classmethod
    def bind(cls, snapshot, scope, status, sessions, cutoff):
        # Store only digests and the next visibility edge, never external rows.
        return cls(
            status.sha256,
            _hash(status.visibility_key(sessions)),
            status.next_change(sessions),
            _publication_facts(snapshot, scope, None, sessions, cutoff),
            _publication_facts(snapshot, scope, status, sessions, cutoff),
        )

    def current(self, sessions, cutoff):
        if self.next and datetime.fromisoformat(self.next) <= cutoff:
            return False
        if self.sha256 == os.getenv("MDF_TDX_STOCK_STATUS_SHA256", "").lower():
            return True
        # A different binding is not evidence until validated and visible.
        status = load_exchange_status(cutoff)
        if status is None:
            raise ContractError("tdx_stock_status_binding_incomplete")
        return (
            status.published_at > cutoff
            or _hash(status.visibility_key(sessions)) == self.effective
        )


def _publication_facts(snapshot, scope, status, sessions, cutoff):
    try:
        return _week_facts(snapshot, scope, status, sessions, cutoff)
    except AttributeError, KeyError, TypeError, ValueError, ContractError:
        return None  # No comparison certificate for unverifiable membership.


def _selected_facts(cur, snapshot, scope, status, sessions, cutoff, memo):
    """The broad header seal is a *hint* only, not the durable certificate."""
    from market_data_foundation.storage.tdx_stock_weekly_halts import (
        visible_halt_history,
        with_retained_halts,
    )

    if isinstance(status, PublishedStatus):
        # Recheck current PG inputs independently of the external publication.
        # The combined fingerprint is usable only for the unchanged directory.
        if status.roster and status.roster == _selected_facts(
            cur, snapshot, scope, None, sessions, cutoff, memo
        ):
            return status.facts
        return None
    if not snapshot or snapshot["snapshot_id"] != scope["snapshot_id"]:
        return None
    namespace = proof_namespace(cur, memo)
    headers = proof_rosters(cur, cutoff, memo)
    seal = _members(cur, snapshot["snapshot_id"], memo)
    if not namespace or not headers or not seal:
        return None
    history = None
    if snapshot["details"].get("roster_kind") == "exchange_lifecycle":
        if "history" not in memo:
            memo["history"] = visible_halt_history(cur, cutoff)
        history = memo["history"]
        # Listing evidence in a different directory also affects retained halts.
        if "halt_listings" not in memo:
            memo["halt_listings"] = _hash(
                sorted(
                    (
                        r["snapshot_id"],
                        r["event"]["market"],
                        r["event"]["instrument"],
                        r["listed"] or "",
                    )
                    for r in history.rows
                )
            )
    # Separate SQL transactions must each recheck the header, member
    # generations and exchange visibility. Only then share a validated,
    # read-only projection, not a decision about a particular week.
    projection = (
        os.getpid(),
        namespace,
        headers,
        snapshot["snapshot_id"],
        seal,
        status.visibility_key() if status else None,
        cutoff.astimezone(_ZONE).date(),
    )
    hint = (projection, _hash(scope), memo.get("halt_listings"))
    with _LOCK:
        hit = _FACTS.get(hint)
        if hit is not None:
            _FACTS.move_to_end(hint)
            return hit
    roster = _prepared_roster(cur, snapshot, status, memo, projection)
    if not roster:
        return None
    resolved = with_retained_halts(
        cur,
        snapshot,
        sessions,
        cutoff,
        history=history,
        listings=roster.listings,
    )
    facts = _week_facts(resolved, scope, status, sessions, cutoff, roster=roster)
    if facts:
        with _LOCK:
            _FACTS[hint] = facts
            if len(_FACTS) > 128:
                _FACTS.popitem(last=False)
    return facts


def _token(cur, version, source, original, daily, calendar, selected, facts, memo):
    """The issuer and original directory remain bound; only the target ID varies."""
    old = _members(cur, original["snapshot_id"], memo)
    if not old or not daily or not facts:
        return None
    issuer = persistent_namespace(cur, memo)
    if issuer:
        # A logical DELETE + reload can keep every relation's OID and file.
        # Pin the actual original generation, not just its version string.
        identity = cur.execute(
            """
            SELECT xmin::text AS xid, ctid::text AS tid
            FROM mdf_tdx_daily.stock_derived_weekly_generation WHERE version=%s
            """,
            (version,),
        ).fetchone()
        if not identity:
            return None
        issuer = (*issuer, identity["xid"], identity["tid"])
    else:
        # Legacy/limited identities must never accept a durable token.
        issuer = proof_namespace(cur, memo)
    return _hash(
        [
            "weekly-effective-v3",
            issuer,
            calendar,
            version,
            source.astimezone(UTC).isoformat(),
            original,
            old,
            daily,
            {k: v for k, v in selected.items() if k != "snapshot_id"},
            facts,
        ]
    )


def publication_status(
    cur,
    version,
    status,
    sessions,
    *,
    snapshot=None,
    cutoff=None,
    scope=None,
    calendar=None,
    bind_default=False,
    has_missing=False,
):
    """Issue an optional comparison proof only under the default publisher.

    Bind to the writer's real daily change frontier. The commit stamp cannot
    yet exist; the reader always checks the actual commit before using a proof.
    """
    memo = {}
    namespace = proof_namespace(cur, memo)
    if not namespace or not namespace[-1]:
        return
    origin = _hash(status.visibility_key(sessions) if status else None)
    key = None
    if snapshot is not None:
        facts = _publication_facts(snapshot, scope, status, sessions, cutoff)
        if facts:
            origin = _hash(["weekly-origin-v2", origin, facts])
            if bind_default:
                week = sessions[0] - timedelta(days=sessions[0].weekday())
                daily = cur.execute(
                    """
                    SELECT encode(sha256(convert_to(COALESCE(string_agg(
                       d.xmin::text || ':' || d.ctid::text, ',' ORDER BY d.ctid),
                       ''),'UTF8')),'hex')
                        AS daily_key
                    FROM mdf_tdx_daily.stock_weekly_daily_changes d
                    WHERE d.week_start=%s
                      AND (d.available_at IS NULL OR d.available_at<=%s)
                    """,
                    (week, cutoff),
                ).fetchone()["daily_key"]
                key = _token(
                    cur, version, cutoff, scope, daily, calendar, scope, facts, memo
                )
    if has_missing and key:
        # 015 is a replaceable comparison cache, not authority for a gap.
        from market_data_foundation.storage import tdx_stock_weekly_basis

        tdx_stock_weekly_basis.issue(cur, version, key, memo)
        key = None
    cur.execute(
        """
        INSERT INTO mdf_tdx_daily.stock_derived_weekly_proof
            (version,origin,input_key,checked_at)
        VALUES (%s,%s,%s,%s) ON CONFLICT (version) DO NOTHING
        """,
        (version, origin, _cache_key(namespace, key), cutoff if key else None),
    )


def matching_origin(
    cur,
    version,
    status,
    sessions,
    memo,
    *,
    snapshot=None,
    cutoff=None,
    scope=None,
):
    namespace = proof_namespace(cur, memo)
    if not namespace:
        return True
    key = (os.getpid(), namespace, version, "origin")
    origin = (
        status.effective
        if isinstance(status, PublishedStatus)
        else _hash(status.visibility_key(sessions) if status else None)
    )
    bound = None
    if namespace[-1]:
        row = cur.execute(
            """
            SELECT origin FROM mdf_tdx_daily.stock_derived_weekly_proof
            WHERE version=%s
        """,
            (version,),
        ).fetchone()
        bound = row["origin"] if row else None
        if bound == origin:
            return True  # A v1 origin binds only exchange status.
    if bound and snapshot is not None:
        facts = _selected_facts(cur, snapshot, scope, status, sessions, cutoff, memo)
        if facts:
            origin = _hash(["weekly-origin-v2", origin, facts])
    if bound:
        return bound == origin
    if isinstance(status, PublishedStatus):
        return not status.facts or bool(
            _selected_facts(cur, snapshot, scope, status, sessions, cutoff, memo)
        )
    # A legacy generation carries no publication binding. Never adopt a
    # replacement status file as its origin after a warmed exact hit.
    with _LOCK:
        prior = _CACHE.setdefault(key, origin)
        if len(_CACHE) > 128:
            _CACHE.popitem(last=False)
    return prior == origin


def certificate(
    cur,
    week,
    candidate,
    scope,
    status,
    cutoff,
    memo,
    calendar,
    sessions,
    *,
    snapshot=None,
):
    """Bind real immutable sources to the effective selection, not a global ID."""
    namespace = proof_namespace(cur, memo)
    if not namespace or snapshot is None:
        return None
    try:
        facts = _selected_facts(cur, snapshot, scope, status, sessions, cutoff, memo)
        key = _token(
            cur,
            candidate["version"],
            candidate["source_cutoff"],
            candidate["scope"],
            candidate.get("daily_key"),
            calendar,
            scope,
            facts,
            memo,
        )
    except AttributeError, KeyError, TypeError, ValueError, ContractError:
        return None
    if not key:
        return None
    published = candidate["published_at"].astimezone(UTC).isoformat()
    strict = _hash([_cache_key(namespace, key), week.isoformat(), published])
    return (os.getpid(), namespace, candidate["version"], strict, key)


def legacy_match(cur, identity, status, cutoff, *, verified=None):
    """A later same-roster comparison, never a publication or cross-roster key."""
    if not identity:
        return False
    _, _, version, strict, _ = identity

    def key(checked):
        # strict binds the database, generation, actual publication, original
        # member seal, calendar, daily frontier and visible facts. Also pin the
        # replacement document and the instant used for the full comparison.
        return _hash(
            [
                "weekly-legacy-exact-v1",
                strict,
                status.sha256,
                checked.astimezone(UTC).isoformat(),
            ]
        )

    if verified is not None:
        verified.setdefault("proof_updates", {})[version] = (key(cutoff), cutoff)
        return True

    # Recheck the stored row even in a warm reader. Neither checked_at nor
    # MVCC visibility now implies that the result existed at an older as_of.
    row = cur.execute(
        """
        SELECT input_key, checked_at,
               CASE WHEN current_setting('track_commit_timestamp')='on'
                    AND has_function_privilege(
                      'pg_catalog.pg_xact_commit_timestamp(xid)', 'EXECUTE')
                    THEN pg_catalog.pg_xact_commit_timestamp(xmin) END AS committed
        FROM mdf_tdx_daily.stock_derived_weekly_proof
        WHERE version=%s AND checked_at IS NOT NULL
        """,
        (version,),
    ).fetchone()
    return bool(
        row
        and row["committed"]
        and status.published_at <= row["checked_at"] <= row["committed"] <= cutoff
        and row["input_key"] == key(row["checked_at"])
    )


def proven(cur, identity, memo, cutoff, *, verified=False):
    if identity is None:
        return False
    _, namespace, version, key, publisher = identity
    if namespace[-1]:
        # Do not let an in-process hit resurrect a withdrawn 015 certificate.
        # Only a fresh, strict replay can queue a replacement in the inspector.
        if verified:
            if memo is not None:
                memo.setdefault("proof_updates", {})[version] = (key, cutoff)
            return True
        row = cur.execute(
            """
            SELECT input_key FROM mdf_tdx_daily.stock_derived_weekly_proof
            WHERE version=%s
        """,
            (version,),
        ).fetchone()
        return bool(row and row["input_key"] in (key, _cache_key(namespace, publisher)))
    # Without 015, reuse only an earlier strict comparison in this process.
    if verified:
        _remember(identity)
        return True
    with _LOCK:
        return identity in _CACHE


def persist_proofs(conn, memo):
    """Drain only. A racing older snapshot cannot replace a newer certificate."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        namespace = proof_namespace(cur, {})
        if not namespace or not namespace[-1] or namespace != memo.get("namespace"):
            return
        cur.executemany(
            """
            INSERT INTO mdf_tdx_daily.stock_derived_weekly_proof AS p
                (version,input_key,checked_at) VALUES (%s,%s,%s)
            ON CONFLICT (version) DO UPDATE SET
                input_key=EXCLUDED.input_key, checked_at=EXCLUDED.checked_at
            WHERE p.input_key IS DISTINCT FROM EXCLUDED.input_key
                AND (p.checked_at IS NULL OR p.checked_at < EXCLUDED.checked_at)
        """,
            [(v, *pair) for v, pair in sorted(memo["proof_updates"].items())],
        )
