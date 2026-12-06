"""Synthetic calendar API compatibility; all storage is an in-memory SQL fixture."""

import json
import runpy
import socket
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest
import requests
from fastapi.testclient import TestClient

from market_data_foundation.historical.ashare_calendar import ASSET, PREFIX, STRATEGY
from market_data_foundation.web.ashare_calendar_api import calendar_router
from market_data_foundation.web.ashare_calendar_read import (
    CalendarJsonJobs,
    CalendarReadHost,
    calendar_pg_host,
    load_calendar_read_host,
)
from market_data_foundation.web.cpi_api import create_app

YEAR = 2042
START, END = date(YEAR, 1, 1), date(YEAR, 1, 5)
PUBLISHED = datetime(YEAR - 1, 12, 12, 2, 3, 4, 123456, UTC)
CORRECTED = PUBLISHED + timedelta(seconds=1)
TRADED = datetime(YEAR, 1, 3, 8, 0, 0, 654321, UTC)
TICK = timedelta(microseconds=1)
JOB_ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("calendar compatibility attempted external IO")

    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    for name in ("connect", "connect_ex", "bind", "listen"):
        monkeypatch.setattr(socket.socket, name, forbidden)


class ReadSQL:
    """Return synthetic result rows; run the real public PgStore read methods."""

    def __init__(self):
        self.statements, self.result = [], []
        self.publications = [
            (
                YEAR,
                [START],
                PUBLISHED,
                dict(
                    source="state_council_holiday_notice",
                    url="https://calendar.example.test/prearranged",
                    holiday_windows={"合成休市": [str(START), str(START)]},
                ),
            ),
            (
                YEAR,
                [START],
                CORRECTED,
                dict(
                    source="sse_annual_notice",
                    url="https://calendar.example.test/confirmed",
                    supplement_days={str(START + timedelta(days=1)): False},
                ),
            ),
        ]

    def transaction(self):
        return nullcontext()

    def execute(self, statement, params=()):
        self.statements.append((statement, params))
        if statement.startswith("SET TRANSACTION"):
            assert statement.endswith("REPEATABLE READ READ ONLY")
        elif statement.startswith("SELECT holidays,available_at,evidence"):
            assert "available_at <= %s" in statement
            year, cutoff = params
            visible = [p for p in self.publications if p[0] == year and p[2] <= cutoff]
            self.result = [max(visible, key=lambda p: p[2])[1:]] if visible else []
        elif statement.startswith("SELECT DISTINCT year"):
            assert "available_at <= %s" in statement
            self.result = sorted(
                {(p[0],) for p in self.publications if p[2] <= params[0]}
            )
        elif "count(*) FROM versions WHERE volume > 0" in statement:
            assert "available_at <= %(cutoff)s" in statement
            assert "mdf_tdx_daily" in statement
            day = START + timedelta(days=2)
            self.result = (
                [(day, 0, 2), (day, 1, 3)]
                if params["cutoff"] >= TRADED
                and params["start"] <= day <= params["end"]
                else []
            )
        else:
            pytest.fail("unexpected SQL in calendar read fixture")
        return self

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result

    def __iter__(self):
        return iter(self.result)


@pytest.fixture
def bound():
    annual, trades = ReadSQL(), ReadSQL()
    opens = []

    def connect(name, connection):
        opens.append(name)
        return nullcontext(connection)

    host = calendar_pg_host(
        lambda: connect("annual", annual),
        history_connector=lambda: connect("trades", trades),
    )
    host = replace(host, clock=lambda: TRADED)
    return host, annual, trades, opens


def client(host=None):
    app = create_app()
    app.include_router(calendar_router(host))
    return TestClient(app)


def query(http, **params):
    return http.get(
        PREFIX + "/query", params=dict(start=str(START), end=str(END)) | params
    )


def checked(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_public_pg_reads_are_lazy_and_keep_exact_calendar_and_trade_contract(bound):
    host, annual, trades, opens = bound
    with client(host) as http:
        checked(http.get(PREFIX + "/help"))
        assert opens == []
        result = checked(query(http))
    assert result["asset"] == ASSET and result["revision"] == "r1"
    assert result["as_of"] == TRADED.isoformat()
    assert result["provider_requests"] == 0
    assert result["total"] == 5 and result["offset"] == 0 and result["limit"] == 100
    assert result["next_offset"] is None
    assert len(result["rows"]) == 5
    assert result["years"][0]["available_at"] == CORRECTED.isoformat()
    assert result["years"][0]["evidence"]["source"] == "sse_annual_notice"
    assert result["rows"][1]["reason"] == "EXCHANGE_SUPPLEMENT"
    assert result["rows"][1]["is_open"] is False
    assert result["rows"][2]["history_state"] == "CONFIRMED_OPEN"
    assert result["rows"][2]["markets_with_positive_volume"] == {"sz": 2, "sh": 3}
    assert result["history_error"] is None
    assert opens == ["annual", "trades"]
    for connection in (annual, trades):
        assert connection.statements[0][0].endswith("READ ONLY")
        assert all(
            s.startswith(("SELECT", "SET", "WITH")) for s, _ in connection.statements
        )


def test_cutoff_one_microsecond_before_exact_and_after_publication_and_trade(bound):
    host, _, _, _ = bound
    with client(host) as http:
        before = checked(query(http, as_of=(PUBLISHED - TICK).isoformat()))
        exact = checked(query(http, as_of=PUBLISHED.isoformat()))
        pre_correction = checked(query(http, as_of=(CORRECTED - TICK).isoformat()))
        correction = checked(query(http, as_of=CORRECTED.isoformat()))
        after = checked(query(http, as_of=(CORRECTED + TICK).isoformat()))
        pre_trade = checked(query(http, as_of=(TRADED - TICK).isoformat()))
        trade = checked(query(http, as_of=TRADED.isoformat()))
    assert before["summary"]["unknown_days"] == 5
    assert all(r["is_open"] is None for r in before["rows"])
    assert exact["years"][0]["state"] == "PREARRANGED"
    assert pre_correction["rows"] == exact["rows"]
    assert correction["years"][0]["state"] == "EXCHANGE_CONFIRMED"
    assert correction["rows"] == after["rows"]
    assert exact["rows"][1]["is_open"] is True
    assert correction["rows"][1]["is_open"] is False
    assert pre_trade["rows"][2]["history_state"] == "UNVERIFIED"
    assert trade["rows"][2]["history_state"] == "CONFIRMED_OPEN"


def test_pages_pin_as_of_keep_whole_range_counts_and_read_only_page_history(bound):
    host, _, trades, _ = bound
    with client(host) as http:
        full = checked(query(http))
        pages = [
            checked(query(http, offset=i, limit=2, as_of=full["as_of"]))
            for i in (0, 2, 4, 6)
        ]
    assert [r for page in pages for r in page["rows"]] == full["rows"]
    assert [p["next_offset"] for p in pages] == [2, 4, None, None]
    for page in pages:
        assert page["summary"] == full["summary"]
        assert page["years"] == full["years"]
        assert page["as_of"] == full["as_of"]
        assert page["total"] == 5
    counts = [p for s, p in trades.statements if "count(*) FROM versions" in s]
    assert [(p["start"], p["end"]) for p in counts] == [
        (START, END),
        (START, START + timedelta(days=1)),
        (START + timedelta(days=2), START + timedelta(days=3)),
        (END, END),
    ]


def test_later_publication_does_not_change_pinned_page(bound):
    host, annual, _, _ = bound
    with client(host) as http:
        first = checked(query(http, limit=2))
        annual.publications.append(
            (
                YEAR,
                [START, START + timedelta(days=2)],
                TRADED + TICK,
                dict(source="sse_annual_notice"),
            )
        )
        later = checked(query(http, offset=2, limit=2, as_of=first["as_of"]))
        changed = checked(
            query(http, offset=2, limit=2, as_of=(TRADED + TICK).isoformat())
        )
    assert later["rows"][0]["is_open"] is True
    assert later["years"] == first["years"]
    assert later["summary"] == first["summary"]
    assert changed["rows"][0]["is_open"] is False


def test_trade_proof_conflict_and_unpublished_schedule_stay_separate(bound):
    host, annual, _, _ = bound
    annual.publications[-1][-1]["supplement_days"][str(START + timedelta(days=2))] = (
        False
    )
    with client(host) as http:
        conflict = checked(query(http))
        annual.publications.clear()
        unplanned = checked(query(http))
    assert conflict["rows"][2]["is_open"] is False
    assert conflict["rows"][2]["history_state"] == "PLANNED_CLOSED_WITH_TRADES"
    assert unplanned["rows"][2]["is_open"] is None
    assert unplanned["rows"][2]["history_state"] == "OBSERVED_OPEN_NO_PLAN"
    assert unplanned["rows"][0]["history_state"] == "UNVERIFIED"
    assert unplanned["summary"]["unknown_days"] == 5


def test_cross_year_publication_spill_and_missing_year_are_not_inferred(bound):
    host, annual, _, _ = bound
    spill = date(YEAR - 1, 12, 31)
    annual.publications[-1][1].append(spill)
    with client(host) as http:
        before = checked(
            query(http, start=str(spill), end=str(spill), as_of=PUBLISHED.isoformat())
        )
        exact = checked(
            query(http, start=str(spill), end=str(spill), as_of=CORRECTED.isoformat())
        )
        unknown = checked(
            query(http, start=f"{YEAR + 1}-01-01", end=f"{YEAR + 1}-01-02")
        )
    assert before["rows"][0]["is_open"] is None
    assert exact["rows"][0]["is_open"] is False
    assert exact["rows"][0]["available_at"] == CORRECTED.isoformat()
    assert exact["years"][0]["state"] == "MISSING"
    assert unknown["summary"]["missing_years"] == [YEAR + 1]
    assert all(r["is_open"] is None for r in unknown["rows"])


@pytest.mark.parametrize(
    "params",
    [
        {"start": "1989-12-31"},
        {"end": "2101-01-01"},
        {"start": str(END), "end": str(START)},
        {"start": "2042-02-30"},
        {"as_of": "2042-01-01T00:00:00"},
        {"as_of": ""},
        {"offset": -1},
        {"limit": 0},
        {"limit": 1001},
        {"market": "sh"},
        {"snapshot_id": "synthetic"},
    ],
)
def test_invalid_requests_do_not_open_calendar_input(bound, params):
    host, _, _, opens = bound
    with client(host) as http:
        checked(query(http, **params), 400)
    assert opens == []


def test_duplicate_missing_and_typed_parameters(bound):
    host, _, _, opens = bound
    with client(host) as http:
        checked(http.get(PREFIX + f"/query?start={START}&start={END}&end={END}"), 400)
        checked(http.get(PREFIX + "/query"), 422)
        checked(query(http, offset="1.5"), 422)
    assert opens == []


def test_preview_uses_one_row_full_summary_and_no_trade_dependency(bound):
    host, _, _, opens = bound
    with client(host) as http:
        preview = checked(
            http.get(PREFIX + "/preview", params=dict(start=str(START), end=str(END)))
        )
        assert opens == ["annual"]
        result = checked(query(http))
        checked(
            http.get(
                PREFIX + "/preview",
                params=dict(start=str(START), end=str(END), as_of=TRADED.isoformat()),
            ),
            400,
        )
    assert preview["rows"] == result["rows"][:1]
    assert preview["total"] == result["total"] == 5
    assert preview["summary"] == result["summary"]
    assert preview["limit"] == 1 and preview["next_offset"] == 1


def test_missing_bindings_and_history_failure_remain_explicit(bound):
    host, _, _, _ = bound
    with client() as http:
        checked(http.get(PREFIX + "/help"))
        for suffix, reason in (
            ("/query", "calendar_read_not_configured"),
            ("/preview", "calendar_read_not_configured"),
            ("/status", "calendar_read_not_configured"),
            ("/jobs", "calendar_jobs_read_not_configured"),
            ("/jobs/" + JOB_ID, "calendar_jobs_read_not_configured"),
            ("/strategy", "calendar_strategy_read_not_configured"),
        ):
            params = (
                dict(start=str(START), end=str(END))
                if suffix in {"/query", "/preview"}
                else {}
            )
            assert (
                checked(http.get(PREFIX + suffix, params=params), 503)["classification"]
                == reason
            )
    with client(replace(host, history_scope=None)) as http:
        result = checked(query(http))
        assert result["history_error"] == "calendar_history_read_not_configured"
        assert all(r["history_state"] == "UNVERIFIED" for r in result["rows"])
        status = checked(http.get(PREFIX + "/status"))
        assert (
            status["strategy"]["classification"]
            == "calendar_strategy_read_not_configured"
        )
        assert (
            status["capability_enabled"] is None and status["write_eligible"] is False
        )

    @contextmanager
    def failed():
        raise TimeoutError("synthetic diagnostic must not escape")
        yield

    with client(replace(host, history_scope=failed)) as http:
        result = checked(query(http))
        assert result["history_error"] == "TimeoutError"
        assert "synthetic diagnostic" not in json.dumps(result)
    with client(replace(host, calendar_scope=failed)) as http:
        result = checked(query(http), 503)
        assert result["classification"] == "calendar_read_unavailable"
        assert "synthetic diagnostic" not in json.dumps(result)


def receipt():
    return dict(
        request_id=JOB_ID,
        asset=ASSET,
        command=dict(request_id=JOB_ID, start=str(START), end=str(END)),
        state="COMPLETE",
        origin="periodic",
        strategy_id=STRATEGY,
        created_at=TRADED.isoformat(),
        provider_requests=0,
        results=[],
    )


def test_original_json_receipt_and_explicit_strategy_never_construct_writer(
    bound, tmp_path
):
    host, _, _, opens = bound
    jobs = CalendarJsonJobs(tmp_path / "jobs")
    assert not jobs.directory.exists()
    with client(CalendarReadHost(jobs=jobs)) as http:
        checked(http.get(PREFIX + "/jobs"), 503)
    assert not jobs.directory.exists()
    jobs.directory.mkdir()
    record = receipt()
    path = jobs.directory / (JOB_ID + ".json")
    path.write_text(json.dumps(record))
    (jobs.directory / "configuration.json").write_text("{}")
    strategy = dict(
        id=STRATEGY,
        enabled=False,
        configured_enabled=False,
        capability_enabled=True,
        worker_online=False,
        write_eligible=True,
        timer_state="inactive",
        source="synthetic-calendar.timer",
        maintenance_error="synthetic_maintenance_unverified",
        latest_execution=record,
    )
    before = {p.name: p.read_bytes() for p in jobs.directory.iterdir()}
    with client(replace(host, jobs=jobs, strategy_reader=lambda: strategy)) as http:
        assert checked(http.get(PREFIX + "/jobs")) == dict(jobs=[record])
        assert checked(http.get(PREFIX + "/jobs/" + JOB_ID)) == record
        assert opens == []
        observed = checked(http.get(PREFIX + "/strategy"))
        assert observed == dict(strategy, write_eligible=False)
        status = checked(http.get(PREFIX + "/status"))
        assert status["years"][0]["available_at"] == CORRECTED.isoformat()
        assert status["strategy"] == observed
        assert status["maintenance_error"] == strategy["maintenance_error"]
        assert status["defaults"] == dict(
            start=f"{YEAR}-01-01", end=f"{YEAR + 1}-12-31"
        )
        for suffix in ("/jobs", "/strategy", "/jobs/resume"):
            assert http.post(PREFIX + suffix, json={}).status_code == 405
        checked(http.get(PREFIX + "/jobs/../../configuration"), 404)
        checked(http.get(PREFIX + "/jobs/not-a-uuid"), 400)
        missing = checked(
            http.get(PREFIX + "/jobs/22222222-2222-4222-8222-222222222222"), 404
        )
        assert missing["classification"] == "job_not_found"
    assert {p.name: p.read_bytes() for p in jobs.directory.iterdir()} == before
    path.write_text("{invalid-json")
    with client(replace(host, jobs=jobs)) as http:
        checked(http.get(PREFIX + "/jobs"), 503)
        checked(http.get(PREFIX + "/jobs/" + JOB_ID), 503)


def test_legacy_lazy_calendar_input_is_used_without_daily_runtime(bound):
    host, _, _, opens = bound
    calls = []

    @contextmanager
    def legacy_lazy_input():
        calls.append("legacy-calendar")
        with host.calendar_scope() as store:
            yield store

    injected = CalendarReadHost(calendar_scope=legacy_lazy_input, clock=host.clock)
    with client(injected) as http:
        assert calls == opens == []
        result = checked(query(http))
    assert calls == ["legacy-calendar"] and opens == ["annual"]
    assert result["years"][0]["available_at"] == CORRECTED.isoformat()


def test_public_composition_installs_gets_and_keeps_other_readers(
    bound, tmp_path, monkeypatch
):
    from tests.test_cpi_timeseries_web_host import client as public_client
    from tests.test_cpi_timeseries_web_host import setup

    host, _, _, opens = bound
    app, _, connections, _, _, calls, source = setup(
        tmp_path, monkeypatch, calendar_read_host=host
    )
    assert opens == connections == calls == []
    paths = {
        r.path: r.methods
        for r in app.routes
        if getattr(r, "path", "").startswith(PREFIX)
    }
    assert paths == {
        PREFIX + suffix: {"GET"}
        for suffix in (
            "/query",
            "/preview",
            "/status",
            "/help",
            "/jobs",
            "/jobs/{identity}",
            "/strategy",
        )
    }
    with public_client(app) as http:
        checked(query(http))
        checked(http.get("/api/r5/cpi/timeseries/status"))
        checked(http.get("/api/r5/tdx/sector/statistics/help"))
        for suffix in ("/jobs", "/strategy"):
            assert http.post(PREFIX + suffix, json={}).status_code == 405
    assert source.calls == 0


def test_launcher_passes_optional_host_without_materializing_tdx(
    bound, tmp_path, monkeypatch
):
    host, _, _, opens = bound
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setitem(
        sys.modules, "synthetic_calendar_host", SimpleNamespace(build=lambda: host)
    )
    assert load_calendar_read_host("synthetic_calendar_host:build") is host
    main = runpy.run_path(str(scripts / "mdf_cpi_timeseries_web.py"))["main"]
    globals_ = main.__globals__
    monkeypatch.setattr(globals_["os"], "umask", lambda _: None)
    monkeypatch.setitem(globals_, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "web/dist").mkdir(parents=True)
    (tmp_path / "web/dist/index.html").write_text("synthetic UI")
    build = Mock(return_value=object())
    server = Mock()
    server.__enter__ = Mock(return_value=server)
    server.__exit__ = Mock(return_value=False)
    monkeypatch.setitem(globals_, "create_timeseries_preview", build)
    monkeypatch.setitem(globals_, "ThreadingHTTPServer", Mock(return_value=server))
    args = [
        "launcher",
        "--opt-in-timeseries-web",
        "--environment-id",
        "synthetic",
        "--pg-role",
        "synthetic",
        "--pce-schema-owner",
        "synthetic",
        "--pce-schema-oid",
        "1",
    ]
    for option in (
        "config-directory",
        "package-store-directory",
        "schedule-path",
        "job-directory",
    ):
        args += ["--" + option, str(tmp_path / option)]
    for extra, expected in (
        ([], None),
        (["--calendar-read-factory", "synthetic_calendar_host:build"], host),
    ):
        monkeypatch.setattr(sys, "argv", args + extra)
        main()
        assert build.call_args.kwargs["calendar_read_host"] is expected
        assert build.call_args.kwargs["tdx_runtime"] is None
    assert opens == []
