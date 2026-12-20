"""Read-only, day-specific stock eligibility, distinct from price observations.

A selected exchange census is a complete market denominator only for its own
date. A listing/termination can exclude an individual before/after its episode,
but a later current directory or a trade cannot backfill the market or a stock.
"""

from collections import Counter
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.tdx_p0_roster import a_share, is_star_cdr
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.historical.tdx_weekly_aggregate import (
    stock_no_trade_placeholder,
)

MARKETS = (0, 1, 2)
ZONE = ZoneInfo("Asia/Shanghai")
_UNIVERSE = "EXCHANGE_CURRENT_AND_TERMINATED"


def _stamp(value):
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    require(isinstance(result, datetime), "tdx_research_evidence_clock")
    instant(result)
    return result


def _key(row):
    return row["market"], row["instrument"]


def _index(rows):
    result = {}
    for row in rows:
        key = _key(row)
        require(
            type(key[0]) is int
            and key[0] in MARKETS
            and isinstance(key[1], str)
            and len(key[1]) == 6
            and key[1].isascii()
            and key[1].isdigit()
            and key not in result,
            "tdx_research_duplicate_or_invalid_identity",
        )
        if a_share(*key):  # The benchmark has its own index data family.
            result[key] = row
    return result


def _proof(evidence, cutoff):
    digest = evidence.get("sha256")
    return (
        isinstance(digest, str)
        and len(digest) == 64
        and all(c in "0123456789abcdefABCDEF" for c in digest)
        and bool(evidence.get("received_at"))
        and _stamp(evidence["received_at"]) <= cutoff
    )


def _membership(key, evidence, day, *, census, cutoff):
    """Return membership, reason, proven listing episode, and evidence digest."""
    code_day = day.isoformat()
    if not _proof(evidence, cutoff) or evidence.get("provider_current"):
        return None, "identity_unverified", None, None
    listed, ended = evidence.get("listing_date"), evidence.get("delist_date")
    through = evidence.get("valid_through")
    sha = evidence["sha256"]
    if not listed:
        return None, "listing_unverified", None, sha
    date.fromisoformat(listed)
    if ended:
        require(listed < ended, "tdx_research_lifecycle_order")
        date.fromisoformat(ended)
    if code_day < listed:
        return False, "before_listing", listed, sha
    if ended and code_day >= ended:
        return False, "delisted", listed, sha
    if is_star_cdr(*key) and not (
        evidence.get("listing_board") == "STAR"
        and evidence.get("security_type") == "CDR"
        or evidence.get("kind") == "sh_star"
    ):
        return None, "cdr_board_unverified", listed, sha
    if census and through == code_day:
        return True, "dated_exchange_census", listed, sha
    # A dated retained *member* proof may survive a partial market publication.
    # A future census with valid_through merely spanning this day is not such proof.
    kind = evidence.get("kind", "")
    same_venue = (
        key[0] == 0
        and kind == "sz_current"
        or key[0] == 1
        and kind in {"sh_main", "sh_star"}
        or key[0] == 2
        and (kind == f"bj_listed_{key[1]}" or kind.startswith("bj_current_page_"))
    )
    if through == code_day and same_venue:
        return True, "dated_exchange_member", listed, sha
    # A separate explicit termination and listing date can bound a retrospectively
    # reconstructed episode without claiming a dated whole-market enumeration.
    prior = evidence.get("listing_evidence") or {}
    if ended and listed <= code_day < ended and _proof(prior, cutoff):
        return True, "reconstructed_listing_interval", listed, sha
    return None, "dated_membership_unverified", listed, sha


def _price(bar):
    if bar is None:
        return "absent"
    if stock_no_trade_placeholder(bar):
        return "placeholder"
    values = [bar.get(k) for k in ("open", "high", "low", "close")]
    qty = [bar.get(k) for k in ("volume", "amount")]
    if (
        all(type(v) is int and v > 0 for v in values)
        and values[2]
        <= min(values[0], values[3])
        <= max(values[0], values[3])
        <= values[1]
        and all(type(v) is int and v >= 0 for v in qty)
        and all(v > 0 for v in qty)
    ):
        return "trade"
    return "invalid"


def _state(eligible, basis, opened, halted, price):
    if opened is False:
        return (
            ("CONFLICT", "trade_on_closed_market")
            if price == "trade"
            else ("CLOSED", "market_closed")
        )
    if eligible is False:
        return ("INELIGIBLE", basis)
    if eligible is None:
        return ("UNVERIFIED", basis)
    if opened is None:
        return ("UNVERIFIED", "calendar_unverified")
    if halted:
        if price in ("trade", "invalid"):
            return ("CONFLICT", "halt_price_conflict")
        return ("SUSPENDED", "confirmed_full_day_suspension")
    return {
        "absent": ("MISSING_PRICE", "expected_no_observation"),
        "placeholder": ("SOURCE_PLACEHOLDER", "zero_turnover_placeholder"),
        "invalid": ("MISSING_PRICE", "invalid_price_or_turnover"),
        "trade": ("TRADED", "observed_trade"),
    }[price]


def _summarize(rows, market, market_info, *, dated, opened):
    records = [r for r in rows if r["market"] == market]
    n = sum(r["eligible"] is True for r in records)
    count = market_info.get("current_count")
    match = type(count) is int and count >= 0 and count == n
    enum = dated and match
    denominator = n if enum and opened is True else 0 if opened is False else None

    def delta(row):
        return {
            k: row[k]
            for k in ("day", "market", "instrument", "expected", "state", "reason")
        }

    return dict(
        market=market,
        calendar_open=opened,
        roster_enumerated=enum,
        denominator=denominator,
        denominator_verified=denominator is not None,
        limitation=(
            "calendar_unverified"
            if opened is None
            else None
            if denominator is not None
            else "roster_count_mismatch"
            if dated
            else "dated_market_census_unverified"
        ),
        known_eligible=n,
        observed=sum(r["observed"] for r in records),
        priced=sum(r["priced"] for r in records),
        expected_minus_observed=[
            delta(r) for r in records if r["expected"] is True and not r["observed"]
        ],
        observed_minus_expected=[
            delta(r) for r in records if r["expected"] is not True and r["observed"]
        ],
        states=dict(sorted(Counter(r["state"] for r in records).items())),
    )


def research_day(
    day, *, as_of, snapshot, bars, calendar, halts=(), identities=(), exchange=None
):
    """Classify actual stock rows without inferring membership from observations.

    calendar is market -> bool/None; halts are already revision-resolved by the
    store. observed means row present (including no-trade placeholders). priced
    means usable for the eligible, open session; raw_close is kept separately.
    """
    instant(as_of)
    require(
        type(day) is date and day <= as_of.astimezone(ZONE).date(),
        "tdx_research_future_day",
    )
    value = snapshot or {}
    if snapshot is not None:
        require(
            bool(value.get("snapshot_id")) and _stamp(value["available_at"]) <= as_of,
            "tdx_research_roster_cutoff",
        )
    roster_clock = _stamp(value["available_at"]) if snapshot else as_of
    details = value.get("details", {})
    observed = _index(bars)
    for row in observed.values():
        require(
            str(row["trading_day"]) == day.isoformat(), "tdx_research_observation_day"
        )
        for clock in ("available_at", "received_at"):
            if row.get(clock) is not None:
                require(_stamp(row[clock]) <= as_of, "tdx_research_observation_cutoff")
    members = _index(value.get("members", ()))
    extra = _index({"market": m, "instrument": i} for m, i in identities)
    scopes = {s["market"]: s for s in details.get("markets", ())}
    require(
        len(scopes) == len(details.get("markets", ())), "tdx_research_duplicate_market"
    )
    official = details.get("roster_kind") == "exchange_lifecycle"
    dated = {
        m: official
        and s.get("state") == "COMPLETE"
        and s.get("enumeration") == _UNIVERSE
        and s.get("enumeration_from") == s.get("enumeration_through") == day.isoformat()
        for m, s in scopes.items()
    }
    stopped = {
        _key(e)
        for e in halts
        if e["start"] <= day.isoformat() <= e["end"]
        and _stamp(e["available_at"]) <= as_of
    }
    rows = []
    for key in sorted(members.keys() | observed.keys() | extra.keys()):
        market, code = key
        bar = observed.get(key)
        evidence = (members.get(key, {}).get("evidence") or {}) if official else {}
        if exchange is not None:
            evidence = exchange.lifecycle(key, evidence, [bar] if bar else []) or {}
        eligible, basis, listed, sha = _membership(
            key, evidence, day, census=dated.get(market, False), cutoff=roster_clock
        )
        if bar is None and key not in extra and eligible is not True:
            continue
        opened = calendar.get(market)
        require(type(opened) is bool or opened is None, "tdx_research_calendar_state")
        halted = key in stopped or bool(
            exchange is not None
            and listed
            and any(
                event["start"] >= listed
                for event in exchange.suspensions(key, day, day)
            )
        )
        price = _price(bar)
        state, reason = _state(eligible, basis, opened, halted, price)
        if state == "TRADED":
            close_reason = bar.get("close_unverified_reason")
            receipt = bar.get("received_at")
            if not receipt or _stamp(receipt) < datetime.combine(day, time(15), ZONE):
                close_reason = close_reason or "NO_AFTER_CLOSE_OBSERVATION"
            if close_reason:
                state, reason = "UNVERIFIED", close_reason
        priced = state == "TRADED"
        expected = (
            False
            if opened is False or eligible is False
            else eligible
            if opened is True
            else None
        )
        rows.append(
            dict(
                day=day.isoformat(),
                market=market,
                instrument=code,
                eligible=eligible,
                expected=expected,
                security_type=(
                    "STAR_CDR"
                    if is_star_cdr(market, code) and eligible is True
                    else "A_SHARE"
                    if eligible is True
                    else None
                ),
                membership_basis=basis,
                listing_date=listed,
                identity_evidence_sha256=sha,
                observed=bar is not None,
                priced=priced,
                close=bar["close"] if priced else None,
                raw_close=bar.get("close") if bar else None,
                state=state,
                reason=reason,
                price_state=price,
                calendar_open=opened,
                confirmed_halt=halted,
            )
        )
    markets = [
        _summarize(
            rows,
            m,
            scopes.get(m, {}),
            dated=dated.get(m, False),
            opened=calendar.get(m),
        )
        for m in MARKETS
    ]
    return dict(
        day=day.isoformat(),
        as_of=as_of.isoformat(),
        snapshot_id=value.get("snapshot_id"),
        roster_available_at=_stamp(value["available_at"]).isoformat()
        if value
        else None,
        exchange_status_version=exchange.sha256 if exchange else None,
        rows=rows,
        markets=markets,
        market_coverage_complete=all(m["denominator_verified"] for m in markets),
    )


def status_version(as_of):
    """Visible publication; a later cutoff can cross an intra-file event clock."""
    exchange = load_exchange_status(as_of)
    return exchange.sha256 if exchange else None


def _day_calendar(cur, snapshot, day, cutoff):
    """Keep each venue's published schedule and its visibility, not price activity."""
    iso = day.isoformat()
    choices = {}

    def add(record, sid, published):
        if record["day"] != iso:
            return
        m = record["market"]
        stamp = _stamp(record["available_at"])
        if stamp > min(_stamp(published), cutoff):
            return
        opened = record["is_open"]
        require(
            type(m) is int and m in MARKETS and type(opened) is bool,
            "tdx_research_calendar_invalid",
        )
        prior = choices.get(m)
        if prior is not None:
            require(prior[0] == opened, "tdx_research_calendar_conflict")
            return
        proof = record.get("evidence") or {}
        choices[m] = (
            opened,
            dict(
                snapshot_id=sid,
                published_at=_stamp(published).isoformat(),
                source=proof.get("kind"),
                source_sha256=proof.get("sha256"),
                available_at=stamp.isoformat(),
            ),
        )

    if snapshot and snapshot["details"].get("roster_kind") == "exchange_lifecycle":
        for record in snapshot["details"].get("calendar", []):
            add(record, snapshot["snapshot_id"], snapshot["available_at"])

    # Some exchange publications contain only one venue's year file. Look up
    # the most recently visible dated schedule for each still-missing venue;
    # never substitute the Shanghai or government timetable for the other two.
    missing = [str(m) for m in MARKETS if m not in choices]
    if missing:
        for row in cur.execute(
            """
            SELECT DISTINCT ON (e->>'market') u.snapshot_id,u.available_at,e AS record
            FROM mdf_tdx_daily.p0_universes u
            CROSS JOIN LATERAL jsonb_array_elements(CASE
                WHEN jsonb_typeof(u.details->'calendar')='array'
                THEN u.details->'calendar'
                ELSE '[]'::jsonb END) e
            WHERE u.available_at<=%s AND u.details->>'roster_kind'='exchange_lifecycle'
              AND e->>'day'=%s AND e->>'market'=ANY(%s::text[])
              AND (e->>'available_at')::timestamptz<=u.available_at
            ORDER BY e->>'market',(e->>'available_at')::timestamptz DESC,
                     u.available_at DESC,u.snapshot_id DESC
            """,
            (cutoff, iso, missing),
        ):
            add(row["record"], row["snapshot_id"], row["available_at"])
    return {m: v[0] for m, v in choices.items()}, {m: v[1] for m, v in choices.items()}


def day_facts(conn, *, day, as_of, observations, identities=(), snapshot_id=None):
    """Read on the caller’s repeatable-read, read-only connection only."""
    from psycopg.rows import dict_row

    from market_data_foundation.storage.tdx_p0 import PgStore
    from market_data_foundation.storage.tdx_stock_weekly_halts import (
        with_retained_halts,
    )

    store = PgStore().on_connection(conn)
    snapshot = store.universe(snapshot_id=snapshot_id, as_of=as_of, day=day)
    require(
        snapshot_id is None or snapshot is not None,
        "tdx_research_fixed_roster_unavailable",
    )
    halts = ()
    with conn.cursor(row_factory=dict_row) as cur:
        calendar, proofs = _day_calendar(cur, snapshot, day, as_of)
        if snapshot and snapshot["details"].get("roster_kind") == "exchange_lifecycle":
            evidence = with_retained_halts(cur, snapshot, [day], as_of)
            halts = evidence["details"].get("suspensions", ())
    result = research_day(
        day,
        as_of=as_of,
        snapshot=snapshot,
        bars=observations,
        calendar=calendar,
        halts=halts,
        identities=identities,
        exchange=load_exchange_status(as_of),
    )
    for market in result["markets"]:
        market["calendar_evidence"] = proofs.get(market["market"])
    return result
