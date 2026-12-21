"""GET-only workbench registration on the host's existing admission boundary."""

from contextlib import contextmanager
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.canonical.postgres import PostgresLedger, validate_schema
from market_data_foundation.historical.ashare_calendar import published_calendar_facts
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)
from market_data_foundation.historical.tdx_execution_read import PublishedExecutions
from market_data_foundation.historical.tdx_workbench_read import (
    KINDS,
    ArchivedWorkbench,
    WorkbenchReadUnavailable,
    workbench_status,
)

PREFIX = "/api/r5/tdx/live-workbench"
HISTORY_PATHS = {
    "etf-list": "/api/r5/tdx/etf/list",
    "etf-daily": "/api/r5/tdx/etf/daily",
    "index-daily": "/api/r5/tdx/index/daily",
    "index-list": "/api/r5/tdx/index/roster",
}


def execution_read_session(schema, *, connector):
    """Lazy explicit connector; no legacy DEV connector or implicit provider."""
    validate_schema(schema)

    @contextmanager
    def read():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            ledger = PostgresLedger(connection, schema)
            yield PublishedExecutions(ledger, clock=ledger.server_now)

    return read


def workbench_read_session(schema, *, connector, bindings=None):
    validate_schema(schema)

    @contextmanager
    def read():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            yield ArchivedWorkbench(connection, schema, bindings=bindings)

    return read


def runtime_read_connector(runtime):
    """Reuse the host's credential/profile checks and read-only session default."""

    def connect():
        return runtime.connect(
            **runtime.profile.connection_kwargs(),
            autocommit=True,
            connect_timeout=5,
            options="-c statement_timeout=3000",
        )

    return connect


def _cutoff(request):
    params = request.query_params
    require(
        all(key == "as_of" and len(params.getlist(key)) == 1 for key in params),
        "tdx_execution_parameters",
    )
    if "as_of" not in params:
        return None
    cutoff = datetime.fromisoformat(params["as_of"])
    instant(cutoff)
    return cutoff


def _history_failure(error, asset):
    prefix = (
        "tdx_index_directory"
        if asset == "index-list"
        else "tdx_index"
        if asset == "index-daily"
        else "tdx_etf"
    )
    if isinstance(error, IndexRelationalUnavailable):
        classification, status = error.classification, 503
    elif isinstance(error, WorkbenchReadUnavailable):
        classification, status = error.classification, error.status
    elif isinstance(error, ContractError):
        # Never reflect arbitrary exception strings, storage errors or inputs.
        allowed = {
            "tdx_execution_asset",
            "tdx_execution_parameters",
            "tdx_etf_publication_missing",
            prefix + "_content_missing",
            "naive_time",
            "stored_content_mismatch",
        }
        classification = (
            error.args[0] if error.args[0] in allowed else prefix + "_parameters"
        )
        status = 400
    elif isinstance(error, ValueError):
        classification = (
            "tdx_index_read_unavailable"
            if asset == "index-daily"
            else prefix + "_parameters"
        )
        status = 400
    else:
        classification, status = prefix + "_read_unavailable", 503
    return JSONResponse(
        dict(classification=classification, provider_requests=0),
        status,
        headers={"Cache-Control": "no-store"},
    )


def execution_router(*, read_session=None, index_roster_read_session=None,
                     archive_index_session=None):
    router = APIRouter(tags=["tdx-historical-executions"])

    def register(asset, path):
        session = index_roster_read_session if asset == "index-list" else read_session
        if asset == "index-daily" and archive_index_session is not None:
            require(session is None, "tdx_execution_binding_conflict")
            session = archive_index_session
        missing = (
            "tdx_etf_reader_not_assembled"
            if asset.startswith("etf-")
            else "tdx_index_directory_runtime_not_assembled"
            if asset == "index-list"
            else "tdx_index_runtime_not_assembled"
        )

        def records(request):
            cutoff = _cutoff(request)
            if session is None:
                raise WorkbenchReadUnavailable(missing)
            with session() as reader:
                return (
                    reader.executions(as_of=cutoff)
                    if asset == "index-list"
                    else reader.executions(asset, as_of=cutoff)
                )

        @router.get(path + "/executions", name=asset + "-executions")
        def listing(request: Request):
            try:
                if session is None and asset.startswith("etf-"):
                    _cutoff(request)
                    return dict(
                        executions=[],
                        assembled=False,
                        status="NOT_ASSEMBLED",
                        classification=missing,
                        provider_requests=0,
                    )
                return dict(executions=records(request), provider_requests=0)
            except Exception as error:
                return _history_failure(error, asset)

        @router.get(path + "/executions/{identity}", name=asset + "-execution")
        def detail(request: Request, identity: str):
            try:
                row = next(
                    (row for row in records(request) if row["request_id"] == identity),
                    None,
                )
                if row is None:
                    classification = (
                        "tdx_etf_execution_not_found"
                        if asset.startswith("etf-")
                        else "tdx_index_directory_execution_not_found"
                        if asset == "index-list"
                        else "tdx_index_execution_not_found"
                    )
                    return JSONResponse(
                        dict(classification=classification),
                        404,
                        headers={"Cache-Control": "no-store"},
                    )
                return row
            except Exception as error:
                return _history_failure(error, asset)

    for asset, path in HISTORY_PATHS.items():
        register(asset, path)
    return router


def live_workbench_read_router(*, read_session=None, calendar_host=None, etf_list=None):
    router = APIRouter(prefix=PREFIX, tags=["tdx-live-workbench-reads"])

    def run(method, kind, *args):
        try:
            if kind not in KINDS:
                if method == "jobs":
                    return dict(jobs=[])
                if method == "read":
                    raise WorkbenchReadUnavailable("job_not_found", 404)
                if method == "status":
                    return workbench_status(kind)
            ArchivedWorkbench.validate(kind)
            if kind == "etf-list" and etf_list is not None and method != "plan":
                return getattr(etf_list, method)(kind, *args)
            if read_session is None:
                raise WorkbenchReadUnavailable("tdx_live_read_not_assembled")
            with read_session() as reader:
                return getattr(reader, method)(kind, *args)
        except WorkbenchReadUnavailable as error:
            classification, status = error.classification, error.status
        except ContractError as error:
            allowed = {
                "tdx_live_kind",
                "tdx_live_range",
                "tdx_live_binding",
                "tdx_live_archive_invalid",
                "tdx_weekly_no_natural_strategy",
            }
            classification = (
                error.args[0]
                if error.args[0] in allowed
                else "tdx_live_read_unavailable"
            )
            status = 400
        except ValueError, TypeError:
            classification, status = "tdx_invalid_parameter", 400
        except Exception:
            classification, status = "tdx_live_read_unavailable", 503
        return JSONResponse(
            dict(status="NOT_AVAILABLE", classification=classification),
            status,
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/{kind}/jobs")
    def jobs(kind: str):
        return run("jobs", kind)

    @router.get("/{kind}/jobs/{identity}")
    def read(kind: str, identity: str):
        return run("read", kind, identity)

    @router.get("/{kind}/status")
    def status(kind: str):
        result = run("status", kind)
        if (
            not isinstance(result, dict)
            or result.get("calendar") is not None
            or calendar_host is None
            or calendar_host.calendar_scope is None
        ):
            return result
        fields = (
            "year",
            "available_at",
            "source",
            "schedulable",
            "exchange_confirmed",
            "trading_days",
        )
        try:
            with calendar_host.calendar_scope() as store:
                years = published_calendar_facts(store, as_of=calendar_host.clock())
        except Exception:
            # The calendar is an independent fact; a failed read leaves it unknown.
            return result
        return dict(
            result, calendar=[{key: year[key] for key in fields} for year in years]
        )

    @router.get("/{kind}/plan")
    def plan(kind: str, start: str, end: str):
        return run("plan", kind, start, end)

    @router.get("/{kind}/strategy")
    def strategy(kind: str):
        return run("strategy", kind)

    return router


def register_workbench_reads(
    app,
    *,
    runtime=None,
    execution_schema=None,
    workbench_schema=None,
    execution_session=None,
    archive_index_session=None,
    index_roster_read_session=None,
    workbench_session=None,
    calendar_host=None,
    etf_list=None,
):
    """The enclosing FastAPI host keeps its real read and mutation admission."""
    if execution_schema is not None or workbench_schema is not None:
        require(runtime is not None, "tdx_read_runtime_required")
        connector = runtime_read_connector(runtime)
        if execution_schema is not None:
            require(execution_session is None, "tdx_execution_binding_conflict")
            execution_session = execution_read_session(
                execution_schema, connector=connector
            )
        if workbench_schema is not None:
            require(workbench_session is None, "tdx_workbench_binding_conflict")
            workbench_session = workbench_read_session(
                workbench_schema, connector=connector
            )
    app.include_router(
        execution_router(
            read_session=execution_session,
            archive_index_session=archive_index_session,
            index_roster_read_session=index_roster_read_session,
        )
    )
    app.include_router(
        live_workbench_read_router(
            read_session=workbench_session,
            calendar_host=calendar_host,
            etf_list=etf_list,
        )
    )
    app.openapi_schema = None

    def strategy_path(kind):
        if kind == "etf-list" and etf_list is not None:
            return f"{PREFIX}/{kind}/strategy"
        # Only advertise a readable record.
        if workbench_session is None:
            return None
        try:
            with workbench_session() as reader:
                strategy = reader.strategy(kind)
            if (
                strategy.get("exists") is True
                and strategy.get("id") == "tdx-live-" + kind
            ):
                return f"{PREFIX}/{kind}/strategy"
        except Exception:
            return None
        return None

    return strategy_path
