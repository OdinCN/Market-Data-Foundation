from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_weekly_cross_section import (
    WeeklyInputs,
    build_week,
    index_inputs,
)
from market_data_foundation.storage.tdx_weekly_cross_section import _encode

MONDAY = date(2026, 11, 16)
FRIDAY = MONDAY + timedelta(days=4)
CLOSED = datetime(2026, 11, 21, 8, tzinfo=UTC)
CALENDAR = {MONDAY + timedelta(days=i): i < 5 for i in range(7)}


def sample(identity, days=range(5), *, amount=None):
    return [
        dict(
            member_key=identity,
            trading_day=MONDAY + timedelta(days=i),
            available_at=datetime(2026, 11, 16 + i, 8, tzinfo=UTC),
            version_identity=f"publication-{i}",
            open=Decimal("1000.100000000001") + i,
            high=Decimal("1000.100000000002") + i,
            low=Decimal("1000.100000000000") + i,
            close=Decimal("1000.100000000001") + i,
            volume=i,
            amount=amount,
        )
        for i in days
    ]


def test_completed_section_keeps_catalog_absences_and_exact_decimals():
    source = WeeklyInputs(
        "sector",
        "roster",
        None,
        "dated_board_directory",
        [{"member_key": key} for key in ("collected", "empty", "partial")],
        sample("collected") + sample("partial", (0, 1, 4)) + sample("orphan"),
    )
    scope, rows = build_week(MONDAY, CLOSED, CALENDAR, source)
    assert scope["state"] == "PARTIAL"
    assert scope["expected_members"] == 3 and scope["complete_members"] == 1
    assert scope["ignored_observed_members"] == 1
    complete, empty, partial = rows
    assert complete["source"] == "derived_daily" and complete["is_complete"]
    assert complete["open"] == Decimal("1000.100000000001")
    assert complete["volume"] == 10 and complete["amount"] is None
    assert '"open":"1000.100000000001"' in _encode(complete)
    assert empty["coverage_state"] == "MISSING_DAILY_DATA" and "open" not in empty
    assert not partial["is_complete"]
    assert partial["derived_coverage"]["missing_sessions"] == [
        "2026-11-18",
        "2026-11-19",
    ]


@pytest.mark.parametrize(
    ("cutoff", "calendar", "error"),
    [
        (datetime(2026, 11, 20, 7, tzinfo=UTC), CALENDAR, "not_finished"),
        (CLOSED, CALENDAR | {MONDAY: None}, "calendar_unverified"),
    ],
)
def test_closed_week_and_calendar_are_required(cutoff, calendar, error):
    source = WeeklyInputs(
        "etf",
        "roster",
        None,
        "as_of_etf_directory",
        [{"member_key": "collected"}],
        sample("collected"),
    )
    with pytest.raises(ContractError, match=error):
        build_week(MONDAY, cutoff, calendar, source)


def test_etf_directory_available_is_not_a_claim_of_historical_membership():
    source = WeeklyInputs(
        "etf",
        "roster",
        None,
        "as_of_etf_directory",
        [{"member_key": "collected"}],
        sample("collected"),
    )
    scope, _ = build_week(MONDAY, CLOSED, CALENDAR, source)
    assert scope["complete_members"] == 1
    assert scope["state"] == "LOCAL_OBSERVATIONS_ONLY"


def test_index_routes_keep_ambiguous_members_and_read_only_single_routes():
    from types import SimpleNamespace

    class Source:
        conn = object()
        store = None

        def selection(self, period, identity, cutoff, catalog, coverage):
            assert (period, identity, cutoff) == ("1d", None, CLOSED)
            return SimpleNamespace(
                cutoff=cutoff,
                snapshot=catalog or "pin",
                coverage=coverage or "coverage",
                routes=[
                    dict(official_id="ambiguous", security_id="standard-a"),
                    dict(official_id="ambiguous", security_id="exhq-a"),
                    dict(official_id="one", security_id="standard-b"),
                ],
                read_filters=lambda: dict(
                    cutoff=cutoff,
                    upper="coverage",
                    upper_at=cutoff,
                    official_ids=[],
                    security_ids=[],
                    source_version=None,
                    source_run=None,
                ),
            )

    class Reader:
        def read(self, connection, args):
            assert args["official_ids"] == ["one"] and args["exact_sid"]
            assert args["security_ids"] == ["standard-b"]
            rows = [
                dict(row, official_id="one", slot=row["trading_day"])
                for row in sample("one")
            ]
            return SimpleNamespace(total=len(rows), rows=rows)

    reader = Source()
    reader.store = Reader()
    inputs = index_inputs(reader, MONDAY, FRIDAY, CLOSED)
    scope, rows = build_week(MONDAY, CLOSED, CALENDAR, inputs)
    assert inputs.catalog_version == "pin" and inputs.coverage_version == "coverage"
    assert scope["expected_members"] == 2 and scope["complete_members"] == 1
    assert rows[0]["member_key"] == "ambiguous" and not rows[0]["is_complete"]
