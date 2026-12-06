"""GET-only compatibility on the mounted host with synthetic read bindings."""

from contextlib import nullcontext
from datetime import timedelta
from functools import partial
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from psycopg.errors import UndefinedFunction

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.fund_roster_postgres import fund_roster_session
from market_data_foundation.historical.index_kline import IndexKline
from market_data_foundation.historical.index_relational_reader import (
    RelationalIndexCatalogReader,
)
from market_data_foundation.historical.tdx_workbench_read import ArchivedWorkbench
from market_data_foundation.web.pce_dev_host import (
    CANDIDATE_ORIGIN,
    FULL_WORKBENCH_READ_ORIGIN,
)
from tests.test_cpi_timeseries_web_host import setup
from tests.test_index_kline_legacy_api import (
    BJ,
    EX,
    FRI,
    MON,
    NOW,
    SH,
    SSE,
    WED,
    RetainedFixture,
    row,
)
from tests.test_tdx_workbench_reads import (  # noqa: F401
    SCHEMA,
    JournalConnection,
    no_external_io,
)

TDX = "/api/r5/tdx"
LIST = TDX + "/etf/list"
DAILY = TDX + "/etf/daily"
INDEX = TDX + "/index/roster"
SECTOR = TDX + "/sector"
WORKBENCH = TDX + "/live-workbench"
INSTRUMENTS = LIST + "/instruments"
QUOTE = INDEX + "/quote"
STATUSES = ((LIST, "enabled"), (DAILY, "enabled"), (INDEX, "assembled"))
PATHS = {INSTRUMENTS, QUOTE, SECTOR + "/jobs", SECTOR + "/strategy"} | {
    base + "/status" for base, _ in STATUSES
}
EARLY = NOW - timedelta(minutes=20)
FIRST = NOW - timedelta(hours=2)
LATER = NOW - timedelta(minutes=10)
QUOTE_PINS = dict(snapshot_id="directory-held", coverage_snapshot_id="coverage-held")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def http(app, origin):
    return AsyncClient(
        transport=ASGITransport(app=app, client=("192.168.10.25", 2026)),
        base_url=origin,
    )


class FundConnection:
    def __init__(self, *, assembled=True):
        self.assembled = assembled
        self.cutoffs = []

    def transaction(self):
        return nullcontext()

    def execute(self, statement):
        if statement == "SELECT transaction_timestamp()":
            return SimpleNamespace(fetchone=lambda: (NOW,))
        assert statement == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"

    def cursor(self, *, row_factory):
        def execute(statement, params):
            text = statement.as_string()
            assert 'FROM "mdf_fund_fixture".etf_daily_at(' in text
            assert "min(trading_day) AS start" in text
            assert "max(trading_day) AS end" in text
            assert "GROUP BY market,instrument ORDER BY market,instrument" in text
            self.cutoffs.append(params[0])
            if not self.assembled:
                raise UndefinedFunction("synthetic catalog-only fixture")

        def fetchall():
            cutoff = self.cutoffs[-1]
            if cutoff < FIRST:
                return []
            return [
                dict(market=0, instrument="159999", start=WED, end=WED),
                dict(
                    market=1,
                    instrument="519999",
                    start=WED,
                    end=FRI if cutoff >= LATER else WED,
                ),
            ]

        return nullcontext(SimpleNamespace(execute=execute, fetchall=fetchall))


class Catalog:
    coverage_context = RelationalIndexCatalogReader.coverage_context

    def select(self, cutoff, snapshot_id, *, projection):
        rows = [
            dict(version_identity=vid, available_at=at, has_official_series=True)
            for vid, at in (("directory-held", FIRST), ("directory-later", LATER))
            if at <= cutoff and snapshot_id in (None, vid)
        ]
        require(not snapshot_id or rows, "tdx_index_directory_snapshot_unavailable")
        return rows[-1] if rows else None

    def fetch(self, statement, params):
        if "index.kline-coverage" in statement:
            return [
                dict(version_identity=vid, available_at=at)
                for vid, at in (("coverage-held", FIRST), ("coverage-later", LATER))
                if at <= params[0]
            ]
        if "min(e.available_at)" in statement:
            return [{"bound": LATER}]
        assert "index_resolved_routes" in statement
        return [dict(official_id=SSE, security_id=sid) for sid in (SH, EX, BJ)]

    def revoked_periods(self, params):
        return set()


class RetainedIndex(IndexKline):
    def __init__(self):
        self.conn, self.head, self.catalog = object(), NOW, Catalog()
        self.store = RetainedFixture()
        self.store.ensure_ready = lambda _conn: None
        self.store.rows = [
            row(MON, version="read-through:synthetic-older"),
            row(WED),
            row(FRI),
            row(FRI, available=LATER),
            row(MON, sid=EX, official=SSE, period="1w"),
        ]


@pytest.mark.anyio
async def test_default_host_advertises_seven_gets_and_missing_bindings(
    tmp_path, monkeypatch
):
    app, *_ = setup(tmp_path, monkeypatch)
    async with http(app, CANDIDATE_ORIGIN) as client:
        paths = (await client.get("/openapi.json")).json()["paths"]
        assert all(set(paths[path]) == {"get"} for path in PATHS)
        for base, key in STATUSES:
            response = await client.get(base + "/status")
            assert response.status_code == 200
            body = response.json()
            assert body[key] is body["collect"] is False
            assert body["strategy"] is None and body["provider_requests"] == 0
        for path, params, classification in (
            (INSTRUMENTS, {}, "tdx_etf_reader_not_assembled"),
            (
                QUOTE,
                {"security_id": SH, "period": "1d"},
                "tdx_index_directory_runtime_not_assembled",
            ),
        ):
            response = await client.get(path, params=params)
            assert response.status_code == 503
            assert response.json() == dict(
                classification=classification, provider_requests=0
            )


@pytest.mark.anyio
async def test_18768_mounts_each_read_and_does_not_promote_archived_collection(
    tmp_path, monkeypatch
):
    index = RetainedIndex()
    fund = FundConnection()
    journal = JournalConnection()
    journal.rows[0]["state"] = "RUNNING"
    journal.rows[0].pop("finished_at")
    archive = ArchivedWorkbench(journal, SCHEMA)
    app, _, database_calls, *_ = setup(
        tmp_path,
        monkeypatch,
        dev_origin=FULL_WORKBENCH_READ_ORIGIN,
        fund_roster_read_session=fund_roster_session(
            "mdf_fund_fixture", connector=lambda: nullcontext(fund)
        ),
        index_roster_read_session=partial(nullcontext, index.catalog),
        index_kline_read_session=partial(nullcontext, index),
        etf_kline_read_session=lambda: pytest.fail(
            "status must not open the K-line session"
        ),
        tdx_workbench_read_session=partial(nullcontext, archive),
    )
    async with http(app, FULL_WORKBENCH_READ_ORIGIN) as client:
        paths = (await client.get("/openapi.json")).json()["paths"]
        assert all(set(paths[path]) == {"get"} for path in PATHS)
        assert all(set(methods) <= {"get", "head"} for methods in paths.values())
        for base, key in STATUSES:
            response = await client.get(base + "/status")
            assert response.status_code == 200
            body = response.json()
            assert body[key] is True and body["collect"] is False
            assert body["qualification"]["live"] == "NOT_ADMITTED"
            assert body["provider_requests"] == 0
            assert body["strategy"] == (
                WORKBENCH + "/etf-daily/strategy" if base == DAILY else None
            )
            if base != INDEX:
                assert body["classification"] == "tdx_etf_live_not_assembled"
                assert body["qualification"]["economic_units"] == "NOT_CONVERTED"
            else:
                assert body["qualification"]["lifecycle"] == "UNKNOWN"
        archived = (await client.get(WORKBENCH + "/etf-daily/strategy")).json()
        assert archived["exists"] is archived["configured_enabled"] is True
        assert archived["latest_execution"]["state"] == "RUNNING"
        assert archived["enabled"] is None and archived["write_eligible"] is False

        before_sector = len(journal.calls)
        jobs = (await client.get(SECTOR + "/jobs")).json()
        strategy = (await client.get(SECTOR + "/strategy")).json()
        limitation = "retained_replay_only; live_sector_executor_not_qualified"
        assert jobs == dict(jobs=[], collect=False, limitation=limitation)
        assert strategy == dict(
            exists=False, enabled=False, strategy=None, limitation=limitation
        )
        assert len(journal.calls) == before_sector

        response = await client.get(INSTRUMENTS)
        assert (
            response.status_code == 200
            and response.headers["cache-control"] == "no-store"
        )
        assert response.json() == dict(
            as_of=NOW.isoformat(),
            rows=[
                dict(market=0, instrument="159999", start=str(WED), end=str(WED)),
                dict(market=1, instrument="519999", start=str(WED), end=str(FRI)),
            ],
            provider_requests=0,
            query_defaults=dict(start=str(WED), end=str(FRI)),
        )
        assert (
            await client.get(INSTRUMENTS, params={"as_of": EARLY.isoformat()})
        ).json()["query_defaults"]["end"] == str(WED)
        before = FIRST - timedelta(microseconds=1)
        assert (
            await client.get(INSTRUMENTS, params={"as_of": before.isoformat()})
        ).json() == dict(
            rows=[],
            as_of=before.isoformat(),
            provider_requests=0,
            query_defaults=dict(start=None, end=None),
        )
        for params, classification in (
            ({"as_of": "bad"}, "tdx_etf_parameters"),
            ({"as_of": "2026-11-28"}, "naive_time"),
            ([("as_of", "a"), ("as_of", "b")], "tdx_etf_parameters"),
            ({"version": "other"}, "tdx_etf_parameters"),
        ):
            response = await client.get(INSTRUMENTS, params=params)
            assert (
                response.status_code == 400
                and response.json()["classification"] == classification
            )
        assert fund.cutoffs == [NOW, EARLY, before]
        fund.assembled = False
        response = await client.get(INSTRUMENTS)
        assert response.status_code == 503
        assert response.json()["classification"] == "tdx_etf_reader_not_assembled"

        pinned = dict(
            security_id=SH, period="day", as_of=EARLY.isoformat(), limit=1, **QUOTE_PINS
        )
        page = (await client.get(QUOTE, params=pinned)).json()
        ordinary_path = TDX + "/index/daily/query"
        ordinary = (await client.get(ordinary_path, params=pinned)).json()
        assert ordinary["rows"] == page["rows"]
        assert ordinary["total"] == 3 and ordinary["coverage_start"] == str(MON)
        assert ordinary["coverage_snapshot_id"] == "coverage-held"
        assert page["snapshot_id"] == "directory-held"
        assert "coverage_snapshot_id" not in page
        assert page["coverage_start"] == str(WED)
        unpinned = {
            key: value for key, value in pinned.items() if key != "coverage_snapshot_id"
        }
        old_quote_without_pin = (await client.get(QUOTE, params=unpinned)).json()
        assert old_quote_without_pin["coverage_start"] == str(MON)
        assert old_quote_without_pin["total"] == 3
        assert "coverage_snapshot_id" not in old_quote_without_pin
        assert index.store.last_read[0]["upper"] is None
        assert not index.store.last_read[0]["exclude_read_through"]
        pinned_without_coverage = (
            await client.get(QUOTE, params=pinned | {"coverage_snapshot_id": "none"})
        ).json()
        assert pinned_without_coverage == page
        assert page["as_of"] == EARLY.isoformat() and page["period"] == "1d"
        assert page["local_only"] and page["provider_requests"] == 0
        assert page["total"] == 2 and page["next_offset"] == 1
        assert page["rows"][0]["Close"] == 127025 and page["rows"][0]["date"] == str(
            FRI
        )
        assert index.store.last_read[0]["security_ids"] == [SH]
        assert index.store.last_read[0]["upper"] == "none"
        assert index.store.last_read[0]["upper_at"] is None
        assert index.store.last_read[0]["exclude_read_through"]
        following = (await client.get(QUOTE, params=pinned | {"offset": 1})).json()
        assert (
            following["rows"][0]["date"] == str(WED)
            and following["next_offset"] is None
        )
        current = (
            await client.get(QUOTE, params={"security_id": SH, "period": "1d"})
        ).json()
        assert current["snapshot_id"] == "directory-later"
        assert "coverage_snapshot_id" not in current
        week = (
            await client.get(
                QUOTE, params=pinned | {"security_id": EX, "period": "week"}
            )
        ).json()
        assert week["period"] == "1w" and week["rows"][0]["security_id"] == EX
        assert week["rows"][0]["is_final"] is False
        assert "Close" not in week["rows"][0]
        empty = (
            await client.get(
                QUOTE, params=pinned | {"security_id": BJ, "period": "week"}
            )
        ).json()
        assert empty["rows"] == [] and empty["coverage_status"] == "empty"
        for changes, classification in (
            ({"version": "other"}, "tdx_index_quote_parameters"),
            (
                [("period", "1d"), ("period", "1w"), ("security_id", SH)],
                "tdx_index_quote_parameters",
            ),
            ({"security_id": ""}, "tdx_index_quote_identity_required"),
            ({"security_id": "index:1:000099"}, "tdx_index_quote_identity_unverified"),
            (
                {"coverage_snapshot_id": "coverage-later"},
                "index_coverage_snapshot_unavailable",
            ),
            (
                {"snapshot_id": "directory-later"},
                "tdx_index_directory_snapshot_unavailable",
            ),
        ):
            response = await client.get(
                QUOTE, params=pinned | changes if isinstance(changes, dict) else changes
            )
            assert (
                response.status_code == 400
                and response.json()["classification"] == classification
            )
    assert database_calls == []
