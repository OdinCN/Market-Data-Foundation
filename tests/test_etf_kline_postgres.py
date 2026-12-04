"""Opt-in isolated PostgreSQL qualification of the existing ETF relations."""

import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg.errors import InsufficientPrivilege

from market_data_foundation.historical.etf_kline import EtfKline
from market_data_foundation.historical.etf_kline_postgres import PostgresEtfKlineStore
from market_data_foundation.web.tdx_etf_kline_api import etf_kline_router

pytestmark = pytest.mark.postgres_integration
FIRST = datetime(2026, 5, 11, 9, tzinfo=UTC)
SECOND = FIRST + timedelta(hours=1)
TICK = timedelta(microseconds=1)


def seed(conn):
    conn.execute(
        "INSERT INTO mdf_fund_fixture.directory_release VALUES "
        "('roster-a',%s),('roster-b',%s)",
        (FIRST, SECOND),
    )
    conn.execute("""INSERT INTO mdf_fund_fixture.directory_member VALUES
        ('roster-a',1,'519990','样本沪 ETF','ETF','ETF'),
        ('roster-a',0,'159990','样本深 ETF','ETF','ETF'),
        ('roster-a',0,'519990','样本同码深 ETF','ETF','ETF'),
        ('roster-a',1,'519991','样本非 ETF','LOF','LOF'),
        ('roster-b',1,'519990','较新名称','ETF','ETF')""")
    for vid, when in [("daily-a", FIRST), ("daily-b", SECOND)]:
        conn.execute(
            "INSERT INTO mdf_fund_fixture.etf_daily_version VALUES "
            "(%s,%s,'TDX','go-v1.0.0',repeat('a',64))",
            (vid, when),
        )
    conn.execute("""INSERT INTO mdf_fund_fixture.etf_daily_bar
        (version_identity,ordinal,security_id,market,instrument,trading_day,open,high,low,close,volume,amount)
        VALUES ('daily-a',0,'etf:sh519990',1,'519990','2026-05-07',
          4010,4020,4000,4015,123,987000),
        ('daily-a',1,'etf:sh519990',1,'519990','2026-05-08',4010,4020,4000,4015,124,988000),
        ('daily-b',0,'etf:sh519990',1,'519990','2026-05-08',5010,5020,5000,5015,125,989000),
        ('daily-b',1,'etf:sz159990',0,'159990','2026-05-08',3000,3100,2900,3050,126,990000),
        ('daily-b',2,'etf:sz519990',0,'519990','2026-05-08',2000,2100,1900,2050,NULL,NULL)""")
    for vid, when in [("week-a", FIRST), ("week-b", SECOND)]:
        conn.execute(
            "INSERT INTO mdf_fund_fixture.weekly_publication VALUES "
            "('etf',%s,%s,%s,%s)",
            (vid, vid + "-pub", when, when),
        )
        conn.execute(
            "INSERT INTO mdf_fund_fixture.weekly_release VALUES "
            "('etf',%s,repeat('b',64))",
            (vid,),
        )
        conn.execute(
            """INSERT INTO mdf_fund_fixture.weekly_bar VALUES
            ('etf',%s,0,1,'519990','2026-05-08','2026-05-04','2026-05-08','2026-05-08',%s,true,
             4000,4200,3900,4100,600,2400000,'{"received_at":"2026-05-10T08:00:00.123456789Z"}'),
            ('etf',%s,1,1,'519990','2026-05-11','2026-05-11','2026-05-15','2026-05-11',%s,false,
             4100,4200,4000,4150,100,420000,'{}')""",
            (vid, FIRST, vid, FIRST),
        )
    conn.execute(
        """INSERT INTO mdf_calendar.fixture_day
      SELECT d::date,extract(isodow from d)<=5,%s,
      CASE WHEN extract(isodow from d)<=5 THEN 'OPEN_SESSION' ELSE 'WEEKEND' END
      FROM generate_series('2026-05-04'::date,'2026-05-17',interval '1 day') d""",
        (FIRST,),
    )


@pytest.fixture
def conn():
    dsn = os.environ.get("MDF_ETF_KLINE_TEST_DSN")
    if not dsn:
        pytest.skip("requires disposable local Unix PostgreSQL opt-in")
    options = conninfo_to_dict(dsn)
    socket = Path(options.get("host", ""))
    if (
        options.get("user") != "nobody"
        or not socket.is_absolute()
        or not socket.is_relative_to("/tmp")
        or "," in str(socket)
        or "hostaddr" in options
        or "service" in options
    ):
        pytest.fail("requires explicit disposable /tmp Unix socket and nobody role")
    with psycopg.connect(dsn, autocommit=True) as connection:
        assert connection.execute(
            "SELECT current_user,inet_server_addr()"
        ).fetchone() == ("nobody", None)
        with connection.transaction(force_rollback=True):
            for file in ("etf_kline_tables.sql", "etf_kline_reader.sql"):
                connection.execute(
                    (Path(__file__).with_name("fixtures") / file).read_text()
                )
            seed(connection)
            connection.execute("CREATE ROLE etf_fixture_reader NOLOGIN")
            connection.execute(
                "GRANT USAGE ON SCHEMA mdf_fund_fixture,mdf_calendar TO "
                "etf_fixture_reader"
            )
            connection.execute(
                "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "
                "mdf_fund_fixture,mdf_calendar TO etf_fixture_reader"
            )
            # SECURITY DEFINER boundary: no grants on backing bar tables.
            connection.execute(
                "ALTER FUNCTION "
                "mdf_fund_fixture.etf_daily_eligible(timestamptz,text) SECURITY DEFINER"
            )
            connection.execute(
                "ALTER FUNCTION mdf_fund_fixture.release_at(timestamptz,text) "
                "SECURITY DEFINER"
            )
            connection.execute(
                "ALTER FUNCTION mdf_fund_fixture.members_at(timestamptz,text) "
                "SECURITY DEFINER"
            )
            connection.execute(
                "ALTER FUNCTION mdf_calendar.days_at(date,date,timestamptz) "
                "SECURITY DEFINER"
            )
            connection.execute("SET LOCAL ROLE etf_fixture_reader")
            yield connection


def reader(conn, now=SECOND):
    return EtfKline(PostgresEtfKlineStore(conn, "mdf_fund_fixture"), lambda: now)


def test_daily_boundary_row_versions_order_cross_section_and_cutoff_page(conn):
    from datetime import date

    service = reader(conn)
    fields = dict(
        market=1, instrument="519990", start=date(2026, 5, 7), end=date(2026, 5, 8)
    )
    before = service.query(**fields, as_of=SECOND - TICK)
    at = service.query(**fields, as_of=SECOND)
    assert [r["close"] for r in before["rows"]] == [4015, 4015]
    assert [r["version"] for r in at["rows"]] == ["daily-b", "daily-a"]
    assert at["version"] is None and at["rows"][0]["prices"]["close"] == "5.015"
    first = service.query(**fields, as_of=SECOND - TICK, limit=1)
    page = service.query(
        **fields,
        as_of=first["as_of"],
        catalog_version=first["catalog_version"],
        limit=1,
        offset=first["next_offset"],
    )
    assert page["rows"][0]["trading_day"] == "2026-05-07"
    assert (
        page["catalog_version"] == "roster-a"
        and page["rows"][0]["name"] == "样本沪 ETF"
    )
    asc = service.query(**fields, order="asc")
    assert [r["trading_day"] for r in asc["rows"]] == ["2026-05-07", "2026-05-08"]
    section = service.query(start=date(2026, 5, 8), end=date(2026, 5, 8))
    assert [(r["market"], r["instrument"]) for r in section["rows"]] == [
        (0, "159990"),
        (0, "519990"),
        (1, "519990"),
    ]
    assert section["rows"][1]["amount_yuan"] is None
    assert service.query(**fields, version="daily-a")["rows"][0]["close"] == 4015
    unbound = service.query(**fields, catalog_version="none")
    assert unbound["rows"][0]["name"] is None
    assert unbound["rows"][0]["close"] == 5015
    with pytest.raises(InsufficientPrivilege):
        with conn.transaction():
            conn.execute("DELETE FROM mdf_fund_fixture.etf_daily_bar")


def test_week_mapping_pinned_release_first_available_unclosed_holiday_and_alias(conn):
    from datetime import date

    service = reader(conn)
    assert service.query(period="1w", as_of=FIRST - TICK)["rows"] == []
    assert service.query(period="1w", as_of=FIRST)["version"] == "week-a"
    mon = service.query(
        period="week",
        market=1,
        instrument="519990",
        start=date(2026, 5, 4),
        end=date(2026, 5, 4),
    )
    fri = service.query(
        period="1w",
        market=1,
        instrument="519990",
        start=date(2026, 5, 8),
        end=date(2026, 5, 8),
    )
    assert mon["rows"] == fri["rows"] and mon["version"] == "week-b"
    row = mon["rows"][0]
    assert row["first_available_at"].startswith("2026-05-11T09:00:00")
    assert row["snapshot_available_at"].startswith("2026-05-11T10:00:00")
    assert row["prices"]["close"] == "4.1" and row["amount_yuan"] == "2400"
    assert row["received_at_raw"].endswith("123456789Z")
    partial = service.query(period="1w", day=date(2026, 5, 11), version="week-a")
    assert partial["version"] == "week-a" and partial["rows"][0]["is_final"] is False
    assert partial["calendar"]["unclosed_sessions"] > 0
    closed = service.query(start=date(2026, 5, 9), end=date(2026, 5, 10))
    assert closed["rows"] == [] and closed["calendar"]["open_sessions"] == 0
    from urllib.parse import urlencode

    from test_etf_kline import invoke

    router = etf_kline_router(read_session=partial_context(service))
    q = dict(start="2026-05-04", end="2026-05-08", market=1, instrument="519990")
    main = invoke(
        router, "/api/r5/tdx/etf/daily/query", urlencode(q | dict(period="1w"))
    )
    old = invoke(router, "/api/r5/tdx/etf/weekly/query", urlencode(q))
    assert main[0] == old[0] == 200 and main[1] == old[1]


def partial_context(service):
    return partial(nullcontext, service)


def test_picker_names_and_retained_identities_at_same_cutoff(conn):
    service = reader(conn)
    before = service.instruments(as_of=SECOND - TICK)
    at = service.instruments(as_of=SECOND)
    assert len(before["rows"]) == 3 and before["catalog_version"] == "roster-a"
    assert all(r["instrument"] != "519991" for r in before["rows"])
    assert at["rows"][-1]["name"] == "较新名称"
    assert at["rows"][0]["identity_evidence"] == "retained_identity"
    assert service.instruments(search="较新")["total"] == 1
    assert service.query(as_of=FIRST - TICK)["rows"] == []
