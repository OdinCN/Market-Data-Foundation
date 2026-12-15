"""Synthetic stock-status publications exercised through local read/build paths."""

import json
from datetime import date, datetime, timedelta
from hashlib import sha256
from unittest.mock import MagicMock

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.historical.tdx_stock_weekly_daily import DailyStockWeekly
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import StockWeeklyProjector

WEEK = date(2020, 1, 6)
DAYS = [WEEK + timedelta(days=n) for n in range(7)]
BEFORE = datetime.fromisoformat("2020-01-12T23:59:59+08:00")
PUBLISHED = datetime.fromisoformat("2020-01-13T00:00:00+08:00")
CUTOFF = datetime.fromisoformat("2020-01-13T17:00:00+08:00")
KEY = (0, "000999")
EVIDENCE = dict(listing_date="2019-01-01", valid_through="2020-01-10")


def event(**fields):
    return dict(
        market=KEY[0],
        instrument=KEY[1],
        available_at="2020-01-11T17:00:00+08:00",
        evidence=dict(
            url="https://exchange.example/notice",
            path="/fixture-must-never-be-opened",
            sha256="a" * 64,
            received_at="2020-01-11T17:00:00+08:00",
            extra="allowed",
        ),
        **fields,
    )


@pytest.fixture
def bind(tmp_path, monkeypatch):
    def publish(*, suspensions=(), delisted=(), **extra):
        path = tmp_path / "synthetic.json"
        raw = json.dumps(
            dict(
                format="mdf.stock.exchange.v1",
                available_at=PUBLISHED.isoformat(),
                suspensions=list(suspensions),
                delisted=list(delisted),
            )
            | extra
        ).encode()
        path.write_bytes(raw)
        monkeypatch.setenv("MDF_TDX_STOCK_STATUS_FILE", str(path))
        monkeypatch.setenv("MDF_TDX_STOCK_STATUS_SHA256", sha256(raw).hexdigest())
        return path

    return publish


def test_disabled_has_no_file_io_and_partial_binding_fails(monkeypatch):
    from pathlib import Path

    def forbidden(*_):
        pytest.fail("unexpected file I/O")

    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_FILE", raising=False)
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_SHA256", raising=False)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert load_exchange_status(CUTOFF) is None
    monkeypatch.setenv("MDF_TDX_STOCK_STATUS_SHA256", "a" * 64)
    with pytest.raises(ContractError, match="binding_incomplete"):
        load_exchange_status(CUTOFF)


def test_file_digest_and_invalid_evidence_fail(bind):
    path = bind()
    assert load_exchange_status(CUTOFF) is not None
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ContractError, match="tdx_stock_status_digest"):
        load_exchange_status(CUTOFF)
    malformed = event(start="2020-01-07", end="2020-01-06")
    bind(suspensions=[malformed])
    with pytest.raises(ContractError, match="tdx_stock_status_invalid"):
        load_exchange_status(BEFORE)
    malformed["end"] = malformed["start"]
    malformed["evidence"]["received_at"] = "2020-01-07T08:00:00"
    bind(suspensions=[malformed])
    with pytest.raises(ContractError, match="tdx_stock_status_invalid"):
        load_exchange_status(CUTOFF)


def test_file_event_and_effective_clocks_and_listing_identity(bind):
    delayed = event(start="2020-01-09", end="2020-01-09")
    delayed["available_at"] = "2020-01-14T17:00:00+08:00"
    bind(
        suspensions=[
            event(start="2020-01-06", end="2020-01-07"),
            event(start="2020-01-13", end="2020-01-15"),
            delayed,
        ],
        delisted=[
            event(delist_date="2020-01-08"),
            event(delist_date="2020-02-01"),
        ],
    )
    old = load_exchange_status(BEFORE)
    assert old.suspensions(KEY, WEEK, date(2020, 1, 31)) == []
    assert old.lifecycle(KEY, EVIDENCE) is EVIDENCE
    status = load_exchange_status(CUTOFF)
    assert [
        (e["start"], e["end"]) for e in status.suspensions(KEY, WEEK, date(2020, 1, 31))
    ] == [
        ("2020-01-06", "2020-01-07"),
        ("2020-01-13", "2020-01-13"),
    ]
    assert status.lifecycle(KEY, EVIDENCE)["delist_date"] == "2020-01-08"
    assert (
        status.lifecycle(KEY, dict(EVIDENCE, delist_date="2020-01-07"))["delist_date"]
        == "2020-01-08"
    )
    assert (
        status.lifecycle(KEY, EVIDENCE, [dict(trading_day=date(2020, 1, 8), volume=1)])
        is EVIDENCE
    )
    for listing in ("2020-01-08", "2020-01-09"):
        relisted = dict(EVIDENCE, listing_date=listing)
        assert status.lifecycle(KEY, relisted) is relisted
    contradictory = load_exchange_status(
        datetime.fromisoformat("2020-02-02T17:00:00+08:00")
    )
    assert contradictory.lifecycle(KEY, EVIDENCE) is EVIDENCE
    assert "delist_date" not in EVIDENCE


def postgres_fixture(bars):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    cur = conn.cursor.return_value.__enter__.return_value
    cur.execute.return_value = cur
    cur.fetchall.side_effect = [bars, []]
    cur.fetchone.return_value = {"evidence": EVIDENCE}
    store = PgStore(lambda: conn)
    store.trading_calendar = lambda **_: dict(zip(DAYS, [True] * 5 + [False] * 2))
    return store, conn, cur


@pytest.mark.parametrize(
    ("rows", "last_halt", "state", "priced", "halted", "missing"),
    [
        ([], 10, "NO_TRADES", [], [6, 7, 8, 9, 10], []),
        ([(6, 0, 20), (7, 10, 0)], 8, "MISSING_DAILY_SESSIONS", [6, 7], [8], [9, 10]),
        ([(6, 10, 20)], 7, "COMPLETE_DAILY_EVIDENCE", [6], [7], []),
    ],
)
def test_single_stock_and_publication_use_same_evidence(
    bind, monkeypatch, rows, last_halt, state, priced, halted, missing
):
    delist = [event(delist_date="2020-01-08")] if last_halt == 7 else []
    bind(
        suspensions=[event(start="2020-01-06", end=f"2020-01-{last_halt:02}")],
        delisted=delist,
    )
    snapshot = dict(
        snapshot_id="synthetic",
        details={},
        members=[dict(market=KEY[0], instrument=KEY[1], evidence=EVIDENCE)],
    )
    bars = [
        dict(
            market=KEY[0],
            instrument=KEY[1],
            trading_day=date(2020, 1, day),
            open=1,
            high=2,
            low=1,
            close=2,
            volume=volume,
            amount=amount,
        )
        for day, volume, amount in rows
    ]
    store, _, _ = postgres_fixture(bars)
    query = dict(market=KEY[0], instrument=KEY[1], day=WEEK)
    before = DailyStockWeekly(store).query(as_of=BEFORE, **query)
    assert before["missing"]["total"] == 1
    store, conn, cur = postgres_fixture(bars)
    single = DailyStockWeekly(store).query(as_of=CUTOFF, **query)["rows"][0]
    cur.fetchall.side_effect = [bars]
    cur.fetchone.return_value = {"version": "new"}
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.tdx_kline_visibility.register",
        MagicMock(),
    )
    StockWeeklyProjector(store)._publish(
        conn, cur, WEEK, CUTOFF, {}, snapshot, DAYS[:5], set()
    )
    projected = cur.copy.return_value.__enter__.return_value.write_row.call_args.args[
        0
    ][-1].obj
    reconciliation = single["daily_reconciliation"]
    assert single["coverage_state"] == projected["state"] == state
    assert reconciliation["is_complete"] == projected["is_complete"]
    for field, days in (
        ("priced_sessions", priced),
        ("no_trade_sessions", halted),
        ("missing_sessions", missing),
    ):
        assert (
            reconciliation[field]
            == projected[field]
            == [f"2020-01-{day:02}" for day in days]
        )
    if delist:
        assert reconciliation["excluded_lifecycle_sessions"] == [
            "2020-01-08",
            "2020-01-09",
            "2020-01-10",
        ]


def test_refresh_reuses_an_existing_generation_without_reading_file(bind, monkeypatch):
    bind().write_bytes(b"tampered")
    store, _, cur = postgres_fixture([])
    cur.fetchone.side_effect = [
        dict(now=CUTOFF),
        dict(floor=BEFORE),
        dict(version="existing", source_cutoff=BEFORE, scope={}),
    ]
    projector = StockWeeklyProjector(store)
    monkeypatch.setattr(
        projector, "_context", lambda *a, **kw: ({}, {}, DAYS[:5], set())
    )
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.tdx_kline_visibility.seal",
        lambda *a: (CUTOFF,),
    )
    result = projector.refresh(WEEK)
    assert result["version"] == "existing" and result["source_cutoff"] == BEFORE


def test_latest_with_no_daily_bars_can_return_a_confirmed_empty_week(bind):
    bind(suspensions=[event(start="2020-01-06", end="2020-01-10")])
    query = dict(market=KEY[0], instrument=KEY[1], latest="true")
    store, _, _ = postgres_fixture([])
    assert DailyStockWeekly(store).query(as_of=BEFORE, **query)["rows"] == []
    store, _, _ = postgres_fixture([])
    (week,) = DailyStockWeekly(store).query(as_of=CUTOFF, **query)["rows"]
    assert week["week_start"] == WEEK and week["coverage_state"] == "NO_TRADES"


def test_status_reuses_validation_across_cutoffs_without_leaking_future_events(
    bind, monkeypatch
):
    from market_data_foundation.historical import tdx_stock_exchange_status as mod

    bind(
        suspensions=[event(start="2020-01-07", end="2020-01-09")],
        delisted=[event(delist_date="2020-01-10")],
    )
    current = load_exchange_status(CUTOFF)
    assert current.has_delistings and current.suspensions(KEY, WEEK, DAYS[4])

    def reject_reparse(*args, **kwargs):
        pytest.fail("reparsed unchanged status bytes")

    monkeypatch.setattr(mod, "_object", reject_reparse)
    prior = load_exchange_status(BEFORE)
    assert not prior.has_delistings
    assert not prior.suspensions(KEY, WEEK, DAYS[4])
    assert prior.lifecycle(KEY, EVIDENCE) is EVIDENCE
    assert current.has_delistings


def test_history_coverage_keeps_dated_roster_suspensions():
    store, _, cur = postgres_fixture([])
    retained = event(start="2020-01-07", end="2020-01-07")
    cur.fetchall.side_effect = [[dict(trading_day=WEEK)], [dict(evidence=retained)]]
    assert store.daily_history_coverage(
        market=KEY[0], instrument=KEY[1], start=WEEK, end=DAYS[4], as_of=CUTOFF
    ) == ({WEEK}, [retained])
    assert "p0_universes" in cur.execute.call_args.args[0]
    assert cur.execute.call_args.args[1]["cutoff"] == CUTOFF


def test_longer_query_does_not_reopen_a_previous_listing_week(bind):
    bind(delisted=[event(delist_date="2020-01-08")])

    def read(last):
        bars = [
            dict(
                market=KEY[0],
                instrument=KEY[1],
                trading_day=date(2020, 1, d),
                open=1,
                high=2,
                low=1,
                close=2,
                volume=1,
                amount=1,
            )
            for d in (6, 7, 13)
            if d <= last
        ]
        store, _, _ = postgres_fixture(bars)
        rows = DailyStockWeekly(store).query(
            market=KEY[0],
            instrument=KEY[1],
            start=WEEK,
            end=date(2020, 1, last),
            as_of=CUTOFF,
        )["rows"]
        return next(
            row["daily_reconciliation"]
            for row in rows
            if str(row["week_start"]) == "2020-01-06"
        )

    assert read(10) == read(13)
    assert read(13)["excluded_lifecycle_sessions"] == [
        "2020-01-08",
        "2020-01-09",
        "2020-01-10",
    ]


def test_explicit_status_rebuild_requires_visible_publication(bind, monkeypatch):
    bind(suspensions=[event(start="2020-01-09", end="2020-01-09")])
    store, _, cur = postgres_fixture([])
    projector = StockWeeklyProjector(store)
    monkeypatch.setattr(
        projector, "_context", lambda *a, **kw: ({}, {}, DAYS[:5], set())
    )
    monkeypatch.setattr(
        projector,
        "_generation",
        lambda *a, **kw: dict(version="old", source_cutoff=BEFORE),
    )
    publish = MagicMock(return_value="revised")
    monkeypatch.setattr(projector, "_publish", publish)
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.tdx_kline_visibility.seal",
        lambda *a: (CUTOFF,),
    )
    cur.fetchone.side_effect = [dict(now=CUTOFF), dict(floor=BEFORE)] * 2
    with pytest.raises(ContractError, match="tdx_stock_status_unpublished"):
        projector.refresh(WEEK, source_cutoff=BEFORE, rebuild_for_status=True)
    publish.assert_not_called()
    assert projector.refresh(WEEK, rebuild_for_status=True)["version"] == "revised"
    publish.assert_called_once()


@pytest.mark.parametrize("explicit", [False, True])
def test_original_binding_and_later_withdrawal(bind, monkeypatch, explicit):
    """Even a pinned directory cannot expose a withdrawn halt as current."""
    from market_data_foundation.storage import tdx_stock_weekly_derived as derived

    path = bind(suspensions=[event(start="2020-01-06", end="2020-01-10")])
    store, conn, cur = postgres_fixture([])
    projector = StockWeeklyProjector(store)
    scope = dict(
        snapshot_id="original",
        sessions=[str(d) for d in DAYS[:5]],
        pending_sessions=[],
    )
    snapshot = dict(
        snapshot_id="original",
        details={},
        members=[dict(market=KEY[0], instrument=KEY[1], evidence=EVIDENCE)],
    )
    context = scope, snapshot, DAYS[:5], set()
    cur.fetchone.return_value = {"version": "inserted"}
    monkeypatch.setattr(derived.tdx_kline_visibility, "register", MagicMock())
    version = projector._publish(conn, cur, WEEK, PUBLISHED, *context)
    stored = cur.execute.call_args_list[0].args[1][-1].obj
    assert stored.keys() == scope.keys() | {"_exchange"}
    assert stored["_exchange"]["roster"] and stored["_exchange"]["facts"]
    assert "_exchange" not in scope
    assert version == derived._version(
        [derived.FAMILY, str(WEEK), scope, PUBLISHED.isoformat()]
    )
    row = cur.copy.return_value.__enter__.return_value.write_row.call_args.args[0][-1]
    assert row.obj["state"] == "NO_TRADES"
    prior = dict(
        version=version,
        scope=scope,
        source_cutoff=PUBLISHED,
        exchange_binding=stored["_exchange"],
    )
    monkeypatch.setattr(projector, "_generation", lambda *a, **kw: prior)

    def select(cutoff, memo=None):
        return projector._selected_generation(
            conn, cur, WEEK, cutoff, context, allow_roster_reuse=not explicit, memo=memo
        )

    with monkeypatch.context() as patch:
        patch.setattr(type(path), "read_bytes", lambda *_: pytest.fail("file read"))
        path.write_bytes(b"broken")
        assert select(CUTOFF) == prior
        path.unlink()
        assert select(CUTOFF) == prior

    bind(available_at=CUTOFF.isoformat())
    assert select(CUTOFF - timedelta(microseconds=1)) == prior
    assert select(CUTOFF) is None
    path.write_bytes(b"broken replacement")
    memo = {}
    assert select(CUTOFF, memo) is None and memo["unbound_gap"]


def test_same_digest_cannot_hide_a_later_effective_halt(bind):
    from market_data_foundation.storage.tdx_stock_weekly_proof import PublishedStatus

    delayed = event(start="2020-01-07", end="2020-01-09")
    delayed["available_at"] = CUTOFF.isoformat()
    bind(suspensions=[delayed])
    status = load_exchange_status(PUBLISHED)
    publication = PublishedStatus.bind(
        dict(snapshot_id="original", members=[], details={}),
        dict(
            snapshot_id="original",
            sessions=list(map(str, DAYS[:5])),
            pending_sessions=[],
        ),
        status,
        DAYS[:5],
        PUBLISHED,
    )
    assert publication.current(DAYS[:5], CUTOFF - timedelta(microseconds=1))
    assert not publication.current(DAYS[:5], CUTOFF)


def test_legacy_exact_comparison_requires_committed_current_inputs(bind, monkeypatch):
    """A read can verify the old week, but only refresh can retain the comparison."""
    from market_data_foundation.storage import tdx_stock_weekly_derived as derived

    proof = derived.proof
    days = DAYS[:5]
    halt = event(start=str(days[0]), end=str(days[-1]))
    bind(suspensions=[halt])
    scope = dict(snapshot_id="old", sessions=list(map(str, days)), pending_sessions=[])
    snapshot = dict(
        snapshot_id="old",
        members=[dict(market=KEY[0], instrument=KEY[1], evidence=EVIDENCE)],
        details={},
    )
    exact = dict(
        version="old-week",
        source_cutoff=BEFORE,
        published_at=BEFORE,
        daily_key="original",
        scope=scope,
    )
    store, conn, cur = postgres_fixture([])
    projector = StockWeeklyProjector(store)
    monkeypatch.setattr(projector, "_generation", lambda *a, **kw: exact)
    monkeypatch.setattr(proof, "_FACTS", proof.OrderedDict())
    monkeypatch.setattr(proof, "proof_rosters", lambda *a: "headers")
    inputs = dict(issuer="local", member="seal", writable=True)

    def namespace(_, memo):
        memo["persistent_namespace"] = inputs["issuer"]
        memo["namespace"] = ("reader", "boot", 7, 8, inputs["writable"])
        return memo["namespace"]

    monkeypatch.setattr(proof, "proof_namespace", namespace)
    monkeypatch.setattr(proof, "_members", lambda *a: inputs["member"])
    (row,) = derived._stock_rows(
        snapshot,
        [],
        week_start=WEEK,
        sessions=days,
        pending=set(),
        cutoff=CUTOFF,
        exchange=load_exchange_status(CUTOFF),
    )
    assert row["state"] == "NO_TRADES"
    daily = MagicMock(return_value=[])
    monkeypatch.setattr(projector, "_daily_inputs", daily)
    receipt = None

    def select(sql, params):
        assert sql.lstrip().startswith("SELECT") and params == ("old-week",)
        if "stock_derived_weekly_bar" in sql:
            return [dict(market=KEY[0], instrument=KEY[1], result=row)]
        if "stock_derived_weekly_generation" in sql:
            cur.fetchone.return_value = dict(xid="10", tid="(0,7)")
        else:
            assert "stock_derived_weekly_proof" in sql
            cur.fetchone.return_value = receipt
        return cur

    cur.execute.side_effect = select

    def read(at, *, memo=None, pinned=False, replay=True):
        daily.reset_mock()
        result = projector._selected_generation(
            conn,
            cur,
            WEEK,
            at,
            (scope, snapshot, days, set()),
            allow_roster_reuse=not pinned,
            memo=memo,
        )
        assert daily.call_count == int(replay)
        return result

    assert read(CUTOFF) is exact
    memo = {}
    assert read(CUTOFF, memo=memo) is exact
    token, stamp = memo["proof_updates"]["old-week"]
    assert stamp == CUTOFF
    committed = CUTOFF + timedelta(seconds=3)
    receipt = dict(input_key=token, checked_at=stamp, committed=committed)
    assert read(committed - timedelta(microseconds=1)) is exact
    assert read(committed, replay=False) is exact
    assert read(committed, pinned=True, replay=False) is exact
    # Even a cross-roster certificate with identical weekly facts cannot
    # consume this receipt: no origin or default publication was established.
    cert = proof.certificate(
        cur,
        WEEK,
        exact,
        scope,
        load_exchange_status(committed),
        committed,
        {},
        store._calendar_table,
        days,
        snapshot=snapshot,
    )
    assert cert and not proof.proven(cur, cert, {}, committed)
    for source, field, change in (
        (inputs, "member", "new"),
        (inputs, "issuer", "other"),
        (inputs, "writable", False),
        (exact, "daily_key", "corrected"),
        (receipt, "committed", None),
        (receipt, "checked_at", CUTOFF - timedelta(seconds=1)),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(source, field, change)
            assert read(committed) is exact
    saved, receipt = receipt, None
    assert read(committed) is exact
    receipt = saved
    bind(suspensions=[halt], revision=2)
    assert read(committed) is exact
    bind(available_at=committed.isoformat())
    memo = {}
    assert read(committed, memo=memo) is None
    assert "proof_updates" not in memo
    assert read(committed, pinned=True) is None
