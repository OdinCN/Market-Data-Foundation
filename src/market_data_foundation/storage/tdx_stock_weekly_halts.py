"""Weekly input only: retain dated exchange facts, not previous roster membership."""

import re
from datetime import date, datetime
from typing import NamedTuple
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)

_INVALID = "tdx_stock_weekly_halt_evidence"
_CONFLICT = "tdx_stock_weekly_halt_conflict"
_SHANGHAI = ZoneInfo("Asia/Shanghai")

# Exchange rosters are partial event lists, not corrections of everything missing.
# Only project the evidence identity and clocks. In particular do not read any
# files from database paths or retrieve daily bars. A shorter explicit interval
# may end *before* this week, so don't filter on the revised interval's end.
_HISTORY = """
SELECT u.snapshot_id, u.available_at, u.details->>'valid_through' AS through_day,
       m.evidence->>'listing_date' AS listed,
       (e - 'evidence') || jsonb_build_object('evidence', jsonb_build_object(
           'kind', e#>'{evidence,kind}', 'sha256', e#>'{evidence,sha256}',
           'received_at', e#>'{evidence,received_at}')) AS event
FROM mdf_tdx_daily.p0_universes u
CROSS JOIN LATERAL jsonb_array_elements(u.details->'suspensions') e
LEFT JOIN mdf_tdx_daily.p0_members m
  ON m.snapshot_id=u.snapshot_id AND m.instrument=e->>'instrument'
 AND m.market=CASE e->>'market' WHEN '0' THEN 0 WHEN '1' THEN 1 WHEN '2' THEN 2 END
WHERE u.available_at <= %(cutoff)s
  AND u.details->>'roster_kind'='exchange_lifecycle'
  AND (SELECT count(*)=3 AND bool_and((s->>'state'='COMPLETE') IS TRUE)
       FROM jsonb_array_elements(u.details->'markets') s)
  AND u.details->>'valid_through' >= %(first)s
  AND e->>'start' <= %(last)s
"""


def _clock(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    instant(stamp)
    return stamp


class _History(NamedTuple):
    connection: object
    cutoff: datetime
    rows: tuple


def visible_halt_history(cur, cutoff):
    """Prefetch the small evidence projection once in a repeatable-read scan."""
    instant(cutoff)
    params = dict(
        cutoff=cutoff,
        first=date.min.isoformat(),
        last=cutoff.astimezone(_SHANGHAI).date().isoformat(),
    )
    return _History(cur.connection, cutoff, tuple(cur.execute(_HISTORY, params)))


def _resolve(observations, listings, sessions, cutoff):
    # The same exchange observation is often repeated in a morning directory.
    # The original receipt orders revisions; publication gates availability.
    first = sessions[0].isoformat()
    last = min(cutoff.astimezone(_SHANGHAI).date(), sessions[-1]).isoformat()
    episodes = {}
    for row in observations:
        published = _clock(row["available_at"])
        if published > cutoff or row["through_day"] < first:
            continue
        event = row["event"]
        key = event["market"], event["instrument"]
        if key not in listings or event["start"] > last:
            continue
        episodes.setdefault((key, event["start"]), []).append(row)

    resolved = []
    removed = {}
    for (key, started), revisions in episodes.items():
        if all(row["event"]["end"] < first for row in revisions):
            continue
        winner, longest = _latest(revisions, key, started, listings[key], cutoff)
        if not winner:
            continue
        end = winner["end"]
        if any(started <= d.isoformat() <= end for d in sessions):
            resolved.append(winner)
        if end < longest:
            for day in sessions:
                if end < day.isoformat() <= longest:
                    removed.setdefault(key, set()).add(day)
    if removed:
        # A revised endpoint must not be silently undone by an independent
        # exchange file still covering the withdrawn dates.
        exchange = load_exchange_status(cutoff)
        if exchange:
            for key, days in removed.items():
                for event in exchange.suspensions(key, min(days), max(days)):
                    require(
                        not any(
                            event["start"] <= d.isoformat() <= event["end"]
                            for d in days
                        ),
                        _CONFLICT,
                    )
    return resolved


def _latest(revisions, key, started, listed, cutoff):
    market, instrument = key
    start = date.fromisoformat(started)
    newest = longest = None
    winners = {}
    for row in revisions:
        event = row["event"]
        available = _clock(event["available_at"])
        if available > cutoff:
            continue
        proof = event["evidence"]
        received = _clock(proof["received_at"])
        if received > cutoff:
            continue
        end = date.fromisoformat(event["end"])
        through = date.fromisoformat(row["through_day"])
        require(
            type(market) is int
            and (market, proof["kind"])
            in ((1, "sh_suspension_current"), (0, f"sz_suspension_{instrument}"))
            and re.fullmatch("[0-9a-fA-F]{64}", proof["sha256"])
            and received <= available
            and started == start.isoformat()
            and event["end"] == end.isoformat()
            and start <= end <= through <= received.astimezone(_SHANGHAI).date()
            and event.keys()
            == {"market", "instrument", "start", "end", "available_at", "evidence"},
            _INVALID,
        )
        if listed and end < date.fromisoformat(listed):
            # Never carry a fact across a relisting.
            continue
        require(listed and listed == row["listed"] and listed <= started, _INVALID)
        longest = max(longest or event["end"], event["end"])
        if newest is None or received > newest:
            newest, winners = received, {}
        if received == newest:
            visible = max(available, _clock(row["available_at"]))
            if end not in winners or visible < _clock(winners[end]["available_at"]):
                winners[end] = dict(event, available_at=visible.isoformat())
    require(len(winners) <= 1, _CONFLICT)
    return next(iter(winners.values()), None), longest


def _checked_halts(rows, listings, sessions, cutoff):
    try:
        return _resolve(rows, listings, sessions, cutoff)
    except ContractError:
        raise
    except KeyError, TypeError, AttributeError, ValueError:
        raise ContractError(_INVALID) from None


def stock_retained_halts(cur, key, listed, sessions, cutoff):
    """Use the projection's revision rules, scoped to a single stock."""
    if not listed or not sessions:
        return []
    market, instrument = key
    rows = cur.execute(
        _HISTORY
        + " AND e->>'market'=%(market)s::text AND e->>'instrument'=%(instrument)s",
        dict(
            market=market,
            instrument=instrument,
            cutoff=cutoff,
            first=sessions[0].isoformat(),
            last=sessions[-1].isoformat(),
        ),
    ).fetchall()
    return _checked_halts(rows, {key: listed}, sessions, cutoff)


def halt_listings(cur, snapshot, history, memo):
    """Exact generations need only the listing episodes of visible halt codes.

    A scan already knows the visible directory IDs. Batch small sets in this
    snapshot only; never let a partial roster enter the full-members memo.
    """
    selected = snapshot["snapshot_id"]
    cached = memo.setdefault("halt_episodes", {})
    if selected not in cached:
        ids = memo.get("visible_directories", ())
        if selected not in ids or len(ids) > 8:
            ids = (selected,)
        keys = {(r["event"]["market"], r["event"]["instrument"]) for r in history.rows}
        require(
            bool(keys)
            and all(
                type(market) is int
                and market in (0, 1, 2)
                and re.fullmatch(r"[0-9]{6}", instrument)
                for market, instrument in keys
            ),
            _INVALID,
        )
        markets, instruments = zip(*keys, strict=True)
        rows = cur.execute(
            """
            SELECT /* weekly_halt_members */ m.snapshot_id, m.market, m.instrument,
                   m.evidence->'listing_date' AS listed
            FROM mdf_tdx_daily.p0_members m
            JOIN unnest(%s::smallint[], %s::text[]) k(market, instrument)
              USING (market, instrument)
            WHERE m.snapshot_id = ANY(%s::text[])
            """,
            (list(markets), list(instruments), list(ids)),
        ).fetchall()
        for sid in ids:
            cached[sid] = {}
        for row in rows:
            cached[row["snapshot_id"]][row["market"], row["instrument"]] = row["listed"]
    return cached[selected]


def with_retained_halts(
    cur, snapshot, sessions, cutoff, history=None, *, listings=None
):
    """Overlay visible exchange evidence without changing the selected roster."""
    details = snapshot["details"]
    if details.get("roster_kind") != "exchange_lifecycle":
        return snapshot
    instant(cutoff)
    require(_clock(snapshot["available_at"]) <= cutoff, _INVALID)
    if history is None:
        params = dict(
            cutoff=cutoff, first=sessions[0].isoformat(), last=sessions[-1].isoformat()
        )
        rows = cur.execute(_HISTORY, params).fetchall()
    else:
        require(
            history.connection is cur.connection and cutoff <= history.cutoff, _INVALID
        )
        rows = history.rows
    if listings is None:
        listings = {
            (m["market"], m["instrument"]): (m.get("evidence") or {}).get(
                "listing_date"
            )
            for m in snapshot["members"]
        }
    events = _checked_halts(rows, listings, sessions, cutoff)
    return dict(snapshot, details=dict(details, suspensions=events))
