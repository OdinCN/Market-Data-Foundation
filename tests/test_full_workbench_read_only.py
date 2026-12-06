"""The native 18768 launcher composes an independently read-only workbench."""

import importlib
import io
import json
import sys
from contextlib import contextmanager, nullcontext
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from market_data_foundation.historical.tdx_board_roster_contract import (
    PREFIX as BOARD_ROSTER,
)
from market_data_foundation.historical.tdx_p0_contract import PREFIX as DAILY
from market_data_foundation.historical.tdx_roster import PREFIX as ROSTER
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.web.native_package_store import NativePackageStore
from market_data_foundation.web.pce_dev_host import (
    FULL_WORKBENCH_READ_LISTENER,
    FULL_WORKBENCH_READ_ORIGIN,
    admitted,
)
from market_data_foundation.web.tdx_daily_api import LocalDailyRuntime
from tests import test_readonly_host as old
from tests.test_readonly_host import no_external_io  # noqa: F401
from tests.test_tdx_daily_query import DAY, ReadStore, at, local

ORIGIN = FULL_WORKBENCH_READ_ORIGIN
HOST = ORIGIN.removeprefix("http://")
PEER = ("192.168.10.25", 12345)


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    module = importlib.import_module("mdf_cpi_timeseries_web")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module.os, "umask", lambda mask: 0)
    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / "packages").exists()
    args = [
        str(module.__file__),
        "--opt-in-timeseries-web",
        "--full-workbench-read-only",
        "--config-directory",
        str(tmp_path / "config"),
        "--package-store-directory",
        str(tmp_path / "packages"),
        "--environment-id",
        "synthetic-host",
        "--pg-role",
        "market_data_foundation_dev",
        "--pce-schema-owner",
        "synthetic_owner",
        "--pce-schema-oid",
        "12345",
        "--schedule-path",
        str(tmp_path / "schedule.json"),
        "--job-directory",
        str(tmp_path / "jobs"),
    ]
    monkeypatch.setattr(sys, "argv", args)
    return module


@pytest.mark.parametrize(
    "options",
    [
        ("--tdx-dev-port", "18766"),
        ("--tdx-dev-port", "18767"),
        ("--allow-package-config-save",),
        ("--allow-collect",),
        ("--allow-ppi-collect",),
        ("--allow-pce-collect",),
        ("--allow-employment-collect",),
        ("--allow-consumption-collect",),
        ("--allow-retail-collect",),
        ("--allow-retail-source-query",),
        ("--allow-gdp-collect",),
        ("--allow-gdp-source-query",),
        ("--allow-claims-collect",),
        ("--allow-claims-source-query",),
        ("--allow-jolts-collect",),
        ("--allow-jolts-source",),
        ("--allow-m3-collect",),
        ("--allow-m3-source-query",),
        ("--allow-financial-collect",),
        ("--allow-financial-strategy",),
        ("--allow-unified-dev-macro-operations",),
        ("--allow-tdx-collect",),
        ("--allow-tdx-source-query",),
        ("--tdx-state-directory", "state"),
        ("--tdx-driver", "driver"),
        ("--tdx-endpoint", "example.invalid:7709"),
        ("--tdx-etf-weekly-driver", "driver"),
        ("--tdx-etf-weekly-driver-sha256", "digest"),
        ("--worker-window-state", "state"),
    ],
)
def test_conflicts_rejected_before_startup(launcher, options, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("profile conflict must fail before assembly")

    monkeypatch.setattr(launcher, "create_timeseries_preview", forbidden)
    monkeypatch.setattr(launcher, "ThreadingHTTPServer", forbidden)
    sys.argv.extend(options)
    with pytest.raises(SystemExit) as stop:
        launcher.main()
    assert stop.value.code == 2
    assert list(Path.cwd().iterdir()) == []


@pytest.fixture
def app_and_handler(launcher, tmp_path, monkeypatch, request):
    _, previous, *_ = old.setup(tmp_path, monkeypatch, enabled_caps=("cpi",))
    settings = previous.settings
    sys.argv[sys.argv.index("--config-directory") + 1] = str(settings.config_directory)
    sys.argv[sys.argv.index("--package-store-directory") + 1] = str(
        settings.package_store_directory
    )
    ui = tmp_path / "web/dist"
    (ui / "assets").mkdir(parents=True)
    (ui / "index.html").write_text(
        '<html><script src="/assets/app.js"></script></html>'
    )
    (ui / "assets/app.js").write_text('document.title = "synthetic workbench";')

    from market_data_foundation.historical import tdx_board_roster_postgres
    from market_data_foundation.storage import tdx_p0

    def unavailable_default_connection():
        raise AssertionError("unexpected host PostgreSQL binding")

    monkeypatch.setattr(tdx_p0, "connect", unavailable_default_connection)
    calls = []

    def query(**params):
        calls.append(params)
        return {"rows": [{"sector_id": "tdx:board:sh:880302"}]}

    @contextmanager
    def board_session():
        yield SimpleNamespace(query=query)

    def use_schema(schema):
        assert schema == "mdf_synthetic_board_schema"
        return board_session

    monkeypatch.setattr(tdx_board_roster_postgres, "board_roster_session", use_schema)
    sys.argv.extend(
        [
            "--allow-cpi-local-read",
            "--allow-pce-local-read",
            "--tdx-index-roster-schema",
            "mdf_p3_canonical_kernel_r1_synthetic",
            "--tdx-fund-public-schema",
            "mdf_fund_synthetic",
            "--tdx-etf-kline-public-schema",
            "mdf_fund_synthetic",
            "--tdx-board-roster-schema",
            "mdf_synthetic_board_schema",
            "--tdx-board-kline-public-schema",
            "mdf_sector_synthetic",
            "--tdx-board-statistics-public-schema",
            "mdf_sector_synthetic",
            "--tdx-stock-weekly-public-schema",
            "mdf_stock_synthetic",
        ]
    )
    if getattr(request, "param", None) == "stock":
        from market_data_foundation.web import tdx_daily_api

        def prohibited(*_args, **_kwargs):
            pytest.fail("read profile must not create an executor or driver")

        for name in ("GoDailySource", "DailyRuntime", "DailyJobs", "DailyStrategy"):
            monkeypatch.setattr(tdx_daily_api, name, prohibited)
        sys.argv.append("--tdx-stock-local-read")
    build_app = launcher.create_timeseries_preview

    def create(settings, **options):
        assert all(
            options[name] is not None
            for name in (
                "index_roster_read_session",
                "index_kline_read_session",
                "fund_roster_read_session",
                "etf_kline_read_session",
                "board_roster_read_session",
                "board_kline_read_session",
                "board_statistics_read_session",
                "stock_weekly_read_session",
            )
        )
        assert all(
            options[name] is None
            for name in ("tdx_runtime", "worker_control", "etf_weekly_readthrough")
        )
        return build_app(settings, connector=previous.connector, **options)

    monkeypatch.setattr(launcher, "create_timeseries_preview", create)
    started = []

    class RecordingServer:
        def __init__(self, listener, handler):
            assert listener == FULL_WORKBENCH_READ_LISTENER
            assert handler is launcher.FullWorkbenchReadHandler

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def serve_forever(self):
            started.append(self.app)

    monkeypatch.setattr(launcher, "ThreadingHTTPServer", RecordingServer)
    launcher.main()
    [app] = started
    return app, object.__new__(launcher.FullWorkbenchReadHandler), calls


def test_native_main_dispatches_existing_ui_packages_and_reader(
    app_and_handler, monkeypatch
):
    app, handler, calls = app_and_handler
    store = app.state.timeseries_runtime.packages.store
    assert isinstance(store, NativePackageStore)
    original_open = Path.open
    modes = []

    def watch_open(path, mode="r", *args, **kwargs):
        if path == store.lock_path:
            modes.append(mode)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watch_open)
    handler.server = SimpleNamespace(app=app)
    handler.client_address = PEER
    handler.headers = Message()
    handler.headers["Host"] = HOST
    handler.command = "GET"
    handler.rfile = io.BytesIO()
    handler.respond = lambda *response: response

    handler.path = "/"
    assert handler.dispatch()[:2] == (307, b"")
    assert handler.dispatch()[3] == "/pce"
    handler.path = "/pce"
    status, body, content_type, _ = handler.dispatch()
    assert status == 200 and b"/assets/app.js" in body
    assert content_type.startswith("text/html")
    handler.path = "/assets/app.js"
    assert handler.dispatch()[:2] == (200, b'document.title = "synthetic workbench";')
    handler.path = BOARD_ROSTER + "/query?category=concept"
    status, body, _, _ = handler.dispatch()
    assert status == 200 and b'"tdx:board:sh:880302"' in body
    assert calls == [{"category": "concept"}]
    handler.path = "/api/r5/tdx/etf/daily/status"
    status, body, _, _ = handler.dispatch()
    assert status == 200
    etf_status = json.loads(body)
    assert etf_status["enabled"] is True and etf_status["collect"] is False
    assert etf_status["strategy"] is None

    with TestClient(app, base_url=ORIGIN, client=PEER) as client:
        assert client.get("/api/r5/packages/macro").status_code == 200
        assert client.get("/api/r5/packages/tdx").status_code == 200
        paths = client.get("/openapi.json").json()["paths"]
        assert BOARD_ROSTER + "/query" in paths
        for suffix in (
            "etf/list/status",
            "etf/list/instruments",
            "etf/daily/status",
            "index/roster/quote",
            "index/roster/status",
            "sector/jobs",
            "sector/strategy",
        ):
            assert set(paths["/api/r5/tdx/" + suffix]) == {"get"}
        assert all(set(methods) <= {"get", "head"} for methods in paths.values())
    assert modes and set(modes) == {"rb"}


@pytest.mark.parametrize(
    "headers,peer",
    [
        ([("Host", "other.example:18768")], PEER),
        ([("Host", HOST), ("Host", HOST)], PEER),
        ([("Origin", "http://other.example:18768")], PEER),
        ([("Origin", ORIGIN), ("Origin", ORIGIN)], PEER),
        ([("Forwarded", "for=127.0.0.1")], PEER),
        ([("X-Forwarded-Port", "18768")], PEER),
        ([("X-Real-IP", "127.0.0.1")], PEER),
        ([("X-Operator-Identity", "operator")], PEER),
        ([("Authorization", "Bearer synthetic")], PEER),
        ([("Sec-Fetch-Site", "cross-site")], PEER),
        ([("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")], PEER),
        ([("Transfer-Encoding", "chunked")], PEER),
        ([("Content-Length", "1")], PEER),
        ([("Content-Length", "0"), ("Content-Length", "0")], PEER),
        ([], ("203.0.113.25", 12345)),
    ],
)
def test_read_admission_uses_real_socket_and_asgi_authority(
    app_and_handler, headers, peer
):
    app, handler, _ = app_and_handler
    handler.server = SimpleNamespace(app=app)
    if not any(name.casefold() == "host" for name, _ in headers):
        headers = [("Host", HOST), *headers]
    raw = [(name.lower().encode(), value.encode()) for name, value in headers]
    request = Request(
        dict(
            type="http",
            method="GET",
            path="/pce",
            headers=raw,
            client=peer,
            scheme="http",
        )
    )
    assert not handler.request_admitted(request)
    with TestClient(app, base_url=ORIGIN, client=peer) as client:
        assert client.get("/pce", headers=headers).status_code == 403


def test_profile_rejects_writes_even_with_exact_origin(app_and_handler):
    app, handler, _ = app_and_handler
    handler.server = SimpleNamespace(app=app)
    headers = {"Host": HOST, "Origin": ORIGIN, "Content-Type": "application/json"}
    with TestClient(app, base_url=ORIGIN, client=PEER) as client:
        for method, path in (
            ("PUT", "/api/r5/packages/macro"),
            ("POST", "/api/r5/cpi/timeseries/jobs"),
            ("POST", "/api/r5/tdx/daily/jobs"),
            ("POST", "/api/r5/tdx/live-workbench/index-list/jobs"),
            ("POST", "/api/r5/tdx/calendar/jobs"),
        ):
            request = Request(
                dict(
                    type="http",
                    method=method,
                    path=path,
                    headers=[
                        (k.lower().encode(), v.encode()) for k, v in headers.items()
                    ],
                    client=PEER,
                    scheme="http",
                )
            )
            assert not handler.request_admitted(request)
            assert (
                client.request(method, path, headers=headers, json={}).status_code
                == 405
            )

    unbound = Request(
        dict(
            type="http",
            method="GET",
            path="/pce",
            headers=[(b"host", HOST.encode())],
            client=PEER,
            scheme="http",
        )
    )
    assert not admitted(unbound, origin=ORIGIN)


@pytest.mark.parametrize(
    "unsafe_options",
    [
        {"worker_control": object()},
        {"allow_collect": True},
        {"retail_allow_source": True},
        {"financial_options": SimpleNamespace(allow_strategy=True)},
        {"claims_options": SimpleNamespace(allow_source=True)},
        {"tdx_runtime": object()},
        {"etf_weekly_readthrough": object()},
    ],
)
def test_programmatic_factory_cannot_bypass_startup_policy(
    launcher, tmp_path, monkeypatch, unsafe_options
):
    _, previous, *_ = old.setup(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="full_workbench_read_only_options"):
        launcher.create_timeseries_preview(
            previous.settings, enabled=True, dev_origin=ORIGIN, **unsafe_options
        )


def test_stock_binding_requires_readonly_launcher(launcher):
    sys.argv.remove("--full-workbench-read-only")
    sys.argv.append("--tdx-stock-local-read")
    with pytest.raises(SystemExit) as stop:
        launcher.main()
    assert stop.value.code == 2


def test_unbound_stock_reads_report_unavailable(app_and_handler):
    app, _, _ = app_and_handler
    with TestClient(app, base_url=ORIGIN, client=PEER) as client:
        for path in (
            DAILY + "/query?day=2026-11-16",
            DAILY + "/status",
            DAILY + "/summary",
            ROSTER + "/query",
            ROSTER + "/status",
        ):
            response = client.get(path)
            assert response.status_code == 503
            assert response.json()["classification"] == "tdx_stock_reader_not_assembled"


@pytest.mark.parametrize("app_and_handler", ["stock"], indirect=True)
def test_native_stock_reads_use_existing_sql_and_never_open_executor(
    app_and_handler, monkeypatch
):
    app, handler, _ = app_and_handler
    runtime = app.state.tdx_runtime
    assert isinstance(runtime, LocalDailyRuntime)
    assert isinstance(runtime.store, PgStore)
    assert runtime.jobs is runtime.strategy is None
    assert not runtime.query.allow_source and runtime.query.source_factory is None
    stock = local()
    snapshot = {
        key: value for key, value in ReadStore().snapshot.items() if key != "members"
    }
    member = dict(market=1, instrument="600519", name="示例股票", evidence={})
    connected = []
    statements = []

    class StockConnection:
        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return list(self.rows)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def cursor(self, **_):
            return self

        def transaction(self):
            return nullcontext()

        def execute(self, sql, parameters=None):
            sql = " ".join(sql.split())
            statements.append((sql, parameters))
            if sql.startswith("SET "):
                assert sql in {
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
                    "SET LOCAL statement_timeout = '30s'",
                    "SET LOCAL jit = off",
                }
                rows = []
            elif sql.startswith("SELECT * FROM mdf_tdx_daily.p0_universes"):
                rows = (
                    [dict(snapshot)]
                    if parameters[0] >= snapshot["available_at"]
                    else []
                )
            elif sql.startswith("SELECT market,instrument,name,evidence"):
                assert parameters == (snapshot["snapshot_id"],)
                rows = [dict(member)]
            elif sql.startswith("SELECT count(*),max(available_at)"):
                rows = [(1, stock["available_at"])]
            elif sql.endswith("FROM instruments GROUP BY market ORDER BY market"):
                rows = [dict(market=1, rows=1, instruments=1, first=DAY, last=DAY)]
            elif "SELECT count(*) AS total FROM versions" in sql:
                rows = [{"total": int(parameters["cutoff"] >= stock["available_at"])}]
            elif "SELECT * FROM versions ORDER BY" in sql:
                rows = (
                    [dict(stock)]
                    if parameters["cutoff"] >= stock["available_at"]
                    else []
                )
            else:
                pytest.fail(f"unexpected SQL: {sql}")
            self.rows = rows
            return self

    def connector(**kwargs):
        assert kwargs["options"] == (
            "-c statement_timeout=3000 -c default_transaction_read_only=on"
        )
        assert kwargs["autocommit"] is True
        assert kwargs["connect_timeout"] == 5
        connected.append(True)
        return StockConnection()

    monkeypatch.setattr(app.state.timeseries_runtime, "connector", connector)
    handler.server = SimpleNamespace(app=app)
    handler.client_address = PEER
    handler.headers = Message()
    handler.headers["Host"] = HOST
    handler.command = "GET"
    handler.path = DAILY + f"/query?day={DAY}&market=1&instrument=600519"
    handler.rfile = io.BytesIO()
    handler.respond = lambda *response: response
    status, raw, _, _ = handler.dispatch()
    assert status == 200
    result = json.loads(raw)
    assert result["rows"][0]["close"] == stock["close"]
    assert result["rows"][0]["batch_id"] == stock["batch_id"]
    assert result["query_mode"] == "local_first" and result["local_only"] is True
    assert result["provider_requests"] == result["upstream"]["provider_requests"] == 0

    cutoff = at("15:36").isoformat()
    with TestClient(app, base_url=ORIGIN, client=PEER) as client:
        before = client.get(
            DAILY + "/query",
            params={
                "day": DAY.isoformat(),
                "market": 1,
                "instrument": "600519",
                "as_of": cutoff,
            },
        ).json()
        assert before["rows"] == [] and before["query_mode"] == "history"
        at_publication = client.get(
            DAILY + "/query",
            params={
                "day": DAY.isoformat(),
                "market": 1,
                "instrument": "600519",
                "as_of": stock["available_at"].isoformat(),
            },
        ).json()
        assert at_publication["rows"][0]["close"] == stock["close"]
        assert at_publication["provider_requests"] == 0
        status = client.get(DAILY + "/status").json()
        assert (
            status["enabled"] and not status["collect"] and not status["source_query"]
        )
        assert client.get(DAILY + "/summary").json()["markets"][0]["rows"] == 1
        assert (
            client.get(DAILY + "/universe").json()["snapshot_id"]
            == snapshot["snapshot_id"]
        )
        roster = client.get(ROSTER + "/query", params={"day": DAY.isoformat()}).json()
        assert roster["rows"][0]["instrument"] == member["instrument"]
        assert roster["snapshot_id"] == snapshot["snapshot_id"]
        assert roster["provider_requests"] == 0
        roster_status = client.get(ROSTER + "/status").json()
        assert roster_status["collect"] is False
        assert roster_status["total"] == 1 and roster_status["latest_refresh"] is None
        for path, reason in (
            (DAILY + "/jobs", "tdx_stock_job_reader_not_assembled"),
            (ROSTER + "/jobs", "tdx_stock_job_reader_not_assembled"),
            (DAILY + "/strategy", "tdx_stock_strategy_not_assembled"),
            (
                DAILY + f"/coverage?day={DAY}&request_id=legacy-job",
                "tdx_stock_job_reader_not_assembled",
            ),
        ):
            response = client.get(path)
            assert response.status_code == 503
            assert response.json()["classification"] == reason
        assert (
            client.post(
                ROSTER + "/jobs", json={}, headers={"Origin": ORIGIN}
            ).status_code
            == 405
        )
    assert connected and any("bars_daily_current" in sql for sql, _ in statements)
