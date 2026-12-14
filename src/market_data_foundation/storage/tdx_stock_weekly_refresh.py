"""Bounded notification hints. No bar rows, query answers or jobs are cached."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from os import getpid
from threading import Lock
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_stock_weekly_daily import SESSION_END

_ZONE = ZoneInfo("Asia/Shanghai")
_LOCK = Lock()
_VERIFIED = {}
_MAX_WEEKS = 2048


def _calendar_keys(store, weeks, cutoff):
    # Match trading_calendar's per-year authority, legacy fallback, and
    # next-year supplements, including a week straddling New Year.
    by_window = defaultdict(list)
    for week in weeks:
        by_window[week.year, (week + timedelta(days=6)).year].append(week)
    clocks = {}
    for window in by_window.values():
        days = store.trading_calendar(
            as_of=cutoff, start=min(window), end=max(window) + timedelta(days=6)
        )
        for week in window:
            key = []
            for offset in range(7):
                day = week + timedelta(days=offset)
                if type(days.get(day)) is not bool:
                    break
                if days[day]:
                    key.append(
                        (day, datetime.combine(day, SESSION_END, _ZONE) > cutoff)
                    )
            else:
                if key:
                    clocks[week] = tuple(key)
    return clocks


def _proof_scope(cur, cutoff, memo):
    from market_data_foundation.storage.tdx_stock_weekly_proof import (
        proof_exchange,
        proof_namespace,
        proof_rosters,
    )

    namespace = proof_namespace(cur, memo)
    if namespace is None:
        return None
    rosters = proof_rosters(cur, cutoff, memo)
    if rosters is None:
        return None
    # A header alone does not witness member edits, or withdrawal of the
    # comparison cache or publication basis. A change in MVCC visibility
    # requires rechecking those inputs even for the same directory ID.
    row = cur.execute("""
        SELECT pg_current_snapshot()::text AS visibility
        WHERE current_setting('transaction_read_only')='on'
          AND current_setting('transaction_isolation')='repeatable read'
          AND pg_current_xact_id_if_assigned() IS NULL
        """).fetchone()
    if not row or len(row["visibility"]) > 4096:
        return None
    try:
        exchange = proof_exchange(cutoff)
    except ContractError:
        # No notification hint. Inspect each publication with its own binding.
        return None
    return namespace, (rosters, row["visibility"]), exchange


@dataclass(frozen=True)
class _Hint:
    # A new snapshot requires new member seals, not a new decision on every
    # week. Other fields must still match *after* those seals are refreshed.
    state: tuple
    visibility: str = field(compare=False)
    members: tuple = ()


def _receipts(cur, cutoff):
    # Re-read withdrawals as well as replacements, including a missing 017
    # with an intact 015. Neither SELECT touches bar payloads.
    rows = cur.execute(
        """
        SELECT g.week_start, sha256(convert_to(jsonb_agg(
            (g.version,p.xmin::text,p.ctid::text,b.xmin::text,b.ctid::text)
            ORDER BY g.version)::text,'UTF8')) AS stamp
        FROM mdf_tdx_daily.stock_derived_weekly_generation g
        LEFT JOIN mdf_tdx_daily.stock_derived_weekly_proof p USING (version)
        LEFT JOIN mdf_tdx_daily.stock_derived_weekly_basis b USING (version)
        WHERE g.source_cutoff<=%s
        GROUP BY g.week_start
        """,
        (cutoff,),
    ).fetchall()
    return {r["week_start"]: r["stamp"] for r in rows}


def _seal_members(cur, ids, memo):
    """Mirror proof._members in one statement for all prior dependencies."""
    if not ids:
        return
    rows = cur.execute(
        """
        SELECT snapshot_id, encode(sha256(convert_to(string_agg(
            xmin::text || ':' || ctid::text, ',' ORDER BY ctid
        ),'UTF8')),'hex') AS seal
        FROM mdf_tdx_daily.p0_members WHERE snapshot_id=ANY(%s::text[])
        GROUP BY snapshot_id
        """,
        (sorted(ids),),
    ).fetchall()
    seals = {r["snapshot_id"]: r["seal"] for r in rows}
    for sid in ids:
        memo["members-seal", sid] = seals.get(sid)


def _scoped_keys(cur, memo, keys, visibility):
    from market_data_foundation.storage.tdx_stock_weekly_proof import _members

    # Each previously successful choice depended on the selected AND the
    # original directory. Recheck just their union on an MVCC transition;
    # the dated listing witnesses in all other directories are bound below.
    with _LOCK:
        prior = {k: _VERIFIED.get(k) for k, _ in keys.values()}
    reusable = {
        key: old
        for key, state in keys.values()
        if isinstance(old := prior[key], _Hint) and old.state == state
    }
    _seal_members(
        cur,
        {
            sid
            for old in reusable.values()
            if old.visibility != visibility
            for sid, _ in old.members
        },
        memo,
    )
    for week, (key, state) in keys.items():
        members = ()
        if old := reusable.get(key):
            members = old.members
            if old.visibility != visibility:
                members = tuple((sid, _members(cur, sid, memo)) for sid, _ in members)
        keys[week] = key, _Hint(state, visibility, members)
    return keys


def confirmed_key(cur, key, context, selected, memo):
    """Remember dependencies only from the canonical successful selection."""
    from market_data_foundation.storage.tdx_stock_weekly_proof import _members

    identity, inputs = key
    if not isinstance(inputs, _Hint):
        return key
    # A replacement 015 is committed later, outside this snapshot. Do not
    # authorize an absent proof if the replacement is immediately withdrawn.
    if selected["version"] in memo.get("proof_updates", {}):
        return None
    ids = {context[0]["snapshot_id"], selected["scope"]["snapshot_id"]}
    seals = tuple((sid, _members(cur, sid, memo)) for sid in sorted(ids))
    if not all(seal for _, seal in seals):
        return None
    return identity, _Hint(inputs.state, inputs.visibility, seals)


def inspection_keys(store, conn, cur, weeks, cutoff, floor, memo):
    """Prepare cheap change keys in the same snapshot as the canonical check.

    Only a successful default selection can populate a hint. An unsealed
    generation or unresolved daily commit always goes through the reader.
    The cache never spans a PostgreSQL identity or replaces a cold proof.
    """
    from market_data_foundation.storage import tdx_stock_weekly_basis as basis
    from market_data_foundation.storage.tdx_stock_weekly_halts import (
        visible_halt_history,
    )
    from market_data_foundation.storage.tdx_stock_weekly_proof import _hash

    candidates = {
        row["week_start"]: (row["generations"], row["daily"])
        for row in weeks
        if row.get("generations") and not row["uncertain"] and not row["unsealed"]
    }
    if not candidates:
        return {}

    scope = _proof_scope(cur, cutoff, memo)
    if scope is None:
        return {}
    namespace, rosters, exchange = scope
    # A fork can inherit memory but must check its own snapshot and proofs.
    identity = (getpid(), namespace, store._calendar_table)
    calendars = _calendar_keys(store.on_connection(conn), candidates, cutoff)
    # A restricted, untrusted or legacy installation retains the stricter
    # whole-snapshot key. Never query optional relations without checking them.
    issuer = memo.get("persistent_namespace")
    table = basis.relation(cur, memo) if issuer and namespace[-1] else None
    if table is None:
        shared = (floor, rosters, exchange)
        return {
            week: ((identity, week), (shared, clocks, candidates[week]))
            for week, clocks in calendars.items()
        }

    headers, visibility = rosters
    # Retained suspensions can depend on a listing in a directory that was
    # neither selected nor used for publication. Bind those joins explicitly.
    history = memo["history"] = visible_halt_history(cur, cutoff)
    listings = _hash(
        sorted(_hash([r["snapshot_id"], r["event"], r["listed"]]) for r in history.rows)
    )
    # xmin tokens use 32-bit xids. Never let a hint span their wraparound.
    epoch = int(visibility.split(":")[1]) >> 32
    shared = (floor, headers, exchange, table, listings, epoch)
    receipts = _receipts(cur, cutoff)
    keys = {
        week: ((identity, week), (shared, clocks, candidates[week], receipts[week]))
        for week, clocks in calendars.items()
        if week in receipts
    }
    return _scoped_keys(cur, memo, keys, visibility)


def already_checked(key):
    if key is None:
        return False
    identity, inputs = key
    with _LOCK:
        return _VERIFIED.get(identity) == inputs


def remember_checked(checked):
    # Insert only after the proof transaction completes. A lost process or
    # eviction just falls back to the persisted proof / strict reader.
    with _LOCK:
        for identity, inputs in checked:
            _VERIFIED[identity] = inputs
            if len(_VERIFIED) > _MAX_WEEKS:
                del _VERIFIED[next(iter(_VERIFIED))]
