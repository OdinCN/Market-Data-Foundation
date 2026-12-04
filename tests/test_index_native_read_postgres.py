"""Native index K-line and exact route inventory against local PostgreSQL."""

from contextlib import nullcontext
from datetime import date, timedelta
from functools import partial
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb
from test_index_official_directory_postgres import (
    FAILED,
    ID,
    OTHER_ID,
    POSITIVE,
    READ_ROLE,
    RESTORED,
    SCHEMA,
    SECURITY,
    TICK,
    UPDATED,
    WITHDRAWN,
)
from test_index_official_directory_postgres import catalog_conn as catalog_conn

pytestmark = pytest.mark.postgres_integration

STANDARD = "index:1:009999"
EXHQ_ONLY = "tdx-ex:98:6:999998"
MON = date(2026, 5, 4)
TUE = date(2026, 5, 5)
WED = date(2026, 5, 6)
THU = date(2026, 5, 7)
FRI = date(2026, 5, 8)
STD_AT = POSITIVE + timedelta(minutes=1)
EX_AT = POSITIVE + timedelta(minutes=2)
ONLY_AT = UPDATED + timedelta(minutes=1)
K_WITHDRAW = WITHDRAWN + TICK
K_RESTORE = RESTORED + TICK
EX_VERSION = "read-through:synthetic-extended"
CORRECTION_VERSION = "tdx-index-kline-coverage-synthetic-day"


class Calendar:
    def trading_calendar(self, *, as_of, start, end):
        days = (start + timedelta(days=i) for i in range((end - start).days + 1))
        return {day: day.weekday() < 5 for day in days}


def extra_route(conn, snapshot, ordinal, oid, sid, channel, market, category, code):
    conn.execute(
        """INSERT INTO index_directory_row
           (version_identity,row_ordinal,security_id,instrument,name,
            security_type,quote_channel,quote_market,quote_category,market,record)
           VALUES (%s,%s,%s,%s,'样本行情指数','index',%s,%s,%s,%s,%s)""",
        (
            snapshot,
            ordinal,
            sid,
            code,
            channel,
            market,
            category,
            market,
            Jsonb({"market": market, "category_hints": []}),
        ),
    )
    conn.execute(
        """INSERT INTO index_route
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'样本行情指数',false)""",
        (snapshot, oid, sid, ordinal, channel, market, category, code),
    )


def insert_release(conn, identifier, route, period, version, when, bars, *, empty=()):
    oid, sid = route
    release = identifier * 64
    conn.execute(
        """INSERT INTO index_kline_release
           (release_id,official_id,security_id,period,source_version,source_run,
            evidence_ref,evidence_sha256,observed_at,source_available_at,
            identity_snapshot,identity_verified_at,available_at,units)
           VALUES (%s,%s,%s,%s,%s,'synthetic-run','synthetic://kline',%s,%s,%s,
                   %s,%s,%s,'synthetic-units')""",
        (
            release,
            oid,
            sid,
            period,
            version,
            release,
            when - TICK,
            when - TICK,
            "directory-b" if oid == OTHER_ID else "directory-a",
            when - TICK,
            when,
        ),
    )
    for slot, source_date, week_end, complete, price in bars:
        conn.execute(
            """INSERT INTO index_kline_bar
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL)""",
            (
                release,
                oid,
                sid,
                period,
                slot,
                source_date,
                week_end,
                complete,
                price,
                price,
                price,
                price,
            ),
        )
    for slot in empty:
        conn.execute("INSERT INTO index_kline_empty VALUES (%s,%s)", (release, slot))


def day(slot, price):
    return slot, slot, None, True, price


def seed_native(conn):
    for snapshot in ("directory-a", "directory-b"):
        extra_route(conn, snapshot, 2, ID, STANDARD, "standard", 1, 0, "009999")
    extra_route(
        conn,
        "directory-b",
        3,
        OTHER_ID,
        EXHQ_ONLY,
        "exhq",
        98,
        6,
        "999998",
    )
    conn.execute(
        """INSERT INTO index_route_period
           SELECT version_identity,security_id,period
           FROM index_route CROSS JOIN unnest(ARRAY['1d','1w']) AS p(period)"""
    )
    conn.execute("INSERT INTO index_kline_state VALUES (true,1,%s)", (STD_AT,))
    insert_release(
        conn,
        "a",
        (ID, STANDARD),
        "1d",
        "synthetic-standard-day",
        STD_AT,
        (day(MON, 100), day(TUE, 101)),
    )
    insert_release(
        conn,
        "b",
        (ID, SECURITY),
        "1d",
        EX_VERSION,
        EX_AT,
        (day(MON, 150), day(WED, 151)),
        empty=(FRI,),
    )
    insert_release(
        conn,
        "c",
        (ID, STANDARD),
        "1w",
        "synthetic-standard-week",
        STD_AT,
        ((MON, FRI, FRI, True, 102),),
    )
    insert_release(
        conn,
        "d",
        (ID, SECURITY),
        "1w",
        "synthetic-extended-week",
        EX_AT,
        ((MON, WED, FRI, False, 152),),
    )
    insert_release(
        conn,
        "e",
        (OTHER_ID, EXHQ_ONLY),
        "1d",
        "synthetic-only-day",
        ONLY_AT,
        (day(FRI, 170),),
    )
    insert_release(
        conn,
        "f",
        (OTHER_ID, EXHQ_ONLY),
        "1w",
        "synthetic-only-week",
        ONLY_AT,
        ((MON, FRI, FRI, True, 171),),
    )
    insert_release(
        conn,
        "9",
        (ID, STANDARD),
        "1d",
        CORRECTION_VERSION,
        FAILED,
        (day(TUE, 161),),
    )
    for decision, when in (
        ("publish", EX_AT),
        ("withdraw", K_WITHDRAW),
        ("restore", K_RESTORE),
    ):
        conn.execute(
            """INSERT INTO index_kline_ingest
               (publication_id,source_version,decision_at,visible_at,
                decision,releases,skipped_rows)
               VALUES (%s,%s,%s,%s,%s,1,0)""",
            ("synthetic-" + decision, EX_VERSION, when - TICK, when, decision),
        )


@pytest.fixture
def native_conn(catalog_conn):
    fixture = Path(__file__).with_name("fixtures") / "index_native_read.sql"
    catalog_conn.execute("RESET ROLE")
    catalog_conn.execute(
        fixture.read_text(encoding="utf-8").replace("__SCHEMA__", SCHEMA)
    )
    seed_native(catalog_conn)
    catalog_conn.execute(
        f"GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA} TO {READ_ROLE}"
    )
    catalog_conn.execute(f"SET LOCAL ROLE {READ_ROLE}")
    return catalog_conn


@pytest.fixture
def native_reader(native_conn):
    from market_data_foundation.historical.index_kline import IndexKline
    from market_data_foundation.historical.index_kline_store import Store

    return IndexKline(native_conn, Store(SCHEMA), K_RESTORE + TICK, Calendar())


@pytest.fixture
def native_client(native_reader):
    from market_data_foundation.web.tdx_index_kline_api import kline_router

    app = FastAPI()
    app.include_router(kline_router(read_session=lambda: nullcontext(native_reader)))
    with TestClient(app) as client:
        yield client


def test_native_range_gaps_and_ingest_decisions(native_reader):
    def load(**overrides):
        filters = {
            "period": "1d",
            "identity": SECURITY,
            "start": MON,
            "end": FRI,
            "as_of": FAILED,
        }
        return native_reader.query(**(filters | overrides))

    before = load(as_of=EX_AT - TICK)
    assert before["rows"] == []
    first = load(as_of=EX_AT)
    assert [(r["date"], r["security_id"], r["close"]) for r in first["rows"]] == [
        (WED, SECURITY, 151),
        (MON, SECURITY, 150),
    ]
    assert first["coverage_status"] == "partial"
    assert first["coverage_reason"] == "uncovered_slots"
    assert first["missing_windows"] == [
        {"start": TUE, "end": TUE, "slots": 1, "state": "uncovered_slots"},
        {"start": THU, "end": THU, "slots": 1, "state": "uncovered_slots"},
    ]
    assert first["provider_requests"] == 0
    assert load(as_of=K_WITHDRAW - TICK)["total"] == 2
    assert load(as_of=K_WITHDRAW)["rows"] == []
    assert load(as_of=K_RESTORE)["total"] == 2


def test_native_week_and_fixed_pages(native_reader):
    def load(**overrides):
        filters = {
            "period": "1d",
            "identity": ID,
            "start": MON,
            "end": FRI,
            "as_of": FAILED,
            "limit": 1,
        }
        return native_reader.query(**(filters | overrides))

    first = load()
    assert first["coverage_snapshot_id"] == "coverage-b"
    assert (first["snapshot_id"], first["total"], first["next_offset"]) == (
        "directory-b",
        3,
        1,
    )
    second = load(
        as_of=first["as_of"],
        snapshot_id=first["snapshot_id"],
        upper=first["coverage_snapshot_id"],
        offset=first["next_offset"],
    )
    third = load(
        as_of=first["as_of"],
        snapshot_id=first["snapshot_id"],
        upper=first["coverage_snapshot_id"],
        offset=second["next_offset"],
    )
    assert [
        (r["date"], r["security_id"]) for p in (first, second, third) for r in p["rows"]
    ] == [
        (WED, SECURITY),
        (TUE, STANDARD),
        (MON, SECURITY),
    ]
    assert third["next_offset"] is None
    assert second["rows"][0]["close"] == 161
    old_head = load(upper="coverage-a", offset=second["offset"])
    assert old_head["total"] == 3
    assert old_head["rows"][0]["close"] == 101
    assert old_head["rows"][0]["security_id"] == STANDARD
    assert load(upper="coverage-a")["rows"][0]["security_id"] == SECURITY
    assert all(p["provider_requests"] == 0 for p in (first, second, third))

    weekly = load(period="1w", start=WED, end=FRI)
    (row,) = weekly["rows"]
    assert (row["security_id"], row["week_start"], row["week_end"]) == (
        STANDARD,
        MON,
        FRI,
    )
    assert (row["date"], row["source_date"], row["is_complete"]) == (FRI, FRI, True)
    assert weekly["provider_requests"] == 0
    only = load(
        period="1w",
        identity=EXHQ_ONLY,
        start=WED,
        end=FRI,
    )
    (row,) = only["rows"]
    assert (row["official_id"], row["security_id"], row["close"]) == (
        OTHER_ID,
        EXHQ_ONLY,
        171,
    )


def test_native_read_role_has_no_write(native_conn):
    assert native_conn.execute("SELECT current_user").fetchone() == (READ_ROLE,)
    with pytest.raises(InsufficientPrivilege), native_conn.transaction():
        native_conn.execute("UPDATE index_kline_bar SET close=123")


def test_native_http_exact_route_inventory(native_client):
    base = "/api/r5/tdx/index"
    inventory = base + "/daily/instruments"

    def load(cutoff, **overrides):
        response = native_client.get(
            inventory,
            params={"as_of": cutoff.isoformat()} | overrides,
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["period"] == "1d"
        assert result["provider_requests"] == 0
        return result

    full = load(FAILED)
    assert full["snapshot_id"] == "directory-b"
    assert full["coverage_snapshot_id"] == "coverage-b"
    found = {row["security_id"]: row for row in full["rows"]}
    assert set(found) == {STANDARD, SECURITY, EXHQ_ONLY}
    standard, mixed, extended = (found[sid] for sid in (STANDARD, SECURITY, EXHQ_ONLY))
    assert (
        standard["official_id"],
        standard["quote_channel"],
        standard["market"],
        standard["instrument"],
        standard["count"],
        standard["start"],
        standard["end"],
    ) == (ID, "standard", 1, "009999", 2, MON.isoformat(), TUE.isoformat())
    assert (
        mixed["official_id"],
        mixed["quote_channel"],
        mixed["market"],
        mixed["quote_category"],
        mixed["instrument"],
        mixed["count"],
        mixed["start"],
        mixed["end"],
    ) == (ID, "exhq", 99, 7, "009999", 2, MON.isoformat(), WED.isoformat())
    assert (
        extended["official_id"],
        extended["quote_channel"],
        extended["market"],
        extended["quote_category"],
        extended["instrument"],
        extended["count"],
        extended["start"],
        extended["end"],
    ) == (OTHER_ID, "exhq", 98, 6, "999998", 1, FRI.isoformat(), FRI.isoformat())
    assert {row["security_id"] for row in load(K_WITHDRAW)["rows"]} == {
        STANDARD,
        EXHQ_ONLY,
    }
    assert {row["security_id"] for row in load(K_RESTORE)["rows"]} == set(found)
    assert {
        row["security_id"]
        for row in load(
            FAILED,
            coverage_snapshot_id="coverage-a",
        )["rows"]
    } == set(found)

    response = native_client.get(
        base + "/kline/query",
        params={
            "period": "1d",
            "official_id": SECURITY,
            "start": MON.isoformat(),
            "end": FRI.isoformat(),
            "as_of": FAILED.isoformat(),
            "catalog_snapshot_id": full["snapshot_id"],
            "coverage_snapshot_id": full["coverage_snapshot_id"],
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["provider_requests"] == 0
    assert result["total"] == 2
    assert {row["security_id"] for row in result["rows"]} == {SECURITY}
    assert {row["date"] for row in result["rows"]} == {MON.isoformat(), WED.isoformat()}


def test_roster_http_inventory_is_per_security_id(native_conn):
    from market_data_foundation.canonical.postgres import PostgresLedger
    from market_data_foundation.historical.index_kline_store import Store
    from market_data_foundation.historical.index_relational_reader import (
        RelationalIndexCatalogReader,
    )
    from market_data_foundation.web.tdx_index_catalog_api import catalog_router

    reader = RelationalIndexCatalogReader(
        PostgresLedger(native_conn, SCHEMA),
        daily_inventory=partial(Store(SCHEMA).daily_holdings, native_conn),
    )
    app = FastAPI()
    app.include_router(catalog_router(reader))
    with TestClient(app) as client:
        endpoint = "/api/r5/tdx/index/roster/query"
        before = client.get(
            endpoint,
            params={
                "as_of": FAILED.isoformat(),
                "projection": "summary",
            },
        )
        after = client.get(
            endpoint,
            params={
                "as_of": K_WITHDRAW.isoformat(),
                "projection": "summary",
            },
        )
    assert before.status_code == after.status_code == 200, after.text
    assert before.json()["daily_inventory_status"] == "RECORDED"
    assert after.json()["daily_inventory_status"] == "RECORDED"
    original = {row["official_id"]: row for row in before.json()["rows"]}
    updated = {row["official_id"]: row for row in after.json()["rows"]}
    assert original[ID]["route_ids"] == updated[ID]["route_ids"]
    assert [route["security_id"] for route in original[ID]["quote_routes"]] == [
        route["security_id"] for route in updated[ID]["quote_routes"]
    ]
    assert {
        route["security_id"]: route["daily_available"]
        for route in original[ID]["quote_routes"]
    } == {STANDARD: True, SECURITY: True}
    assert {
        route["security_id"]: route["daily_available"]
        for route in updated[ID]["quote_routes"]
    } == {STANDARD: True, SECURITY: False}
    assert updated[ID]["daily_available"] is True
    assert updated[OTHER_ID]["daily_available"] is True
    (route,) = updated[OTHER_ID]["quote_routes"]
    assert (route["security_id"], route["daily_available"]) == (EXHQ_ONLY, True)
    assert after.json()["provider_requests"] == 0
