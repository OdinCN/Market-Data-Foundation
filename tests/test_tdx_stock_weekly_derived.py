import json
import sys
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, call

import pytest
from psycopg import OperationalError

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_stock_exchange_status import (
    FORMAT,
    ExchangeStatus,
)
from market_data_foundation.historical.tdx_stock_weekly_daily import (
    stock_weekly_projection,
)
from market_data_foundation.storage.tdx_daily_pg import ARCHIVE_SOURCE
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    CURRENT_GENERATION,
    FAMILY,
    ROSTER_REUSE_GENERATION,
    StockWeeklyProjector,
    _stock_rows,
    _version,
)
from scripts import refresh_tdx_stock_derived_weekly as command


def test_known_zero_trade_placeholders_shrink_605255_ohlc_only():
    start = date(2026, 11, 16)
    sessions = tuple(start + timedelta(days=n) for n in range(5))
    cutoff = datetime(2026, 11, 21, tzinfo=UTC)
    snapshot = {
        "members": [
            {
                "market": 1,
                "instrument": "605255",
                "evidence": {"listing_date": "2020-01-01"},
            }
        ],
        "details": {
            "suspensions": [
                {
                    "market": 1,
                    "instrument": "605255",
                    "start": "2026-11-16",
                    "end": "2026-11-18",
                    "available_at": "2026-11-18T08:00:00+00:00",
                }
            ]
        },
    }
    values = [(73820,) * 4 + (0, 0)] * 3 + [
        (66440, 69980, 66440, 66440, 11950, 79793368000),
        (59800, 59800, 59800, 59800, 1412, 8443760000),
    ]
    fields = ("open", "high", "low", "close", "volume", "amount")
    rows = [
        dict(market=1, instrument="605255", trading_day=day, **dict(zip(fields, point)))
        for day, point in zip(sessions, values, strict=True)
    ]
    expected = (66440, 69980, 59800, 59800, 13362, 88237128000)

    (result,) = _stock_rows(
        snapshot,
        rows,
        week_start=start,
        sessions=sessions,
        pending=set(),
        cutoff=cutoff,
    )
    assert tuple(result[k] for k in fields) == expected
    assert result["observed_sessions"] == [day.isoformat() for day in sessions]
    assert result["priced_sessions"] == ["2026-11-19", "2026-11-20"]
    assert result["no_trade_sessions"] == ["2026-11-16", "2026-11-17", "2026-11-18"]
    assert result["missing_sessions"] == []
    assert result["is_complete"] is True
    assert result["membership_verified"] is False

    # A missing observation before the independent event is published is not a halt.
    (unresolved,) = _stock_rows(
        snapshot,
        rows[1:3],
        week_start=start,
        sessions=sessions,
        pending=set(sessions[3:]),
        cutoff=datetime(2026, 11, 18, 6, tzinfo=UTC),
    )
    assert unresolved["missing_sessions"] == ["2026-11-16"]
    assert unresolved["is_complete"] is False

    snapshot["members"][0]["evidence"] = {
        "listing_date": "2026-11-19",
        "valid_through": "2026-11-20",
    }
    (listed,) = _stock_rows(
        snapshot,
        rows[3:],
        week_start=start,
        sessions=sessions,
        pending=set(),
        cutoff=cutoff,
    )
    assert listed["missing_sessions"] == []
    assert listed["membership_verified"] is True
    assert listed["is_complete"] is True


@pytest.fixture
def inspection():
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = ("generation",)
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.execute.return_value = cursor
    return conn, cursor


def test_drain_cli_spends_limit_on_buildable_stale_weeks(
    monkeypatch, capsys, inspection
):
    conn, cursor = inspection
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    healthy, unavailable, disappeared, stale, older = (
        cutoff.date() - timedelta(weeks=i) for i in range(1, 6)
    )
    weeks = [healthy, unavailable, disappeared, stale, older]
    cursor.fetchall.return_value = [dict(week_start=week) for week in weeks]
    cursor.fetchone.side_effect = [
        dict(now=cutoff),
        dict(floor=cutoff),
        dict(version="current"),
        None,
        None,
        None,
        None,
        None,
        None,
    ]
    schema = "mdf_tdx_p0_test_0123456789ab"

    def store(*, calendar_schema):
        assert calendar_schema == schema
        return PgStore(lambda: conn, calendar_schema=calendar_schema)

    def context(self, week, as_of, snapshot_id, *, with_members, connection):
        assert (as_of, snapshot_id, with_members, connection) == (
            cutoff,
            None,
            False,
            conn,
        )
        conn.transaction.return_value.__exit__.assert_not_called()
        if week != unavailable:
            return (dict(snapshot_id="fixture", week=week.isoformat()), {}, (), set())

    refreshed = []

    def refresh(self, week):
        conn.transaction.return_value.__exit__.assert_called_once()
        conn.__exit__.assert_called_once()
        refreshed.append(week)
        if week != disappeared:
            return dict(version="rebuilt")

    monkeypatch.setattr(command, "PgStore", store)
    monkeypatch.setattr(StockWeeklyProjector, "_context", context)
    monkeypatch.setattr(StockWeeklyProjector, "refresh", refresh)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "refresh",
            "--dev-opt-in",
            "--calendar-schema",
            schema,
            "drain",
            "--limit",
            "1",
        ],
    )

    command.main()

    assert refreshed == [disappeared, stale]
    assert json.loads(capsys.readouterr().out) == [
        dict(week_start=stale.isoformat(), projection=dict(version="rebuilt"))
    ]
    queries = cursor.execute.call_args_list
    assert queries[:2] == [
        call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"),
        call("SELECT transaction_timestamp() AS now"),
    ]
    candidates, params = queries[3].args
    assert params == dict(cutoff=cutoff, archive=ARCHIVE_SOURCE)
    changes, published = candidates.rsplit("UNION", 1)
    assert changes.count("source <> %(archive)s") == 2
    assert "stock_derived_weekly_generation" in published
    assert "%(archive)s" not in published + CURRENT_GENERATION
    assert [query.args[0] for query in queries[4:]] == [CURRENT_GENERATION] + [
        CURRENT_GENERATION,
        ROSTER_REUSE_GENERATION,
    ] * 3
    assert [
        (query.args[1]["week"], query.args[1]["cutoff"])
        for query in queries[4:]
        if query.args[0] == CURRENT_GENERATION
    ] == [(week, cutoff) for week in (healthy, disappeared, stale, older)]


@pytest.mark.parametrize("state", ["uninstalled", "untracked", "empty"])
def test_drain_returns_empty_without_a_build(monkeypatch, inspection, state):
    conn, cursor = inspection
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    if state == "uninstalled":
        conn.execute.return_value.fetchone.return_value = (None,)
    cursor.fetchone.side_effect = [
        dict(now=cutoff),
        dict(floor=None if state == "untracked" else cutoff),
    ]
    cursor.fetchall.return_value = []
    projector = StockWeeklyProjector(PgStore(lambda: conn))
    refresh = MagicMock()
    monkeypatch.setattr(projector, "refresh", refresh)

    assert projector.drain() == []
    refresh.assert_not_called()


@pytest.fixture
def roster_rollover(monkeypatch, inspection):
    conn, cursor = inspection
    week = date(2021, 3, 1)
    sessions = tuple(week + timedelta(days=n) for n in range(5))
    changed = datetime(2021, 3, 16, tzinfo=UTC)
    floor = changed - timedelta(days=4)
    source = changed - timedelta(days=3)
    published = changed - timedelta(days=2)
    scope = dict(
        snapshot_id="original-roster",
        sessions=[day.isoformat() for day in sessions],
        pending_sessions=[],
        historical_membership="FIXTURE_INTERVALS",
    )
    original = dict(
        snapshot_id=scope["snapshot_id"],
        available_at=floor,
        details={"historical_membership": scope["historical_membership"]},
        members=[
            dict(
                market=1,
                instrument=instrument,
                name="original",
                evidence=dict(listing_date="2020-04-01", valid_through="2021-03-12"),
            )
            for instrument in ("600901", "600902")
        ],
    )
    current = deepcopy(original)
    current.update(snapshot_id="current-roster", available_at=changed)
    for member in current["members"]:
        member["name"] = "renamed"
        member["evidence"].update(valid_through="2021-03-16", receipt="new census")
    daily = [
        dict(
            market=1,
            instrument=member["instrument"],
            trading_day=day,
            open=10,
            high=15,
            low=8,
            close=12,
            volume=4,
            amount=45,
        )
        for member in original["members"]
        for day in sessions
    ]
    retained = [
        dict(market=row["market"], instrument=row["instrument"], result=row)
        for row in _stock_rows(
            original,
            daily,
            week_start=week,
            sessions=sessions,
            pending=set(),
            cutoff=source,
        )
    ]
    generation = dict(
        scope=scope,
        version="original-version",
        published_at=published,
        source_cutoff=source,
    )
    exact = _version([FAMILY, scope])
    state = dict(
        week=week,
        sessions=sessions,
        changed=changed,
        original=original,
        current=current,
        daily=daily,
        generation=generation,
        retained=retained,
        calendar={
            day: day in sessions for day in (week + timedelta(days=n) for n in range(7))
        },
        expected_floor=floor,
        correction=None,
    )

    class Store(PgStore):
        def trading_calendar(self, *, as_of, start, end):
            with self.connector() as connected:
                assert connected is conn
                assert (start, end) == (week, week + timedelta(days=6))
                calendar = (
                    state["calendar"]
                    if as_of >= changed
                    else {week + timedelta(days=n): n < 5 for n in range(7)}
                )
                return calendar.copy()

        def universe(self, snapshot_id=None, as_of=None, *, day, with_members=True):
            with self.connector() as connected:
                assert connected is conn
                snapshot = (
                    current
                    if snapshot_id == current["snapshot_id"]
                    or snapshot_id is None
                    and as_of >= changed
                    else original
                )
                if snapshot_id not in (None, snapshot["snapshot_id"]) or (
                    snapshot["available_at"] > as_of
                ):
                    return None
                value = snapshot.copy()
                if not with_members:
                    value.pop("members")
                return value

    def execute(query, params=None):
        row, rows = None, []
        if query == "SELECT transaction_timestamp() AS now":
            row = dict(now=changed)
        elif "AS floor" in query:
            row = dict(floor=state["expected_floor"])
        elif query in (CURRENT_GENERATION, ROSTER_REUSE_GENERATION):
            assert params["week"] == week
            cutoff = params["cutoff"]
            if query == CURRENT_GENERATION:
                context_matches = params["context"] == exact
            else:
                assert params["snapshot"] == current["snapshot_id"]
                context_matches = params["scope"].obj == {
                    name: value
                    for name, value in scope.items()
                    if name != "snapshot_id"
                }
            if (
                context_matches
                and state["expected_floor"] <= source
                and generation["published_at"] <= cutoff
                and source <= cutoff
                and (state["correction"] is None or state["correction"] > cutoff)
            ):
                row = generation
        elif "FROM versions" in query:
            assert params["cutoff"] >= changed
            assert params == dict(
                start=sessions[0],
                end=sessions[-1],
                cutoff=params["cutoff"],
                snapshot=current["snapshot_id"],
            )
            rows = daily
        elif "FROM mdf_tdx_daily.p0_members" in query:
            snapshots = {
                snapshot["snapshot_id"]: snapshot for snapshot in (original, current)
            }
            rows = [
                dict(
                    market=member["market"],
                    instrument=member["instrument"],
                    evidence={
                        field: member["evidence"].get(field)
                        for field in ("listing_date", "delist_date", "valid_through")
                    },
                )
                for member in snapshots[params[0]]["members"]
            ]
        elif query.startswith("SELECT market,instrument,result"):
            assert params == (generation["version"],)
            rows = (
                sorted(retained, key=lambda bar: (bar["market"], bar["instrument"]))
                if "ORDER BY market,instrument" in query
                else retained
            )
        elif query.startswith(("SELECT count(*)", "SELECT result")):
            assert params["version"] == generation["version"]
            visible = sorted(
                (bar for bar in retained if params["market"] in (None, bar["market"])),
                key=lambda bar: (bar["market"], bar["instrument"]),
            )
            row = dict(total=len(visible))
            rows = visible[params["offset"] : params["offset"] + params["limit"]]
        elif query.startswith("SELECT week_start"):
            rows = [dict(week_start=week)]
        result = MagicMock(
            **{"fetchone.return_value": row, "fetchall.return_value": rows}
        )
        result.__iter__.return_value = rows
        return result

    cursor.execute.side_effect = execute
    projector = StockWeeklyProjector(Store(lambda: conn))
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_FILE", raising=False)
    monkeypatch.delenv("MDF_TDX_STOCK_STATUS_SHA256", raising=False)
    return projector, state, cursor


@pytest.mark.parametrize("id_only", [False, True])
def test_default_reuses_original_identity_and_pages_at_roster_rollover(
    roster_rollover, id_only
):
    projector, state, cursor = roster_rollover
    week, cutoff = state["week"], state["changed"]
    if id_only:
        state["current"]["members"] = deepcopy(state["original"]["members"])
    before = cutoff - timedelta(microseconds=1)
    original = projector.read(week, before)
    assert original["total"] == 2
    assert projector.read(week, cutoff) == original
    for offset in range(2):
        page = projector.read(week, cutoff, market=1, offset=offset, limit=1)
        assert page["rows"] == [original["rows"][offset]]
        assert page["total"] == 2
        assert page["next_offset"] == (1 if offset == 0 else None)
        for key in (
            "scope",
            "version",
            "source_cutoff",
            "published_at",
            "provider_requests",
        ):
            assert page[key] == original[key]
    assert projector.read(week, cutoff, market=0)["total"] == 0
    assert projector.read(week, cutoff, snapshot_id="original-roster") == original
    assert projector.read(week, cutoff, snapshot_id="current-roster") is None
    assert projector.read(week, before, snapshot_id="current-roster") is None
    assert projector.read(week, cutoff, snapshot_id="missing-roster") is None
    presented = stock_weekly_projection(
        projector.read,
        dict(day=week, as_of=cutoff, market=1, offset=1, limit=1),
        cutoff,
    )
    assert presented["coverage"]["snapshot_id"] == original["scope"]["snapshot_id"]
    assert presented["projection_version"] == original["version"]
    assert presented["rows"][0]["available_at"] == original["published_at"]
    assert presented["rows"][0]["instrument"] == original["rows"][1]["instrument"]
    assert presented["total"] == 2 and presented["next_offset"] is None
    assert (
        sum("FROM versions" in query.args[0] for query in cursor.execute.call_args_list)
        == 1
    )


@pytest.mark.parametrize(
    "market,offset,limit",
    [(None, 0, 1), (None, 1, 1), (0, 0, 1), (1, 1, 1), (2, 0, 1), (None, 2, 1000)],
)
def test_cold_rollover_pages_the_compared_rows(roster_rollover, market, offset, limit):
    projector, state, cursor = roster_rollover
    week, cutoff = state["week"], state["changed"]
    # Keep the stored records out of page order across exchanges.
    for snapshot in (state["original"], state["current"]):
        snapshot["members"][-1].update(market=0, instrument="000002")
    for row in state["daily"]:
        if row["instrument"] == "600902":
            row.update(market=0, instrument="000002")
    stored = state["retained"][-1]
    stored.update(market=0, instrument="000002")
    stored["result"].update(market=0, instrument="000002")

    page = dict(market=market, offset=offset, limit=limit)
    original = projector.read(week, cutoff, snapshot_id="original-roster", **page)
    cursor.reset_mock()
    assert projector.read(week, cutoff, **page) == original
    queries = [query.args[0] for query in cursor.execute.call_args_list]
    assert (
        sum(query.startswith("SELECT market,instrument,result") for query in queries)
        == 1
    )
    assert not any(
        query.startswith(("SELECT count(*)", "SELECT result ")) for query in queries
    )


@pytest.mark.parametrize(
    "change",
    [
        "member_added",
        "member_removed",
        "member_code",
        "listing",
        "delisting",
        "unknown_eligibility",
        "same_unknown_eligibility",
        "historical_membership",
        "calendar",
        "suspension",
        "older_suspension",
        "correction",
        "unpublished",
        "untracked",
        "old_roster_future",
        "retained_mismatch",
        "retained_missing",
        "retained_extra",
        "retained_duplicate",
    ],
)
def test_default_rejects_non_equivalent_or_unavailable_generations(
    roster_rollover, change
):
    projector, state, _ = roster_rollover
    current, original = state["current"], state["original"]
    week, cutoff = state["week"], state["changed"]
    first_member = current["members"][0]
    evidence = first_member["evidence"]
    if change == "member_added":
        current["members"].append(dict(first_member, instrument="600903"))
    elif change == "member_removed":
        current["members"].pop()
    elif change == "member_code":
        first_member["instrument"] = "600903"
    elif change == "listing":
        evidence["listing_date"] = "2020-04-02"
    elif change == "delisting":
        evidence["delist_date"] = (week + timedelta(days=2)).isoformat()
    elif change in ("unknown_eligibility", "same_unknown_eligibility"):
        evidence["valid_through"] = week.isoformat()
        if change == "same_unknown_eligibility":
            original["members"][0]["evidence"]["valid_through"] = week.isoformat()
    elif change == "historical_membership":
        current["details"]["historical_membership"] = "UNKNOWN"
    elif change == "calendar":
        state["calendar"][week] = False
    elif change in ("suspension", "older_suspension"):
        roster = current if change == "suspension" else original
        roster["details"]["suspensions"] = [
            dict(
                market=first_member["market"],
                instrument=first_member["instrument"],
                start=week.isoformat(),
                end=week.isoformat(),
                available_at=(
                    cutoff if change == "suspension" else original["available_at"]
                ).isoformat(),
            )
        ]
    elif change == "correction":
        state["correction"] = cutoff
    elif change == "unpublished":
        state["generation"]["published_at"] = cutoff + timedelta(microseconds=1)
    elif change == "untracked":
        state["expected_floor"] = cutoff
    elif change == "old_roster_future":
        original["available_at"] = state["generation"]["source_cutoff"] + timedelta(
            microseconds=1
        )
    elif change == "retained_missing":
        state["retained"].pop()
    elif change == "retained_extra":
        extra = deepcopy(state["retained"][-1])
        extra["instrument"] = extra["result"]["instrument"] = "600903"
        state["retained"].append(extra)
    elif change == "retained_duplicate":
        state["retained"].append(deepcopy(state["retained"][-1]))
    else:
        state["retained"][-1]["result"]["no_trade_sessions"] = [week.isoformat()]

    assert projector.read(week, cutoff, market=0, limit=1) is None
    if change == "correction":
        assert projector.read(week, cutoff - timedelta(microseconds=1))["total"] == 2


def test_future_and_out_of_week_halts_do_not_change_current_eligibility(
    roster_rollover,
):
    projector, state, _ = roster_rollover
    week, cutoff = state["week"], state["changed"]
    state["current"]["details"]["suspensions"] = [
        dict(
            market=1,
            instrument="600901",
            start=week.isoformat(),
            end=week.isoformat(),
            available_at=(cutoff + timedelta(microseconds=1)).isoformat(),
        ),
        dict(
            market=1,
            instrument="600902",
            start="2021-03-12",
            end="2021-03-12",
            available_at=cutoff.isoformat(),
        ),
    ]
    assert projector.read(week, cutoff)["version"] == "original-version"
    assert projector.read(week, cutoff + timedelta(microseconds=1)) is None


@pytest.mark.parametrize("status", ["suspensions", "delisted"])
def test_exchange_status_change_invalidates_roster_reuse(
    roster_rollover, monkeypatch, status
):
    projector, state, _ = roster_rollover
    week, cutoff = state["week"], state["changed"]
    visible = cutoff + timedelta(microseconds=1)
    day = week.isoformat()
    event = dict(
        market=1,
        instrument=state["current"]["members"][0]["instrument"],
        available_at=visible.isoformat(),
        evidence=dict(
            url="https://example.test/status",
            path="fixture",
            sha256="a" * 64,
            received_at=visible.isoformat(),
        ),
        **(
            dict(start=day, end=day)
            if status == "suspensions"
            else dict(delist_date=day)
        ),
    )
    document = dict(
        format=FORMAT, available_at=cutoff.isoformat(), suspensions=[], delisted=[]
    )
    document[status].append(event)
    raw = json.dumps(document).encode()
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.load_exchange_status",
        lambda as_of: ExchangeStatus(raw, as_of),
    )

    assert projector.read(week, cutoff)["version"] == "original-version"
    assert projector.read(week, visible) is None


def test_pinned_refresh_cannot_displace_the_default_comparison(
    roster_rollover, monkeypatch
):
    from market_data_foundation.storage import tdx_stock_weekly_derived as derived

    projector, state, cursor = roster_rollover
    week, cutoff, generation = state["week"], state["changed"], state["generation"]
    original = generation["scope"]["snapshot_id"]
    document = dict(
        format=FORMAT, available_at=cutoff.isoformat(), suspensions=[], delisted=[]
    )
    raw = json.dumps(document).encode()
    monkeypatch.setattr(
        derived, "load_exchange_status", lambda at: ExchangeStatus(raw, at)
    )
    monkeypatch.setattr(
        derived.tdx_kline_visibility, "seal", lambda *_: (generation["published_at"],)
    )

    # Simulate the one persisted comparison slot per version. Selection,
    # strict replay, paging and the choice to queue an update are real.
    proof = derived.proof
    namespace = ("local", 1, 2, True)

    def identify(_, memo):
        memo.update(namespace=namespace, persistent_namespace="local")
        return namespace

    monkeypatch.setattr(proof, "proof_namespace", identify)
    cert = (1, namespace, generation["version"], "default", None)
    monkeypatch.setattr(proof, "certificate", lambda *a, **kw: cert)
    slot = dict(input_key="default", checked_at=cutoff, committed=cutoff)
    execute = cursor.execute.side_effect

    def query(sql, params=None):
        if sql == "SELECT transaction_timestamp() AS now":
            return MagicMock(**{"fetchone.return_value": {"now": after}})
        if "FROM mdf_tdx_daily.stock_derived_weekly_proof" in sql:
            assert params == (generation["version"],)
            return MagicMock(**{"fetchone.return_value": slot})
        return execute(sql, params)

    cursor.execute.side_effect = query
    daily = MagicMock(return_value=state["daily"])
    monkeypatch.setattr(StockWeeklyProjector, "_daily_inputs", daily)
    assert projector.read(week, cutoff, snapshot_id=original)["total"] == 2
    daily.assert_called_once()
    for offset in (0, 1):
        after = cutoff + timedelta(seconds=offset + 1)
        daily.reset_mock()
        assert projector.refresh(week, snapshot_id=original) == generation
        daily.assert_called_once()
        cursor.executemany.assert_not_called()
        page = projector.read(week, after, offset=offset, limit=1)
        assert page["version"] == generation["version"] and page["total"] == 2
        assert page["rows"] == [state["retained"][offset]["result"]]
        daily.assert_called_once()

    # Neither a stale key nor an absent comparison is a free pass.
    for slot in (dict(input_key="stale"), None):
        daily.reset_mock()
        assert StockWeeklyProjector(projector.store).read(week, cutoff)["total"] == 2
        daily.assert_called_once()


def test_refresh_disconnect_before_seal_preserves_failure(
    roster_rollover, inspection, monkeypatch
):
    from market_data_foundation.storage import tdx_stock_weekly_derived as derived

    projector, state, _ = roster_rollover
    conn, _ = inspection
    conn.closed = False
    lost = ConnectionError("lost before seal")

    def interrupt(connection, *_):
        assert connection is conn
        connection.closed = True
        connection.transaction.side_effect = OperationalError("connection closed")
        raise lost

    monkeypatch.setattr(derived.tdx_kline_visibility, "seal", interrupt)
    with pytest.raises(ConnectionError) as caught:
        projector.refresh(state["week"])
    assert caught.value is lost
    assert conn.transaction.call_count == 2  # acquire and build, no new transaction
    conn.__exit__.assert_called_once()


@pytest.mark.parametrize("fail", [False, True])
def test_builder_releases_live_session_lock_once(inspection, fail):
    conn, _ = inspection
    conn.closed = False
    conn.execute.return_value.fetchone.return_value = (True,)
    week = date(2026, 11, 9)
    key = (week.toordinal(),)
    primary = ValueError("build")

    if fail:
        with pytest.raises(ValueError) as caught:
            with StockWeeklyProjector._builder(conn, week):
                raise primary
        assert caught.value is primary
    else:
        with StockWeeklyProjector._builder(conn, week):
            pass
    assert conn.execute.call_args_list == [
        call("SET LOCAL lock_timeout='5s'"),
        call("SELECT pg_advisory_lock(721606,%s)", key),
        call("SELECT pg_advisory_unlock(721606,%s)", key),
    ]
    assert conn.transaction.call_count == 2


def test_builder_preserves_primary_and_reports_secondary_unlock_error(inspection):
    conn, _ = inspection
    conn.closed = False
    primary, cause = ValueError("build"), OSError("source")
    cleanup = OperationalError("private details")
    with pytest.raises(ValueError) as caught:
        with StockWeeklyProjector._builder(conn, date(2026, 11, 9)):
            conn.execute.side_effect = cleanup
            raise primary from cause
    assert caught.value is primary and primary.__cause__ is cause
    assert primary.weekly_unlock_error is cleanup
    assert primary.__notes__ == ["tdx_stock_weekly_unlock_failed: OperationalError"]


def test_builder_propagates_standalone_unlock_failure(inspection):
    conn, _ = inspection
    conn.closed = False
    error = OperationalError("unlock")
    with pytest.raises(OperationalError) as caught:
        with StockWeeklyProjector._builder(conn, date(2026, 11, 9)):
            conn.transaction.side_effect = error
    assert caught.value is error


def test_builder_rejects_unowned_lock_on_exit(inspection):
    conn, _ = inspection
    conn.closed = False
    conn.execute.return_value.fetchone.return_value = (False,)
    with pytest.raises(ContractError, match="tdx_stock_weekly_unlock_failed"):
        with StockWeeklyProjector._builder(conn, date(2026, 11, 9)):
            pass


def test_refresh_and_drain_share_default_roster_proof(roster_rollover, monkeypatch):
    projector, state, _ = roster_rollover
    week, cutoff = state["week"], state["changed"]
    generation = state["generation"]
    publish = MagicMock(return_value="replacement")
    monkeypatch.setattr(projector, "_publish", publish)
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.tdx_kline_visibility.seal",
        lambda *args: (
            generation["published_at"] if args[-1] == generation["version"] else cutoff,
        ),
    )
    assert projector.drain(limit=1) == []
    assert projector.refresh(week) == generation
    publish.assert_not_called()
    assert projector.refresh(week, snapshot_id="original-roster") == generation
    publish.assert_not_called()
    explicit = projector.refresh(week, snapshot_id="current-roster")
    assert explicit["scope"]["snapshot_id"] == "current-roster"
    assert explicit["version"] == "replacement"
    publish.assert_called_once()
    publish.reset_mock()
    state["correction"] = cutoff
    assert projector.read(week, cutoff) is None
    [receipt] = projector.drain(limit=1)
    assert receipt["projection"] == explicit
    publish.assert_called_once()


def test_later_exchange_confirmation_must_match_published_no_trade(
    roster_rollover, monkeypatch
):
    projector, state, _ = roster_rollover
    week, cutoff = state["week"], state["changed"]
    event = dict(
        market=1,
        instrument="600901",
        start=week.isoformat(),
        end=week.isoformat(),
        available_at=cutoff.isoformat(),
        evidence=dict(
            url="https://example.test/report",
            path="fixture",
            sha256="a" * 64,
            received_at=cutoff.isoformat(),
        ),
    )
    raw = json.dumps(
        dict(
            format=FORMAT,
            available_at=cutoff.isoformat(),
            suspensions=[event],
            delisted=[],
        )
    ).encode()
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.load_exchange_status",
        lambda as_of: ExchangeStatus(raw, as_of),
    )
    state["daily"].pop(0)
    assert projector.read(week, cutoff) is None
    original = state["original"]
    rows = list(
        _stock_rows(
            original,
            state["daily"],
            week_start=week,
            sessions=state["sessions"],
            pending=set(),
            cutoff=cutoff,
            exchange=ExchangeStatus(raw, cutoff),
        )
    )
    assert rows[0]["no_trade_sessions"] == [week.isoformat()]
    state["retained"][0]["result"] = rows[0]
    assert projector.read(week, cutoff)["version"] == "original-version"
    assert projector.read(week, cutoff, snapshot_id="current-roster") is None
    assert (
        projector.read(week, cutoff - timedelta(microseconds=1))["rows"][0] == rows[0]
    )


@pytest.mark.parametrize("positive_after_endpoint", [False, True])
def test_replay_checks_daily_activity_against_exchange_endpoint(
    roster_rollover, monkeypatch, positive_after_endpoint
):
    projector, state, _ = roster_rollover
    week, cutoff = state["week"], state["changed"]
    source_cutoff = state["generation"]["source_cutoff"]
    endpoint = state["sessions"][-2]
    stamp = source_cutoff.isoformat()
    raw = json.dumps(
        dict(
            format=FORMAT,
            available_at=stamp,
            suspensions=[],
            delisted=[
                dict(
                    market=1,
                    instrument="600901",
                    delist_date=endpoint.isoformat(),
                    available_at=stamp,
                    evidence=dict(
                        url="https://example.test/report",
                        path="fixture",
                        sha256="a" * 64,
                        received_at=stamp,
                    ),
                )
            ],
        )
    ).encode()
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_weekly_derived.load_exchange_status",
        lambda as_of: ExchangeStatus(raw, as_of),
    )
    if not positive_after_endpoint:
        for row in state["daily"]:
            if row["instrument"] == "600901" and row["trading_day"] >= endpoint:
                row.update(volume=0, amount=0)
    retained = list(
        _stock_rows(
            state["original"],
            state["daily"],
            week_start=week,
            sessions=state["sessions"],
            pending=set(),
            cutoff=source_cutoff,
            exchange=ExchangeStatus(raw, source_cutoff),
        )
    )
    assert (
        endpoint.isoformat() in retained[0]["priced_sessions"]
    ) is positive_after_endpoint
    for stored, row in zip(state["retained"], retained, strict=True):
        stored["result"] = row

    original = projector.read(week, cutoff, snapshot_id="original-roster")
    assert projector.read(week, cutoff) == original
