"""Exercise dated official-directory and coverage reads against local PostgreSQL."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

pytestmark = pytest.mark.postgres_integration

SCHEMA = "mdf_p3_canonical_kernel_r1_index_fixture"
READ_ROLE = "mdf_index_fixture_reader"
ID = "series:sse:009999"
OTHER_ID = "series:csi:999998"
SECURITY = "tdx-ex:99:7:009999"
FIRST = datetime(2026, 5, 11, 9, tzinfo=UTC)
POSITIVE = FIRST + timedelta(hours=1)
UPDATED = FIRST + timedelta(hours=2)
FAILED = FIRST + timedelta(hours=3)
WITHDRAWN = FIRST + timedelta(hours=4)
RESTORED = FIRST + timedelta(hours=5)
TICK = timedelta(microseconds=1)


def seed_catalog(conn):
    for version, prefix, available, members in (
        ("directory-a", "a", FIRST, ((ID, "sse", "009999", "样本沪指数"),)),
        (
            "directory-b",
            "b",
            UPDATED,
            (
                (ID, "sse", "009999", "样本沪指数新版"),
                (OTHER_ID, "csi", "999998", "样本中证指数"),
            ),
        ),
        ("coverage-a", "c", POSITIVE, ()),
        ("coverage-b", "d", FAILED, ()),
    ):
        directory = bool(members)
        definition = "roster" if directory else "kline-coverage"
        conn.execute(
            """INSERT INTO index_snapshot
               (version_identity,definition_identity,definition_revision,
                content_sha256,frozen_at,run_identity,has_official_series,
                header,official_header,complete)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'{}',%s,true)""",
            (
                version,
                "mdf.market.tdx.index." + definition,
                "r3" if directory else "r1",
                prefix * 64,
                available,
                "synthetic-" + version,
                directory,
                Jsonb({"schema": "mdf.index.official-series.r1", "coverage": {}})
                if directory
                else None,
            ),
        )
        conn.execute(
            "INSERT INTO index_publication VALUES (%s,%s,%s,%s,%s,%s,'publish')",
            (prefix, "occurrence-" + prefix, version, available, available, available),
        )
        for ordinal, (oid, series, code, name) in enumerate(members, 1):
            url = "https://fixture.invalid/" + code
            conn.execute(
                """INSERT INTO index_primary
                   (version_identity,member_ordinal,official_id,official_code,
                    official_name,series,index_category,short_name,
                    source_url,source_observed_at,operator,record)
                   VALUES (%s,%s,%s,%s,%s,%s,'规模',%s,%s,%s,%s,%s)""",
                (
                    version,
                    ordinal,
                    oid,
                    code,
                    name,
                    series,
                    name,
                    url,
                    available,
                    "样本协作机构" if oid == ID else "样本另一机构",
                    Jsonb(
                        {
                            "observed_at": available.isoformat(),
                            "series_memberships": [series],
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO index_membership VALUES (%s,%s,%s)",
                (version, oid, series),
            )
            conn.execute(
                "INSERT INTO index_code_identity VALUES (%s,%s,%s,'primary')",
                (version, oid, code),
            )
            conn.execute(
                """INSERT INTO index_source_record
                   (version_identity,official_id,source_kind,source_ordinal,
                    series,source_code,source_name,source_category,source_url,record)
                   VALUES (%s,%s,'evidence_records',1,%s,%s,%s,'规模',%s,%s)""",
                (
                    version,
                    oid,
                    series,
                    code,
                    name,
                    url,
                    Jsonb({"raw_sha256": prefix * 64, "row_locator": "synthetic/1"}),
                ),
            )
        if version == "directory-b":
            conn.execute(
                """INSERT INTO index_organization VALUES
                   (%s,%s,'joint_developer',1,'样本协作机构')""",
                (version, OTHER_ID),
            )
        if directory:
            conn.execute(
                """INSERT INTO index_directory_row
                   (version_identity,row_ordinal,security_id,instrument,name,
                    security_type,quote_channel,quote_market,quote_category,market,record)
                   VALUES (%s,1,%s,'009999','样本行情指数',
                           'index','exhq',99,7,99,%s)""",
                (version, SECURITY, Jsonb({"market": 99, "category_hints": []})),
            )
            conn.execute(
                """INSERT INTO index_route VALUES
                   (%s,%s,%s,1,'exhq',99,7,'009999','样本行情指数',false)""",
                (version, ID, SECURITY),
            )
    for kind, when in (("withdraw", WITHDRAWN), ("restore", RESTORED)):
        conn.execute(
            "INSERT INTO index_publication VALUES (%s,%s,'coverage-a',%s,%s,%s,%s)",
            (kind, "occurrence-" + kind, when, when, when, kind),
        )
    for version, event, status, available in (
        ("coverage-a", "event-positive", "bars", POSITIVE),
        ("coverage-b", "event-failed", "transport_error", FAILED),
    ):
        conn.execute(
            """INSERT INTO index_coverage_event
               (version_identity,event_ordinal,event_id,directory_version_identity,
                official_id,period,status,checked_at,security_id,quote_channel,quote_market,
                quote_category,instrument,evidence_ref,record,event_summary)
               VALUES (%s,1,%s,'directory-a',%s,'1d',%s,%s,%s,'exhq',99,7,
                       '009999',%s,'{}',%s)""",
            (
                version,
                event,
                ID,
                status,
                available - TICK,
                SECURITY,
                "synthetic-" + event,
                Jsonb(
                    {
                        "status": status,
                        "checked_at": (available - TICK).isoformat(),
                        "route": {
                            "security_id": SECURITY,
                            "quote_channel": "exhq",
                            "quote_market": 99,
                            "quote_category": 7,
                            "instrument": "009999",
                            "name": "样本行情指数",
                        },
                    }
                ),
            ),
        )
    conn.execute(
        """INSERT INTO index_applicability_state (resolver_sha256,ready_sha256)
           SELECT hash,hash FROM (SELECT index_resolver_fingerprint() AS hash) f"""
    )
    conn.execute(
        """INSERT INTO index_event_applicability
           SELECT d.version_identity,e.version_identity,e.event_id,true,
                  s.resolver_sha256
           FROM index_snapshot d CROSS JOIN index_coverage_event e
           CROSS JOIN index_applicability_state s WHERE d.has_official_series"""
    )
    conn.execute("INSERT INTO index_relational_state VALUES (true,1,%s)", (FIRST,))


@pytest.fixture
def catalog_conn():
    dsn = os.environ.get("MDF_INDEX_OFFICIAL_TEST_DSN")
    if not dsn:
        pytest.skip("set MDF_INDEX_OFFICIAL_TEST_DSN to a disposable local PostgreSQL")
    options = conninfo_to_dict(dsn)
    socket = Path(options.get("host", ""))
    if (
        options.get("user") != "nobody"
        or not socket.is_absolute()
        or "," in str(socket)
    ):
        pytest.fail("fixture requires an explicit Unix socket and the nobody role")
    if (
        not socket.is_relative_to("/tmp")
        or "hostaddr" in options
        or "service" in options
    ):
        pytest.fail("fixture requires a disposable socket under /tmp")
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute(
            "SELECT current_user, inet_server_addr() IS NULL"
        ).fetchone() != ("nobody", True):
            pytest.fail("fixture requires the isolated Unix-socket server")
        fixture = Path(__file__).with_name("fixtures") / "index_official_read.sql"
        with conn.transaction(force_rollback=True):
            conn.execute(f"CREATE SCHEMA {SCHEMA}")
            conn.execute(f"SET LOCAL search_path TO {SCHEMA}, pg_catalog")
            conn.execute(
                fixture.read_text(encoding="utf-8").replace("__SCHEMA__", SCHEMA)
            )
            seed_catalog(conn)
            conn.execute(f"CREATE ROLE {READ_ROLE} NOLOGIN")
            conn.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {READ_ROLE}")
            conn.execute(
                f"GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA} TO {READ_ROLE}"
            )
            conn.execute(f"SET LOCAL ROLE {READ_ROLE}")
            yield conn


def test_index_official_resolver_publication_and_coverage(catalog_conn):
    def state(cutoff, head=None):
        return catalog_conn.execute(
            """SELECT status,native_available,event_id,positive_event_id
               FROM index_native_states('directory-b',%s,%s,ARRAY[%s])
               WHERE period='1d'""",
            (cutoff, head, ID),
        ).fetchone()

    assert state(FAILED - TICK) == ("bars", True, "event-positive", "event-positive")
    assert state(FAILED) == ("transport_error", True, "event-failed", "event-positive")
    assert state(FAILED, "coverage-a") == (
        "bars",
        True,
        "event-positive",
        "event-positive",
    )
    assert state(WITHDRAWN) == ("transport_error", False, "event-failed", None)
    assert state(RESTORED) == (
        "transport_error",
        True,
        "event-failed",
        "event-positive",
    )
    assert state(RESTORED, "none") == ("not_sampled", False, None, None)
    assert catalog_conn.execute(
        """SELECT available_at FROM index_eligible_snapshots(%s)
           WHERE version_identity='coverage-a'""",
        (RESTORED,),
    ).fetchone() == (POSITIVE,)


def test_index_official_reader_query_metadata_picker(catalog_conn):
    from market_data_foundation.historical.index_relational_reader import (
        RelationalIndexCatalogReader,
    )

    reader = RelationalIndexCatalogReader(
        SimpleNamespace(connection=catalog_conn, schema=SCHEMA),
        clock=lambda: RESTORED,
    )
    empty = reader.query(as_of=FIRST - TICK)
    assert (empty["snapshot_id"], empty["rows"]) == (None, [])

    before = reader.query(as_of=UPDATED - TICK, projection="summary")
    assert (before["snapshot_id"], before["available_at"]) == ("directory-a", FIRST)
    assert [r["name"] for r in before["rows"]] == ["样本沪指数"]
    assert before["coverage_snapshot_id"] == "coverage-a"
    assert before["coverage_summary"]["page"]["periods"]["1d"]["bars"] == 1

    after = reader.query(as_of=UPDATED, projection="summary", limit=1)
    assert (after["snapshot_id"], after["total"], after["next_offset"]) == (
        "directory-b",
        2,
        1,
    )
    assert {
        r["official_id"]
        for r in after["rows"]
        + reader.query(
            as_of=UPDATED,
            projection="summary",
            limit=1,
            offset=1,
            snapshot_id=after["snapshot_id"],
            coverage_snapshot_id=after["coverage_snapshot_id"],
        )["rows"]
    } == {ID, OTHER_ID}

    withdrawn = reader.metadata(as_of=WITHDRAWN)
    assert "rows" not in withdrawn
    assert (
        withdrawn["coverage_summary"]["catalog"]["periods"]["1d"]["transport_error"]
        == 1
    )
    assert (
        withdrawn["coverage_summary"]["catalog"]["periods"]["1d"]["native_available"]
        == 0
    )

    picked = reader.picker(search="009999", as_of=UPDATED - TICK)
    assert [(r["official_id"], r["official_name"]) for r in picked["rows"]] == [
        (ID, "样本沪指数")
    ]
    current = reader.picker(search="009999")
    assert [(r["official_id"], r["official_name"]) for r in current["rows"]] == [
        (ID, "样本沪指数新版")
    ]
    assert before["provider_requests"] == current["provider_requests"] == 0


def test_index_official_http_compiler_and_exhq(catalog_conn):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from market_data_foundation.historical.index_relational_reader import (
        RelationalIndexCatalogReader,
    )
    from market_data_foundation.web.tdx_index_catalog_api import catalog_router

    reader = RelationalIndexCatalogReader(
        SimpleNamespace(connection=catalog_conn, schema=SCHEMA),
        clock=lambda: RESTORED,
    )
    app = FastAPI()
    app.include_router(catalog_router(reader))
    prefix = "/api/r5/tdx/index/roster"
    filters = {"compiler": "样本协作机构", "as_of": UPDATED.isoformat()}
    with TestClient(app) as client:
        response = client.get(
            prefix + "/query", params={**filters, "projection": "summary"}
        )
        assert response.status_code == 200, response.text
        result = response.json()
        by_id = {row["official_id"]: row for row in result["rows"]}
        assert set(by_id) == {ID, OTHER_ID}
        assert {row["series"] for row in by_id.values()} == {"sse", "csi"}
        for row in by_id.values():
            assert row["daily_available"] is None
        native = by_id[ID]["native_kline"]["1d"]
        assert native["native_available"] is True
        assert native["route"]["quote_channel"] == "exhq"
        assert native["route"]["security_id"] == SECURITY
        assert by_id[OTHER_ID]["native_kline"]["1d"]["status"] == "not_sampled"
        assert result["provider_requests"] == 0

        metadata = client.get(prefix + "/metadata", params={**filters, "series": "csi"})
        assert metadata.status_code == 200, metadata.text
        assert metadata.json()["total"] == 1
        assert "rows" not in metadata.json()
        assert any(
            option["value"] == "样本协作机构"
            for option in metadata.json()["compiler_options"]
        )
        picker = client.get(prefix + "/picker", params={"search": "009999"})
        assert picker.status_code == 200, picker.text
        assert [row["official_id"] for row in picker.json()["rows"]] == [ID]

    with pytest.raises(InsufficientPrivilege), catalog_conn.transaction():
        catalog_conn.execute("UPDATE index_primary SET official_name='禁止更新'")
