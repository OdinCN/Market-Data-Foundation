"""Point-in-time calendar SQL through a disposable local PostgreSQL cluster."""

import os
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege, InvalidParameterValue
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_trading_calendar import scheduled_days
from market_data_foundation.storage.tdx_daily_pg import SQL_DIR
from market_data_foundation.storage.tdx_p0 import PgStore
from scripts.install_tdx_calendar_access import install

pytestmark = pytest.mark.postgres_integration


def test_calendar_sql_tracks_published_annual_schedule_and_reader_permissions():
    dsn = os.getenv("MDF_TDX_CALENDAR_ACCESS_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")

    year_end = date(2026, 12, 31)
    new_year = date(2027, 1, 1)
    monday = date(2027, 1, 4)
    tick = timedelta(microseconds=1)
    projected_at = datetime(2026, 11, 20, tzinfo=UTC)
    confirmed_at = datetime(2026, 12, 22, tzinfo=UTC)
    amended_at = datetime(2026, 12, 23, tzinfo=UTC)
    initial = dict(
        source="sse_annual_notice",
        holiday_windows={"元旦": ["2026-01-01", "2026-01-03"]},
    )
    projected = dict(
        source="state_council_holiday_notice",
        holiday_windows={"元旦": ["2026-12-31", "2027-01-02"]},
    )
    confirmed = dict(projected, source="sse_annual_notice")
    amended = dict(
        confirmed,
        supplement_days={year_end.isoformat(): True, monday.isoformat(): False},
        holiday_windows={"元旦": ["2027-01-01", "2027-01-04"]},
    )
    reader = "calendar_readonly_qa"
    query = "SELECT * FROM mdf_calendar.days_at(%s,%s,%s)"

    with psycopg.connect(dsn, autocommit=True) as owner:
        assert owner.info.user == "nobody"
        assert owner.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        assert owner.execute(
            "SELECT to_regnamespace('mdf_tdx_daily') IS NULL"
        ).fetchone() == (True,)
        with owner.transaction(force_rollback=True):
            for name in ("001_current.sql", "006_p0.sql", "010_trading_calendar.sql"):
                owner.execute((SQL_DIR / name).read_text())
            owner.execute(
                "CREATE ROLE calendar_readonly_qa; CREATE ROLE calendar_other_qa"
            )
            for year, cutoff, holidays, evidence in (
                (2026, projected_at, [date(2026, 1, 1)], initial),
                (2027, projected_at, [year_end, new_year], projected),
                (2027, confirmed_at, [year_end, new_year], confirmed),
                (2027, amended_at, [new_year, monday], amended),
                (2028, amended_at, [date(2028, 1, 1)], {"source": "timor_holiday_api"}),
            ):
                owner.execute(
                    "INSERT INTO mdf_tdx_daily.p0_trading_calendar "
                    "VALUES (%s,%s,%s,%s)",
                    (year, cutoff, holidays, Jsonb(evidence)),
                )
            with owner.transaction(force_rollback=True):
                owner.execute("CREATE ROLE calendar_installer_qa")
                owner.execute(
                    "ALTER SCHEMA mdf_tdx_daily OWNER TO calendar_installer_qa"
                )
                owner.execute("SET LOCAL ROLE calendar_installer_qa")
                with pytest.raises(
                    ContractError, match="calendar_source_table_read_required"
                ):
                    install(owner, "mdf_tdx_daily", reader_role=reader)
                assert owner.execute(
                    "SELECT to_regnamespace('mdf_calendar') IS NULL"
                ).fetchone() == (True,)
            install(owner, "mdf_tdx_daily", reader_role=reader)
            install(owner, "mdf_tdx_daily", reader_role=reader)

            store = PgStore(lambda: nullcontext(owner))
            for cutoff in (
                projected_at - tick,
                projected_at,
                confirmed_at,
                amended_at - tick,
                amended_at,
            ):
                expected = scheduled_days(
                    store, start=year_end, end=monday, as_of=cutoff
                )
                with owner.transaction(force_rollback=True):
                    owner.execute("SET LOCAL ROLE calendar_readonly_qa")
                    rows = owner.execute(query, (year_end, monday, cutoff)).fetchall()
                    assert len(rows) == (monday - year_end).days + 1
                    assert {day: opened for day, opened, *_ in rows} == {
                        day: expected.get(day) for day, *_ in rows
                    }
                    if cutoff < projected_at:
                        assert rows[0][1:] == (
                            None,
                            "UNPUBLISHED_YEAR",
                            "MISSING",
                            None,
                            None,
                            None,
                        )
                    elif cutoff < confirmed_at:
                        assert rows[0][1:] == (
                            False,
                            "元旦",
                            "PREARRANGED",
                            2027,
                            projected["source"],
                            projected_at,
                        )
                    elif cutoff < amended_at:
                        assert rows[0][1:] == (
                            False,
                            "元旦",
                            "EXCHANGE_CONFIRMED",
                            2027,
                            confirmed["source"],
                            confirmed_at,
                        )
                    else:
                        assert rows[0][1:] == (
                            True,
                            "EXCHANGE_SUPPLEMENT",
                            "EXCHANGE_CONFIRMED",
                            2027,
                            amended["source"],
                            amended_at,
                        )
                        assert rows[-1][0:4] == (
                            monday,
                            False,
                            "EXCHANGE_SUPPLEMENT",
                            "EXCHANGE_CONFIRMED",
                        )
            with owner.transaction(force_rollback=True):
                owner.execute("SET LOCAL ROLE calendar_readonly_qa")
                assert owner.execute(
                    "SELECT day,is_open FROM mdf_calendar.days_at("
                    "start_day=>%s, as_of=>%s)",
                    (new_year, amended_at),
                ).fetchall() == [(new_year, False)]
                assert owner.execute(
                    query, (date(2028, 1, 1), None, amended_at)
                ).fetchone()[1:4] == (None, "UNPUBLISHED_YEAR", "MISSING")
                for stmt in (
                    "SELECT * FROM mdf_tdx_daily.p0_trading_calendar",
                    "CREATE TABLE mdf_calendar.unapproved(x int)",
                ):
                    with pytest.raises(InsufficientPrivilege), owner.transaction():
                        owner.execute(stmt)
                with pytest.raises(InvalidParameterValue), owner.transaction():
                    owner.execute(
                        "SELECT * FROM mdf_calendar.days_at(DATE '2101-01-01')"
                    )
            owner.execute("GRANT USAGE ON SCHEMA mdf_calendar TO calendar_other_qa")
            with owner.transaction(force_rollback=True):
                owner.execute("SET LOCAL ROLE calendar_other_qa")
                with pytest.raises(InsufficientPrivilege), owner.transaction():
                    owner.execute(
                        "SELECT * FROM mdf_calendar.days_at(DATE '2027-01-01')"
                    )
