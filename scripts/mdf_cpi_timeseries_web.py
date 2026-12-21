"""Explicit DEV Web preview; CPI time-series reads and persistent job interface."""

import argparse
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mdf_b3_pce_dev import PreviewHandler
from mdf_b3_pce_r5_preview import CandidateHandler
from starlette.requests import Request

from market_data_foundation.canonical.model import require
from market_data_foundation.web.claims_runtime import ClaimsOptions
from market_data_foundation.web.cpi_pg_readonly_scope import DevReadIdentity
from market_data_foundation.web.cpi_query import CpiQueryAccess
from market_data_foundation.web.cpi_timeseries_api import (
    admitted_job,
    admitted_strategy,
)
from market_data_foundation.web.cpi_timeseries_host import create_timeseries_preview
from market_data_foundation.web.financial_daily_api import (
    FinancialOptions,
    admitted_financial_job,
)
from market_data_foundation.web.gdp_runtime import GdpOptions
from market_data_foundation.web.jolts_runtime import JoltsOptions
from market_data_foundation.web.m3_runtime import M3Options
from market_data_foundation.web.pce_dev_host import (
    CANDIDATE_LISTENER,
    CANDIDATE_ORIGIN,
    FULL_WORKBENCH_READ_LISTENER,
    FULL_WORKBENCH_READ_ORIGIN,
    isolated_etf_list_origin,
)
from market_data_foundation.web.readonly_host import (
    ReadonlySettings,
    admitted_package_save,
    admitted_package_verify,
)
from market_data_foundation.web.release_profile import ReleaseReadProfile

ROOT = Path(__file__).resolve().parents[1]


def admitted_job_resume(request):
    from market_data_foundation.web.retail_timeseries import admitted_retail_job

    return admitted_retail_job(request)


class TimeSeriesHandler(CandidateHandler):
    body_methods = {"POST", "PUT"}
    body_limit = 16384
    # Full four-series history includes provenance and derived fields.
    response_limit = 32 * 1024 * 1024
    request_deadline_seconds = 180

    def handle(self):
        def expire():
            try:
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(self.request_deadline_seconds, expire)
        timer.daemon = True
        timer.start()
        try:
            BaseHTTPRequestHandler.handle(self)
        except OSError, TimeoutError:
            pass
        finally:
            timer.cancel()

    def request_admitted(self, request):
        from market_data_foundation.historical.tdx_p0_contract import (
            ORIGIN as TDX_ORIGIN,
        )
        from market_data_foundation.web.pce_dev_host import admitted, macro_write_origin
        from market_data_foundation.web.tdx_daily_api import admitted_tdx_write

        # The socket gate sees the same server-owned policy as the ASGI routes.
        # Retain the actual Host, Origin, peer and request framing unchanged.
        app = getattr(getattr(self, "server", None), "app", None)
        if app is not None:
            request = Request(dict(request.scope, app=app))
            app_state = getattr(app, "state", None)
            if getattr(app_state, "mdf_release_read_profile", None) is not None:
                return admitted(request, origin=self.origin)
            if getattr(app_state, "mdf_etf_list_isolated", False):
                if request.method in {"GET", "HEAD"}:
                    return admitted(request, origin=self.origin)
                if getattr(app_state, "tdx_etf_list_writer", None) is None:
                    return False
                from market_data_foundation.web.tdx_etf_list_api import (
                    admitted_etf_list_write,
                )

                return admitted_etf_list_write(request, origin=self.origin)
        if self.origin == FULL_WORKBENCH_READ_ORIGIN:
            return admitted(request, origin=self.origin)
        if app is not None and request.method == "POST":
            from market_data_foundation.historical.ashare_calendar import (
                PREFIX as CALENDAR_PREFIX,
            )
            from market_data_foundation.web.ashare_calendar_api import (
                admitted_calendar,
            )

            if request.scope["path"].startswith(CALENDAR_PREFIX + "/"):
                binding = app.state.calendar_write_binding
                return (
                    binding is not None
                    and binding.origin == self.origin
                    and admitted_calendar(request, origin=binding.origin)
                )
        if self.origin in {TDX_ORIGIN, "http://192.168.10.20:18767"}:
            if admitted_tdx_write(request, origin=self.origin) or (
                request.method in {"GET", "HEAD"}
                and admitted(request, origin=self.origin)
            ):
                return True
            if self.origin != TDX_ORIGIN or macro_write_origin(request) != TDX_ORIGIN:
                return False
        if request.method == "POST":
            from market_data_foundation.web.worker_control import admitted_worker

            return (
                admitted_worker(request)
                or admitted_financial_job(request)
                or admitted_package_verify(request)
                or admitted_job(request, prefix="/api/r5/cpi/timeseries")
                or admitted_job(request, prefix="/api/r5/ppi/timeseries")
                or admitted_job(request, prefix="/api/r5/pce/timeseries")
                or admitted_job(request, prefix="/api/r5/consumption/timeseries")
                or admitted_job(request, prefix="/api/r5/employment/timeseries")
                or admitted_job(request, prefix="/api/r5/retail/timeseries")
                or admitted_job(request, prefix="/api/r5/gdp/timeseries")
                or admitted_job(request, prefix="/api/r5/claims/timeseries")
                or admitted_job(request, prefix="/api/r5/jolts/timeseries")
                or admitted_job(request, prefix="/api/r5/m3/timeseries")
                or (
                    request.url.path == "/api/r5/m3/timeseries/jobs/resume"
                    and admitted_job(
                        Request(dict(request.scope, path="/api/r5/m3/timeseries/jobs")),
                        prefix="/api/r5/m3/timeseries",
                    )
                )
                or (
                    request.url.path == "/api/r5/retail/timeseries/strategy"
                    and admitted_strategy(
                        Request(dict(request.scope, method="PUT")),
                        prefix="/api/r5/retail/timeseries",
                    )
                )
                or (
                    request.url.path == "/api/r5/retail/timeseries/jobs/resume"
                    and admitted_job_resume(request)
                )
            )
        if request.method == "PUT":
            return (
                admitted_package_save(request)
                or admitted_strategy(request, prefix="/api/r5/cpi/timeseries")
                or admitted_strategy(request, prefix="/api/r5/ppi/timeseries")
                or admitted_strategy(request, prefix="/api/r5/pce/timeseries")
                or admitted_strategy(request, prefix="/api/r5/consumption/timeseries")
                or admitted_strategy(request, prefix="/api/r5/employment/timeseries")
                or admitted_strategy(request, prefix="/api/r5/retail/timeseries")
                or admitted_strategy(request, prefix="/api/r5/gdp/timeseries")
                or admitted_strategy(request, prefix="/api/r5/claims/timeseries")
                or admitted_strategy(request, prefix="/api/r5/jolts/timeseries")
                or admitted_strategy(request, prefix="/api/r5/m3/timeseries")
            )
        return super().request_admitted(request)

    do_POST = PreviewHandler.dispatch
    do_PUT = PreviewHandler.dispatch


class FullWorkbenchReadHandler(TimeSeriesHandler):
    origin = FULL_WORKBENCH_READ_ORIGIN
    listener = FULL_WORKBENCH_READ_LISTENER


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opt-in-timeseries-web", action="store_true", required=True)
    parser.add_argument("--tdx-state-directory", type=Path)
    parser.add_argument(
        "--calendar-read-factory",
        help="Trusted module:factory returning independent CalendarReadHost bindings",
    )
    parser.add_argument(
        "--tdx-stock-local-read",
        action="store_true",
        help="Read local stock daily bars and roster on read-only 18768",
    )
    parser.add_argument(
        "--tdx-execution-schema",
        help="Existing canonical ETF/index replay publications; GET only",
    )
    parser.add_argument(
        "--tdx-workbench-schema",
        help="Existing live_jobs/live_strategies archive; GET only, no executor",
    )
    parser.add_argument(
        "--tdx-fund-public-schema",
        help="Existing fund public read schema; installs nothing and starts no worker",
    )
    parser.add_argument(
        "--tdx-index-roster-schema",
        help="Existing canonical PostgreSQL schema with retained official index data",
    )
    parser.add_argument(
        "--tdx-etf-kline-public-schema",
        help="Existing ETF public SQL reader schema; local reads only",
    )
    parser.add_argument(
        "--tdx-board-roster-schema",
        help="Admitted retained board catalog schema, read only",
    )
    parser.add_argument(
        "--tdx-board-identity-directory",
        type=Path,
        help="Trusted retained sector-list job root, local identity GET only",
    )
    parser.add_argument(
        "--tdx-board-kline-public-schema",
        help="Existing SQL reader for retained native ordinary board bars",
    )
    parser.add_argument(
        "--tdx-board-statistics-public-schema",
        help="Existing SQL reader for retained native TDX statistics",
    )
    parser.add_argument(
        "--tdx-stock-weekly-public-schema",
        help="Existing SQL reader for retained native stock weekly bars",
    )
    parser.add_argument("--tdx-driver", type=Path)
    parser.add_argument(
        "--tdx-etf-weekly-driver",
        type=Path,
        help="Explicitly assemble the separate read-only, pinned ETF weekly driver",
    )
    parser.add_argument(
        "--tdx-etf-weekly-driver-sha256",
        help="Qualified digest for the separate ETF weekly driver",
    )
    parser.add_argument("--tdx-endpoint")
    parser.add_argument("--allow-tdx-collect", action="store_true")
    parser.add_argument(
        "--allow-tdx-source-query",
        action="store_true",
        help=(
            "Opt in to ephemeral reads from the bound TDX source on DEV 18766; "
            "never ingest"
        ),
    )
    parser.add_argument(
        "--allow-unified-dev-macro-operations",
        action="store_true",
        help="Opt in to existing capability-gated Macro operations on TDX DEV 18766",
    )
    listener_mode = parser.add_mutually_exclusive_group()
    listener_mode.add_argument(
        "--tdx-dev-port", type=int, choices=(18766, 18767), default=18766
    )
    listener_mode.add_argument(
        "--full-workbench-read-only",
        action="store_true",
        help="Use the fixed LAN 18768 listener with retained reads only",
    )
    listener_mode.add_argument(
        "--tdx-etf-list-port", type=int, help="Isolated loopback workbench"
    )
    listener_mode.add_argument(
        "--release-read-profile",
        type=Path,
        help="Installed read-only listener, public origin and allowed peer networks",
    )
    parser.add_argument("--allow-tdx-etf-list-write", action="store_true")
    parser.add_argument(
        "--tdx-etf-list-write-factory",
        help="Trusted module:factory returning an isolated ETF list writer",
    )
    parser.add_argument("--tdx-workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--worker-window-state", type=Path)
    parser.add_argument("--config-directory", type=Path, required=True)
    parser.add_argument("--package-store-directory", type=Path, required=True)
    parser.add_argument("--environment-id", required=True)
    parser.add_argument("--pg-role")
    parser.add_argument("--pce-schema-owner")
    parser.add_argument("--pce-schema-oid", type=int)
    parser.add_argument("--schedule-path", type=Path, required=True)
    parser.add_argument("--history-start", default="1999-01")
    parser.add_argument("--job-directory", type=Path, required=True)
    parser.add_argument("--allow-cpi-local-read", action="store_true")
    parser.add_argument("--allow-pce-local-read", action="store_true")
    parser.add_argument("--allow-package-config-save", action="store_true")
    parser.add_argument(
        "--allow-collect",
        action="store_true",
        help="Enable collection when the stored CPI capability and BLS key qualify",
    )
    parser.add_argument(
        "--max-collect-months",
        type=int,
        default=None,
        help=(
            "Optional operational limit on collection months (1..2400); "
            "by default the backend batches the full requested range within "
            "core range and request budgets, without manual splitting"
        ),
    )
    parser.add_argument("--enable-ppi-timeseries", action="store_true")
    parser.add_argument("--ppi-schedule-path", type=Path)
    parser.add_argument("--ppi-job-directory", type=Path)
    parser.add_argument("--ppi-history-start")
    parser.add_argument("--allow-ppi-local-read", action="store_true")
    parser.add_argument("--allow-ppi-collect", action="store_true")
    parser.add_argument("--enable-consumption-timeseries", action="store_true")
    parser.add_argument("--allow-consumption-local-read", action="store_true")
    parser.add_argument("--allow-consumption-collect", action="store_true")
    parser.add_argument("--consumption-schedule-path", type=Path)
    parser.add_argument("--consumption-job-directory", type=Path)
    parser.add_argument("--consumption-history-start")
    parser.add_argument("--enable-pce-timeseries", action="store_true")
    parser.add_argument("--pce-schedule-path", type=Path)
    parser.add_argument("--pce-job-directory", type=Path)
    parser.add_argument("--pce-history-start")
    parser.add_argument("--bea-request-control-path", type=Path)
    parser.add_argument("--allow-pce-collect", action="store_true")
    parser.add_argument("--enable-employment-timeseries", action="store_true")
    parser.add_argument("--employment-schedule-path", type=Path)
    parser.add_argument("--employment-job-directory", type=Path)
    parser.add_argument("--employment-history-start")
    parser.add_argument("--allow-employment-local-read", action="store_true")
    parser.add_argument("--allow-employment-collect", action="store_true")
    parser.add_argument("--enable-retail-timeseries", action="store_true")
    parser.add_argument("--allow-retail-local-read", action="store_true")
    parser.add_argument("--allow-retail-collect", action="store_true")
    parser.add_argument("--allow-retail-source-query", action="store_true")
    parser.add_argument("--retail-job-directory", type=Path)
    parser.add_argument("--retail-artifacts-path", type=Path)
    parser.add_argument("--retail-schedule-path", type=Path)
    parser.add_argument("--retail-request-control-path", type=Path)
    parser.add_argument("--enable-claims-timeseries", action="store_true")
    parser.add_argument("--allow-claims-local-read", action="store_true")
    parser.add_argument("--allow-claims-collect", action="store_true")
    parser.add_argument("--allow-claims-source-query", action="store_true")
    parser.add_argument("--claims-schedule-path", type=Path)
    parser.add_argument("--claims-job-directory", type=Path)
    parser.add_argument("--claims-history-start")
    parser.add_argument("--claims-artifacts-path", type=Path)
    parser.add_argument("--claims-request-control-path", type=Path)
    parser.add_argument("--enable-gdp-timeseries", action="store_true")
    parser.add_argument("--allow-gdp-local-read", action="store_true")
    parser.add_argument("--allow-gdp-collect", action="store_true")
    parser.add_argument("--allow-gdp-source-query", action="store_true")
    parser.add_argument("--gdp-schedule-path", type=Path)
    parser.add_argument("--gdp-job-directory", type=Path)
    parser.add_argument("--gdp-history-start")
    parser.add_argument("--allow-jolts-local-read", action="store_true")
    parser.add_argument("--allow-jolts-collect", action="store_true")
    parser.add_argument("--allow-jolts-source", action="store_true")
    parser.add_argument("--jolts-state-directory", type=Path)
    parser.add_argument("--allow-m3-local-read", action="store_true")
    parser.add_argument("--allow-m3-collect", action="store_true")
    parser.add_argument("--allow-m3-source-query", action="store_true")
    parser.add_argument("--m3-job-directory", type=Path)
    parser.add_argument("--m3-request-control-path", type=Path)
    parser.add_argument("--financial-job-directory", type=Path)
    parser.add_argument("--allow-financial-read", action="store_true")
    parser.add_argument("--allow-financial-collect", action="store_true")
    parser.add_argument("--financial-state-directory", type=Path)
    parser.add_argument("--allow-financial-strategy", action="store_true")
    args = parser.parse_args()
    release_profile = (
        ReleaseReadProfile.load(args.release_read_profile)
        if args.release_read_profile
        else None
    )
    pins = (args.pg_role, args.pce_schema_owner, args.pce_schema_oid)
    if all(value is not None for value in pins):
        identity = DevReadIdentity(*pins)
    elif release_profile is None or any(value is not None for value in pins):
        parser.error("all PostgreSQL identity pins are required for a bound host")
    else:
        # A network-only installation has no capability arguments. Reject
        # mixed configurations rather than silently enabling or ignoring them.
        network_only = {
            "opt_in_timeseries_web",
            "release_read_profile",
            "config_directory",
            "package_store_directory",
            "environment_id",
            "schedule_path",
            "job_directory",
        }
        if any(
            name not in network_only and value != parser.get_default(name)
            for name, value in vars(args).items()
        ):
            parser.error("additional capabilities require an explicit binding")
        identity = None
    if release_profile is not None:
        args.full_workbench_read_only = True
    etf_origin = None
    if args.tdx_etf_list_port is not None:
        etf_origin = f"http://127.0.0.1:{args.tdx_etf_list_port}"
        if not isolated_etf_list_origin(etf_origin):
            parser.error("ETF list requires a separate loopback port")
    if args.allow_tdx_etf_list_write != bool(args.tdx_etf_list_write_factory) or (
        args.allow_tdx_etf_list_write
        and (etf_origin is None or args.tdx_fund_public_schema)
    ):
        parser.error(
            "ETF list write requires the isolated port, opt-in and write factory"
        )
    if args.tdx_stock_local_read and not args.full_workbench_read_only:
        parser.error("--tdx-stock-local-read requires --full-workbench-read-only")
    if (args.full_workbench_read_only or etf_origin) and (
        any(
            value
            and name.startswith("allow_")
            and not (
                name.endswith("_local_read")
                or name == "allow_financial_read"
                or (etf_origin and name == "allow_tdx_etf_list_write")
            )
            for name, value in vars(args).items()
        )
        or any(
            (
                args.worker_window_state,
                args.tdx_state_directory,
                args.tdx_driver,
                args.tdx_endpoint,
                args.tdx_etf_weekly_driver,
                args.tdx_etf_weekly_driver_sha256,
            )
        )
    ):
        parser.error(
            "18768 read-only profile prohibits collection, source and worker bindings"
            if args.full_workbench_read_only
            else "ETF list profile prohibits other collectors, sources and workers"
        )
    if args.allow_unified_dev_macro_operations and (
        args.tdx_state_directory is None or args.tdx_dev_port != 18766
    ):
        raise ValueError("unified_dev_macro_operations_require_18766")
    if args.enable_claims_timeseries and (
        args.claims_schedule_path is None or args.claims_job_directory is None
    ):
        parser.error("Claims requires independent schedule/job paths")
    if args.enable_gdp_timeseries and (
        args.gdp_schedule_path is None or args.gdp_job_directory is None
    ):
        parser.error("GDP requires independent schedule/job paths")
    if args.enable_ppi_timeseries:
        if not args.ppi_history_start:
            parser.error("--enable-ppi-timeseries requires --ppi-history-start")
        if not all(
            p is not None and p.is_absolute() and ".." not in p.parts
            for p in (args.ppi_schedule_path, args.ppi_job_directory)
        ):
            parser.error("PPI requires independent absolute schedule and job paths")
        if (
            args.ppi_schedule_path.resolve() == args.schedule_path.resolve()
            or args.ppi_job_directory.resolve() == args.job_directory.resolve()
        ):
            parser.error("PPI requires independent schedule and job paths")
    require(sys.version_info[:3] == (3, 14, 8), "python_baseline_mismatch")
    if release_profile is None:
        require(Path.cwd().resolve() == ROOT, "timeseries_worktree_cwd_required")
    ui = ROOT / "web/dist"
    require((ui / "index.html").is_file(), "preview_ui_build_required")
    require(args.schedule_path.is_absolute(), "absolute_schedule_path_required")
    os.umask(0o077)
    # The inherited settings field for old CPI identity is unused by this app.
    settings = ReadonlySettings(
        args.config_directory,
        args.package_store_directory,
        args.environment_id,
        identity,
        identity,
        package_config_save=args.allow_package_config_save,
    )

    def access(allowed):
        return CpiQueryAccess(
            metadata_permission="allowed" if allowed else "unknown",
            read_permission="allowed" if allowed else "unknown",
        )

    jolts_options = None
    if (
        args.allow_jolts_local_read
        or args.allow_jolts_collect
        or args.allow_jolts_source
    ):
        require(
            args.jolts_state_directory is not None, "jolts_independent_state_required"
        )
        jolts_options = JoltsOptions(
            state_directory=args.jolts_state_directory,
            allow_read=args.allow_jolts_local_read,
            allow_collect=args.allow_jolts_collect,
            allow_source=args.allow_jolts_source,
        )
    m3_options = None
    if args.allow_m3_local_read or args.allow_m3_collect or args.allow_m3_source_query:
        require(
            args.m3_job_directory is not None
            and args.m3_request_control_path is not None,
            "m3_independent_paths_required",
        )
        m3_options = M3Options(
            job_directory=args.m3_job_directory,
            request_control_path=args.m3_request_control_path,
            allow_read=args.allow_m3_local_read,
            allow_collect=args.allow_m3_collect,
            allow_source=args.allow_m3_source_query,
        )
    from market_data_foundation.web.worker_control import DevWorkerControl

    require(
        not args.allow_tdx_source_query
        or args.tdx_state_directory is not None
        and args.tdx_dev_port == 18766,
        "tdx_source_query_dev_opt_in",
    )
    tdx_runtime = None
    if args.tdx_state_directory:
        from market_data_foundation.web.tdx_daily_api import DailyRuntime, TdxOptions

        require(
            args.tdx_driver is not None and args.tdx_endpoint is not None,
            "tdx_binding_required",
        )
        tdx_runtime = DailyRuntime(
            TdxOptions(
                args.tdx_state_directory,
                args.tdx_driver,
                args.tdx_endpoint,
                args.allow_tdx_collect,
                origin=f"http://192.168.10.20:{args.tdx_dev_port}",
                workers=args.tdx_workers,
                allow_source_query=args.allow_tdx_source_query,
            )
        )
    index_roster_read_session = index_kline_read_session = None
    if args.tdx_index_roster_schema:
        from market_data_foundation.historical.index_kline import index_kline_session
        from market_data_foundation.historical.index_relational_reader import (
            index_catalog_session,
        )

        index_roster_read_session = index_catalog_session(args.tdx_index_roster_schema)
        index_kline_read_session = index_kline_session(args.tdx_index_roster_schema)
    etf_kline_read_session = None
    if args.tdx_etf_kline_public_schema:
        from market_data_foundation.historical.etf_kline_postgres import (
            etf_kline_session,
        )

        etf_kline_read_session = etf_kline_session(args.tdx_etf_kline_public_schema)
    etf_weekly_readthrough = None
    if args.tdx_etf_weekly_driver or args.tdx_etf_weekly_driver_sha256:
        require(
            etf_kline_read_session is not None
            and args.tdx_etf_weekly_driver
            and args.tdx_etf_weekly_driver_sha256
            and args.tdx_endpoint,
            "tdx_etf_weekly_binding_required",
        )
        from market_data_foundation.historical.etf_weekly_readthrough import (
            EtfWeeklyReadthrough,
        )
        from market_data_foundation.historical.tdx_etf_weekly_source import (
            GoEtfWeeklySource,
        )

        etf_weekly_readthrough = EtfWeeklyReadthrough(
            GoEtfWeeklySource(
                args.tdx_etf_weekly_driver,
                args.tdx_endpoint,
                sha256=args.tdx_etf_weekly_driver_sha256,
            )
        )
    board_roster_read_session = None
    if args.tdx_board_roster_schema:
        from market_data_foundation.historical.tdx_board_roster_postgres import (
            board_roster_session,
        )

        board_roster_read_session = board_roster_session(args.tdx_board_roster_schema)
    board_kline_read_session = None
    if args.tdx_board_kline_public_schema:
        from market_data_foundation.historical.tdx_board_kline_postgres import (
            board_kline_session,
        )

        board_kline_read_session = board_kline_session(
            args.tdx_board_kline_public_schema,
            canonical_schema=args.tdx_board_roster_schema,
        )
    board_statistics_read_session = None
    if args.tdx_board_statistics_public_schema:
        from market_data_foundation.historical.tdx_board_statistics_postgres import (
            board_statistics_session,
        )

        board_statistics_read_session = board_statistics_session(
            args.tdx_board_statistics_public_schema
        )
    stock_weekly_read_session = None
    if args.tdx_stock_weekly_public_schema:
        from market_data_foundation.historical.tdx_stock_weekly_postgres import (
            stock_weekly_session,
        )

        stock_weekly_read_session = stock_weekly_session(
            args.tdx_stock_weekly_public_schema
        )
    fund_roster_read_session = None
    if args.tdx_fund_public_schema:
        from market_data_foundation.historical.fund_roster_postgres import (
            fund_roster_session,
        )

        fund_roster_read_session = fund_roster_session(
            args.tdx_fund_public_schema, index_schema=args.tdx_index_roster_schema
        )
    calendar_read_host = None
    if args.calendar_read_factory:
        from market_data_foundation.web.ashare_calendar_read import (
            load_calendar_read_host,
        )

        calendar_read_host = load_calendar_read_host(args.calendar_read_factory)
    etf_writer = None
    if args.allow_tdx_etf_list_write:
        from importlib import import_module

        module, separator, factory = args.tdx_etf_list_write_factory.partition(":")
        require(
            separator and factory.isidentifier(), "tdx_etf_list_write_factory_invalid"
        )
        etf_writer = getattr(import_module(module), factory)()
    archive = None
    if release_profile is not None:
        profile_path = args.release_read_profile.parent / "archive-read.json"
        if profile_path.exists() or profile_path.is_symlink():
            if identity is not None:
                parser.error("release archive conflicts with another database identity")
            from market_data_foundation.release.archive_bindings import ArchiveBindings

            try:
                archive = ArchiveBindings(
                    profile_path, args.package_store_directory.parent
                )
            except Exception:
                parser.exit(2, "release archive binding refused\n")
    app = create_timeseries_preview(
        settings,
        calendar_read_host=calendar_read_host,
        tdx_runtime=tdx_runtime,
        tdx_stock_local_read=args.tdx_stock_local_read,
        tdx_execution_schema=args.tdx_execution_schema,
        tdx_workbench_schema=args.tdx_workbench_schema,
        archive_index_session=archive.execution if archive else None,
        archive_stock_jobs=archive.jobs if archive else None,
        tdx_workbench_read_session=archive.workbench if archive else None,
        tdx_etf_list_isolated=etf_origin is not None,
        tdx_etf_list_writer=etf_writer,
        index_roster_read_session=index_roster_read_session,
        index_kline_read_session=index_kline_read_session,
        fund_roster_read_session=fund_roster_read_session,
        etf_kline_read_session=etf_kline_read_session,
        etf_weekly_readthrough=etf_weekly_readthrough,
        board_roster_read_session=board_roster_read_session,
        board_identity_directory=args.tdx_board_identity_directory,
        board_kline_read_session=board_kline_read_session,
        board_statistics_read_session=board_statistics_read_session,
        stock_weekly_read_session=stock_weekly_read_session,
        allow_unified_dev_macro_operations=args.allow_unified_dev_macro_operations,
        release_read_profile=release_profile,
        dev_origin=(
            (release_profile.origin if release_profile is not None else None)
            or etf_origin
            or (
                FULL_WORKBENCH_READ_ORIGIN
                if args.full_workbench_read_only
                else tdx_runtime.options.origin
                if tdx_runtime
                else CANDIDATE_ORIGIN
            )
        ),
        worker_control=DevWorkerControl(args.worker_window_state)
        if args.worker_window_state
        else None,
        m3_options=m3_options,
        jolts_options=jolts_options,
        enabled=True,
        claims_options=ClaimsOptions(
            args.claims_schedule_path,
            args.claims_job_directory,
            allow_read=args.allow_claims_local_read,
            allow_collect=args.allow_claims_collect,
            allow_source=args.allow_claims_source_query,
            history_start=args.claims_history_start,
            artifacts_path=args.claims_artifacts_path,
            request_control_path=args.claims_request_control_path,
        )
        if args.enable_claims_timeseries
        else None,
        gdp_options=GdpOptions(
            args.gdp_schedule_path,
            args.gdp_job_directory,
            allow_read=args.allow_gdp_local_read,
            allow_collect=args.allow_gdp_collect,
            allow_source=args.allow_gdp_source_query,
            history_start=args.gdp_history_start,
        )
        if args.enable_gdp_timeseries
        else None,
        ui_directory=ui,
        financial_options=FinancialOptions(
            args.financial_job_directory,
            args.allow_financial_read,
            args.allow_financial_collect,
            state_directory=args.financial_state_directory,
            window_path=args.worker_window_state,
            allow_strategy=args.allow_financial_strategy,
        )
        if args.financial_job_directory
        else None,
        schedule_path=args.schedule_path,
        history_start=args.history_start,
        job_directory=args.job_directory,
        cpi_access=access(args.allow_cpi_local_read),
        pce_access=access(args.allow_pce_local_read),
        allow_collect=args.allow_collect,
        max_collect_months=args.max_collect_months,
        employment_enabled=args.enable_employment_timeseries,
        employment_schedule_path=args.employment_schedule_path,
        employment_job_directory=args.employment_job_directory,
        employment_history_start=args.employment_history_start,
        employment_access=access(args.allow_employment_local_read),
        employment_allow_collect=args.allow_employment_collect,
        ppi_enabled=args.enable_ppi_timeseries,
        ppi_schedule_path=args.ppi_schedule_path,
        ppi_job_directory=args.ppi_job_directory,
        ppi_history_start=args.ppi_history_start,
        ppi_access=access(args.allow_ppi_local_read),
        ppi_allow_collect=args.allow_ppi_collect,
        consumption_enabled=args.enable_consumption_timeseries,
        consumption_access=access(args.allow_consumption_local_read),
        consumption_allow_collect=args.allow_consumption_collect,
        consumption_schedule_path=args.consumption_schedule_path,
        consumption_job_directory=args.consumption_job_directory,
        consumption_history_start=args.consumption_history_start,
        pce_enabled=args.enable_pce_timeseries,
        pce_schedule_path=args.pce_schedule_path,
        pce_job_directory=args.pce_job_directory,
        pce_history_start=args.pce_history_start,
        pce_request_control_path=args.bea_request_control_path,
        pce_allow_collect=args.allow_pce_collect,
        retail_enabled=args.enable_retail_timeseries,
        retail_access=access(args.allow_retail_local_read),
        retail_allow_collect=args.allow_retail_collect,
        retail_allow_source=args.allow_retail_source_query,
        retail_job_directory=args.retail_job_directory,
        retail_artifacts_path=args.retail_artifacts_path,
        retail_schedule_path=args.retail_schedule_path,
        retail_request_control_path=args.retail_request_control_path,
    )
    # Jobs own independent services and a nonblocking execution lock. Readers
    # can inspect the durable running record while one POST waits on a provider.
    listener = CANDIDATE_LISTENER
    handler = TimeSeriesHandler
    if release_profile is not None:

        class InstalledReadHandler(TimeSeriesHandler):
            origin = release_profile.origin
            listener = release_profile.listener

            def refuse_request(self, request):
                code = release_profile.rejection_class(request)
                return self.respond(403, json.dumps({"classification": code}).encode())

        listener, handler = release_profile.listener, InstalledReadHandler
    elif args.full_workbench_read_only:
        listener, handler = FULL_WORKBENCH_READ_LISTENER, FullWorkbenchReadHandler
    elif etf_origin:

        class EtfListHandler(TimeSeriesHandler):
            origin = etf_origin
            listener = ("127.0.0.1", args.tdx_etf_list_port)

        listener, handler = EtfListHandler.listener, EtfListHandler
    elif tdx_runtime:

        class TdxHandler(TimeSeriesHandler):
            body_limit = 160000
            origin = tdx_runtime.options.origin
            listener = ("192.168.10.20", args.tdx_dev_port)

        listener, handler = TdxHandler.listener, TdxHandler
        if args.allow_tdx_collect:
            tdx_runtime.strategy.start()
    with ThreadingHTTPServer(listener, handler) as server:
        server.app = app
        if etf_writer is not None:
            etf_writer.start()
        try:
            server.serve_forever()
        finally:
            if etf_writer is not None:
                etf_writer.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as error:
        print(
            json.dumps({"status": "UNKNOWN", "exception_class": type(error).__name__})
        )
        raise SystemExit(1) from None
