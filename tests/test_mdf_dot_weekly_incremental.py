"""Stock-weekly notifications use changes, not the identity of a new job."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_data_foundation.storage import tdx_stock_weekly_refresh as refresh

MONDAY = date(2025, 12, 29)
FIRST = MONDAY - timedelta(days=7)
DAY = timedelta(days=1)
CLOSE = datetime(2025, 12, 29, 7, 5, tzinfo=UTC)
TICK = timedelta(microseconds=1)


def roster_calendar(closed):
    def trading_calendar(*, as_of, start, end):
        return {
            day: day.weekday() < 5 and day not in closed
            for day in (start + n * DAY for n in range((end - start).days + 1))
        }

    return SimpleNamespace(
        _calendar_table="fixture.p0_trading_calendar",
        on_connection=lambda _: SimpleNamespace(trading_calendar=trading_calendar),
    )


@pytest.fixture
def notices(monkeypatch):
    closed = set()
    source = ["instance-A", "rosters", "exchange"]
    receipts = {
        week: dict(
            week_start=week,
            generations=b"guard",
            daily=b"change",
            uncertain=False,
            unsealed=[],
        )
        for week in (FIRST, MONDAY)
    }
    monkeypatch.setattr(refresh, "_VERIFIED", {})
    monkeypatch.setattr(refresh, "_proof_scope", lambda *args: tuple(source))

    def changes(cutoff=CLOSE - TICK):
        keys = refresh.inspection_keys(
            roster_calendar(closed),
            None,
            None,
            receipts.values(),
            cutoff,
            CLOSE - 10 * DAY,
            {},
        )
        return {
            week: keys.get(week)
            for week in receipts
            if not refresh.already_checked(keys.get(week))
        }

    first = changes()
    assert set(first) == {FIRST, MONDAY}
    refresh.remember_checked(first.values())
    assert changes() == {}
    return changes, closed, source, receipts


def test_cross_year_session_close_and_single_holiday(notices):
    changes, closed, _, _ = notices
    assert set(changes(CLOSE)) == {MONDAY}
    assert set(changes(CLOSE + TICK)) == {MONDAY}
    assert changes(CLOSE - 2 * TICK) == {}
    closed.add(FIRST + 2 * DAY)
    assert set(changes()) == {FIRST}
    assert set(changes(CLOSE)) == {FIRST, MONDAY}


@pytest.mark.parametrize(
    ("field", "revision"),
    [
        ("daily", b"new-batch"),
        ("generations", b"new-clock"),
        ("generations", None),
        ("uncertain", True),
        ("unsealed", ["seal-me"]),
    ],
)
def test_ledger_or_commit_affects_only_its_week(notices, field, revision):
    changes, _, _, receipts = notices
    receipts[FIRST][field] = revision
    assert set(changes()) == {FIRST}
    # Looking is not authorization to memoize a failed or pending check.
    assert set(changes()) == {FIRST}


@pytest.mark.parametrize("position", range(3))
def test_notices_never_cross_namespaces_rosters_or_status(notices, position):
    changes, _, source, _ = notices
    source[position] = "changed"
    assert set(changes()) == {FIRST, MONDAY}


def test_missing_input_identity_is_not_a_hit(monkeypatch, notices):
    changes, _, _, _ = notices
    monkeypatch.setattr(refresh, "_proof_scope", lambda *args: None)
    assert set(changes()) == {FIRST, MONDAY}
