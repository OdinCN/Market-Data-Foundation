"""Open weeks may be reused by identity, never by inventing a future bar."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock

import pytest
import test_tdx_stock_weekly_derived as baseline

from market_data_foundation.storage import tdx_stock_weekly_derived as derived
from market_data_foundation.storage.tdx_p0 import PgStore

inspection = baseline.inspection
MON = date(2026, 12, 14)
DAYS = tuple(MON + timedelta(days=i) for i in range(5))
PENDING = set(DAYS[1:])
SOURCE = datetime(2026, 12, 14, 8, tzinfo=UTC)
PUBLISHED = SOURCE + timedelta(minutes=1)
CHANGED = PUBLISHED + timedelta(minutes=1)


def _member(code, listed="2020-01-01"):
    return dict(
        market=0,
        instrument=code,
        name="old",
        evidence=dict(listing_date=listed, valid_through=MON.isoformat()),
    )


def _rows(snapshot, daily):
    return list(
        derived._stock_rows(
            snapshot,
            daily,
            week_start=MON,
            sessions=DAYS,
            pending=PENDING,
            cutoff=SOURCE,
        )
    )


@pytest.fixture
def monday(monkeypatch, inspection):
    conn, cursor = inspection
    old = dict(snapshot_id="initial", details={}, members=[_member("000001")])
    new = deepcopy(old)
    new["snapshot_id"] = "later"
    new["members"][0]["name"] = "renamed"
    daily = [
        dict(
            market=0,
            instrument="000001",
            trading_day=MON,
            open=10,
            high=15,
            low=8,
            close=12,
            volume=4,
            amount=45,
        )
    ]
    retained = _rows(old, daily)

    class Store(PgStore):
        def trading_calendar(self, *, as_of, start, end):
            return {MON + timedelta(days=i): i < 5 for i in range(7)}

        def universe(self, snapshot_id=None, as_of=None, *, day, with_members=True):
            chosen = old if as_of < CHANGED else new
            if snapshot_id == old["snapshot_id"]:
                chosen = old
            return chosen if snapshot_id in (None, chosen["snapshot_id"]) else None

    monkeypatch.setattr(derived, "load_exchange_status", lambda cutoff: None)
    projector = derived.StockWeeklyProjector(Store(lambda: conn))
    scope = projector._context(MON, SOURCE, None, with_members=True)[0]
    generation = dict(
        scope=scope, version="original", source_cutoff=SOURCE, published_at=PUBLISHED
    )

    def execute(query, params=None):
        row, rows = None, []
        if "AS now" in query:
            row = dict(now=CHANGED)
        elif "AS floor" in query:
            row = dict(floor=SOURCE)
        elif (
            query in (derived.CURRENT_GENERATION, derived.ROSTER_REUSE_GENERATION)
            and params["cutoff"] >= PUBLISHED
        ):
            if query == derived.CURRENT_GENERATION:
                matches = params["context"] == derived._version([derived.FAMILY, scope])
            else:
                matches = params["snapshot"] != "initial" and params["scope"].obj == {
                    k: v for k, v in scope.items() if k != "snapshot_id"
                }
            if matches:
                row = generation
        elif "FROM versions" in query:
            rows = daily
        elif query.startswith("SELECT count(*)"):
            row = dict(total=len(retained))
        elif query.startswith(("SELECT result", "SELECT market,instrument,result")):
            rows = [
                dict(market=v["market"], instrument=v["instrument"], result=v)
                for v in retained
            ]
        elif query.startswith("SELECT week_start"):
            rows = [dict(week_start=MON)]
        result = MagicMock(
            **{"fetchone.return_value": row, "fetchall.return_value": rows}
        )
        result.__iter__.return_value = rows
        return result

    cursor.execute.side_effect = execute
    return projector, old, new, daily, retained, generation


def test_unbound_rollover_keeps_source_version_and_skips_republish(monday, monkeypatch):
    projector, old, new, daily, retained, generation = monday
    assert projector.read(MON, SOURCE) is None
    original = projector.read(MON, PUBLISHED)
    assert original["rows"] == retained
    [row] = original["rows"]
    assert row["pending_sessions"] == [d.isoformat() for d in DAYS[1:]]
    assert row["state"] == "WEEK_NOT_CLOSED"
    assert not row["is_complete"] and not row["membership_verified"]
    assert (
        row["missing_sessions"] == [] and row["source_trading_day"] == MON.isoformat()
    )
    assert projector.read(MON, CHANGED) == original
    assert projector.read(MON, CHANGED, snapshot_id=new["snapshot_id"]) is None
    monkeypatch.setattr(
        derived.tdx_kline_visibility, "seal", lambda *args: (PUBLISHED,)
    )
    publish = MagicMock()
    monkeypatch.setattr(projector, "_publish", publish)
    assert projector.refresh(MON) == generation
    assert projector.drain(limit=1) == []
    publish.assert_not_called()
    # After Tuesday closes the Monday scope cannot be selected.
    assert projector.read(MON, datetime(2026, 12, 15, 7, 5, tzinfo=UTC)) is None
    assert projector.read(MON, PUBLISHED) == original


@pytest.mark.parametrize(
    "change",
    ["unknown", "exit", "listing", "future_listing", "halt", "payload", "missing"],
)
def test_cold_rollover_needs_same_effective_inputs_and_output(monday, change):
    projector, old, new, daily, retained, _ = monday
    if change == "unknown":
        for entry in (old, new):
            entry["members"][0]["evidence"]["valid_through"] = "2026-12-13"
    elif change == "missing":
        daily.clear()
        retained[:] = _rows(old, daily)
        assert retained[0]["missing_sessions"] == [MON.isoformat()]
    elif change == "exit":
        new["members"][0]["evidence"]["delist_date"] = "2026-12-16"
    elif change in ("listing", "future_listing"):
        day = DAYS[0 if change == "listing" else 1]
        new["members"].append(_member("000321", day.isoformat()))
        [_, listing] = _rows(new, daily)
        assert listing["pending_sessions"] == [d.isoformat() for d in DAYS[1:]]
        assert listing["missing_sessions"] == ([MON.isoformat()] if day == MON else [])
        assert not listing["no_trade_sessions"] and not listing["priced_sessions"]
        assert all(
            listing[k] is None
            for k in ("open", "high", "low", "close", "amount", "volume")
        )
    elif change == "halt":
        new["details"]["suspensions"] = [
            dict(
                market=0,
                instrument="000001",
                start=MON.isoformat(),
                end=MON.isoformat(),
                available_at=CHANGED,
            )
        ]
    else:
        retained[0]["close"] += 1
    assert projector.read(MON, CHANGED) is None


@pytest.mark.parametrize(
    "state",
    [
        "default",
        "explicit",
        "missing",
        "unknown",
        "turnover",
        "empty",
        "incomplete",
        "closed_gap",
        "before_open",
    ],
)
def test_publication_binds_only_provable_default(monday, monkeypatch, state):
    projector, old, new, daily, retained, generation = monday
    pending, cutoff = PENDING, SOURCE
    if state == "missing":
        old["members"].append(_member("000321", MON.isoformat()))
    elif state == "closed_gap":
        pending, cutoff = set(), SOURCE + timedelta(days=4)
        old["members"][0]["evidence"]["valid_through"] = DAYS[-1].isoformat()
    elif state == "before_open":
        pending, cutoff = set(DAYS), SOURCE - timedelta(hours=8)
        daily.clear()
        assert derived._roster_inputs(old, DAYS, cutoff, None, pending=pending) is None
    elif state == "incomplete":
        daily[0]["close"] = None
    elif state == "unknown":
        old["members"][0]["evidence"]["valid_through"] = "2026-12-13"
    elif state == "turnover":
        daily[0]["amount"] = None
    elif state == "empty":
        old["members"].clear()
    status = MagicMock()
    monkeypatch.setattr(projector, "_daily_inputs", lambda *args: daily)
    monkeypatch.setattr(derived.proof, "publication_status", status)
    monkeypatch.setattr(derived.tdx_kline_visibility, "register", MagicMock())
    scope = dict(
        generation["scope"], pending_sessions=sorted(d.isoformat() for d in pending)
    )
    cur = MagicMock()
    projector._publish(
        MagicMock(),
        cur,
        MON,
        cutoff,
        scope,
        old,
        DAYS,
        pending,
        state != "explicit",
    )
    if state == "missing":
        copy = cur.copy.return_value.__enter__.return_value
        row = copy.write_row.call_args.args[0][-1].obj
        assert row["instrument"] == "000321"
        assert row["missing_sessions"] == [MON.isoformat()]
        assert row["pending_sessions"] == scope["pending_sessions"]
        assert not row["is_complete"] and row["close"] is None
    status.assert_called_once()
    assert status.call_args.kwargs["bind_default"] is (state in ("default", "missing"))
    assert status.call_args.kwargs["cutoff"] == cutoff
