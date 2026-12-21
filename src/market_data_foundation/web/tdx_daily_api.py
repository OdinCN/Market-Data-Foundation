"""Normal R5 daily query, collection, execution, strategy and API help routes."""

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_p0_contract import HELP, ORIGIN, PREFIX
from market_data_foundation.historical.tdx_p0_jobs import (
    DailyJobs,
    coverage,
    latest_day,
    strategy_slot_id,
)
from market_data_foundation.historical.tdx_p0_source import GoDailySource, TdxError
from market_data_foundation.historical.tdx_p0_strategy import DailyStrategy
from market_data_foundation.historical.tdx_roster import PREFIX as ROSTER_PREFIX
from market_data_foundation.historical.tdx_roster import published
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.web.gdp_api import body
from market_data_foundation.web.pce_dev_host import FULL_WORKBENCH_READ_ORIGIN, admitted
from market_data_foundation.web.tdx_daily_query import DailyQuery


@dataclass(frozen=True)
class TdxOptions:
    directory: Path
    binary: Path
    endpoint: str
    allow_collect: bool = False
    allow_read: bool = True
    origin: str = ORIGIN
    workers: int = 4
    allow_source_query: bool = False


def admitted_tdx_write(request, *, origin=ORIGIN):
    return (
        request.method == "POST"
        and request.url.path
        in {
            PREFIX + "/jobs",
            PREFIX + "/jobs/resume",
            PREFIX + "/strategy",
            ROSTER_PREFIX + "/jobs",
            ROSTER_PREFIX + "/jobs/resume",
        }
        and not request.url.query
        and request.headers.getlist("origin") == [origin]
        and request.headers.getlist("content-type") == ["application/json"]
        and "transfer-encoding" not in request.headers
        and admitted(Request(dict(request.scope, method="GET")), origin=origin)
    )


class DailyRuntime:
    def __init__(
        self,
        options,
        store=None,
        source_factory=None,
        *,
        query_source_factory=None,
        query_clock=None,
    ):
        self.options = options
        self.store = store or PgStore()
        self.jobs = DailyJobs(
            options.directory / "jobs",
            self.store,
            source_factory
            or (
                lambda identity: GoDailySource(
                    options.binary,
                    options.endpoint,
                    options.directory / "raw" / identity,
                    live_opt_in=options.allow_collect,
                )
            ),
            workers=options.workers,
        )
        self.query = DailyQuery(
            self.store,
            query_source_factory
            or (
                lambda: GoDailySource(
                    options.binary,
                    options.endpoint,
                    None,
                    live_opt_in=options.allow_source_query,
                    retain_raw=False,
                    timeout=5,
                )
            ),
            allow_source=options.allow_source_query,
            **({"clock": query_clock} if query_clock else {}),
        )
        self.strategy = DailyStrategy(
            self.jobs,
            directory=options.directory
            / "strategies"
            / options.origin.rsplit(":", 1)[-1],
        )


@dataclass(frozen=True)
class TdxLocalReadOptions:
    allow_read: bool = True
    allow_collect: bool = False
    allow_source_query: bool = False
    origin: str = FULL_WORKBENCH_READ_ORIGIN


class LocalDailyRuntime:
    """Read retained stock publications without a source or executor."""

    options = TdxLocalReadOptions()
    jobs = None
    strategy = None

    def __init__(self, store):
        self.store = store
        self.query = DailyQuery(store, None)


def tdx_job_reader(runtime):
    if runtime.jobs is None:
        raise TdxError("tdx_stock_job_reader_not_assembled")
    return runtime.jobs


def tdx_failure(error):
    classification = getattr(error, "classification", None) or (
        str(error)
        if isinstance(error, ContractError)
        else "tdx_missing_parameter"
        if isinstance(error, KeyError)
        else "tdx_invalid_parameter"
        if isinstance(error, (ValueError, TypeError))
        else type(error).__name__
    )
    return JSONResponse(
        dict(status="NOT_AVAILABLE", classification=classification),
        400
        if isinstance(error, (ContractError, ValueError, KeyError, TypeError))
        else 409
        if classification == "job_running"
        else 404
        if classification == "job_not_found"
        else 403
        if classification.endswith(("not_enabled", "not_authorized"))
        else 503,
    )


def present_tdx_job(job):
    command = job["command"]
    action = command["action"]
    day = command["end"]
    slot = None
    if action in {"universe", "update"}:
        if job["request_id"] == strategy_slot_id(day, action):
            slot = action
        elif action == "update" and job["request_id"] == strategy_slot_id(
            day, "review"
        ):
            slot = "review"
    origin = job.get("origin")
    if origin not in {"manual", "periodic"}:
        origin = "periodic" if slot else "unknown"
    return {**job, "origin": origin, "strategy_slot": slot}


def read_tdx_job(jobs, identity, request, *, roster=False):
    pairs = list(request.query_params.multi_items())
    query = dict(pairs)
    view = query.get("view")
    if view is not None:
        require(len(query) == len(pairs), "tdx_job_query")
        require(view in {"summary", "steps"}, "tdx_job_query")
        require(
            set(query)
            <= (
                {"view"} if view == "summary" else {"view", "offset", "limit", "search"}
            ),
            "tdx_job_query",
        )
    jobs.path(identity)  # Invalid request IDs remain parameter errors.
    try:
        # Historical full readers did not interpret query parameters.
        job = jobs.read(identity) if view is None else jobs.detail_summary(identity)
        if roster and job["command"]["action"] != "universe":
            raise TdxError("job_not_found")
        presented = present_tdx_job(job)
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        raise TdxError("tdx_job_unreadable") from None
    if view == "steps":
        offset, limit = int(query.get("offset", "0")), int(query.get("limit", "25"))
        search = query.get("search", "").strip()
        require(
            0 <= offset and 1 <= limit <= 100 and len(search) <= 200, "tdx_job_query"
        )
        try:
            return jobs.step_page(identity, offset=offset, limit=limit, search=search)
        except OSError, ValueError, KeyError, TypeError, AttributeError:
            raise TdxError("tdx_job_unreadable") from None
    return presented


def tdx_job_listing(jobs, *, roster=False):
    errors = []
    rows = jobs.summaries(read_errors=errors)
    presented = []
    for row in rows:
        try:
            if not roster or row["command"]["action"] == "universe":
                presented.append(present_tdx_job(row))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            errors.append(
                dict(
                    request_id=row["request_id"],
                    classification="tdx_job_unreadable",
                    cause_classification=type(error).__name__,
                )
            )
    return dict(
        status="PARTIAL" if errors else "OK",
        jobs=presented,
        read_errors=errors,
    )


def tdx_router(
    runtime=None,
    *,
    archive_stock_jobs=None,
    stock_weekly_read_session=None,
    stock_weekly_materialized=None,
    stock_weekly_projection_active_from: datetime | None = None,
    readonly_profile=False,
):
    if stock_weekly_projection_active_from is not None:
        require(
            isinstance(stock_weekly_projection_active_from, datetime)
            and stock_weekly_projection_active_from.utcoffset() is not None
            and callable(stock_weekly_materialized),
            "tdx_stock_weekly_projection_binding",
        )
    fail = tdx_failure
    router = APIRouter(prefix=PREFIX, tags=["tdx-stock-daily"])

    def ready(write=False):
        if readonly_profile and runtime is None:
            raise TdxError("tdx_stock_reader_not_assembled")
        if (
            runtime is None
            or not runtime.options.allow_read
            or write
            and not runtime.options.allow_collect
        ):
            raise TdxError("tdx_capability_not_enabled")

    def parameters(request, allowed):
        require(
            all(
                k in allowed and len(request.query_params.getlist(k)) == 1
                for k in request.query_params
            ),
            "tdx_query_parameters",
        )

    @router.get("/help")
    def help():
        return HELP

    @router.get("/status")
    def status():
        try:
            if readonly_profile:
                ready()
            roster = (
                published(runtime.store, latest_day())[1]
                if runtime and runtime.options.allow_read
                else None
            )
            return dict(
                dataset_id=HELP["dataset_id"],
                enabled=bool(runtime and runtime.options.allow_read),
                collect=bool(runtime and runtime.options.allow_collect),
                source_query=bool(runtime and runtime.options.allow_source_query),
                query_defaults=dict(
                    end=runtime.query.clock()
                    .astimezone(ZoneInfo("Asia/Shanghai"))
                    .date()
                    .isoformat()
                )
                if runtime
                else None,
                defaults=dict(start="1990-01-01", end=latest_day().isoformat()),
                price_basis="native_projection",
                return_qualification="NOT_QUALIFIED",
                provider_requests=0,
                roster=roster,
            )
        except Exception as error:
            return fail(error)

    @router.get("/summary")
    def summary():
        try:
            ready()
            return runtime.store.summary()
        except Exception as error:
            return fail(error)

    @router.get("/universe")
    def universe(request: Request):
        try:
            ready()
            parameters(request, {"as_of"})
            return runtime.store.universe(
                as_of=datetime.fromisoformat(request.query_params["as_of"])
                if "as_of" in request.query_params
                else None
            ) or dict(snapshot_id=None, members=[], provider_requests=0)
        except Exception as error:
            return fail(error)

    @router.get("/query")
    def query(request: Request):
        if request.query_params.get("period") in {"1w", "week"}:
            from market_data_foundation.web.tdx_stock_weekly_api import (
                daily_weekly_store,
                stock_weekly_query,
            )

            return stock_weekly_query(
                request,
                stock_weekly_read_session,
                daily_store=daily_weekly_store(runtime),
                materialized_read=stock_weekly_materialized,
                materialized_active_from=stock_weekly_projection_active_from,
            )
        try:
            ready()
            parameters(
                request,
                {
                    "day",
                    "start",
                    "end",
                    "market",
                    "instrument",
                    "as_of",
                    "offset",
                    "limit",
                    "local_only",
                    "snapshot_id",
                    "basis",
                    "period",
                    "security_type",
                    "order",
                },
            )
            q = request.query_params
            require(
                q.get("local_only", "false") in {"true", "false"}
                and q.get("basis", "native_projection") == "native_projection"
                and q.get("period", "1d") == "1d"
                and q.get("security_type", "stock") == "stock",
                "tdx_query_contract",
            )
            require(
                ("day" in q and "start" not in q and "end" not in q)
                or "day" not in q
                and "start" in q
                and "end" in q,
                "tdx_query_direction",
            )
            if (
                runtime.options.allow_source_query
                and q.get("local_only", "false") == "false"
                and "as_of" not in q
                and (
                    runtime.options.origin != ORIGIN
                    or not admitted(request, origin=runtime.options.origin)
                )
            ):
                raise TdxError("operator_not_authorized")
            return runtime.query.query(
                local_only=q.get("local_only", "false") == "true",
                snapshot_id=q.get("snapshot_id"),
                start=date.fromisoformat(q.get("day") or q["start"]),
                end=date.fromisoformat(q.get("day") or q["end"]),
                market=int(q["market"]) if "market" in q else None,
                instrument=q.get("instrument"),
                as_of=datetime.fromisoformat(q["as_of"]) if "as_of" in q else None,
                offset=int(q.get("offset", "0")),
                limit=int(q.get("limit", "100")),
                order=q.get("order", "asc"),
            )
        except Exception as error:
            return fail(error)

    @router.get("/coverage")
    def report(request: Request):
        try:
            ready()
            parameters(request, {"day", "as_of", "request_id", "offset", "limit"})
            q = request.query_params
            value = coverage(
                runtime.store,
                date.fromisoformat(q["day"]),
                as_of=datetime.fromisoformat(q["as_of"]) if "as_of" in q else None,
                job=tdx_job_reader(runtime).read(q["request_id"])
                if "request_id" in q
                else None,
            )
            offset = int(q.get("offset", "0"))
            limit = int(q.get("limit", "100"))
            require(offset >= 0 and 1 <= limit <= 10000, "tdx_coverage_page")
            value["missing_total"] = len(value["missing"])
            value["missing"] = value["missing"][offset : offset + limit]
            value.update(offset=offset, limit=limit)
            return value
        except Exception as error:
            return fail(error)

    @router.get("/jobs")
    def jobs():
        try:
            ready()
            return tdx_job_listing(tdx_job_reader(runtime))
        except Exception as error:
            return fail(error)

    @router.get("/jobs/{identity}")
    def detail(identity: str, request: Request):
        try:
            if archive_stock_jobs is not None:
                return read_tdx_job(archive_stock_jobs, identity, request)
            ready()
            return read_tdx_job(tdx_job_reader(runtime), identity, request)
        except Exception as error:
            return fail(error)

    @router.post("/jobs", status_code=202)
    async def submit(request: Request):
        try:
            ready(True)
            if not admitted_tdx_write(request, origin=runtime.options.origin):
                raise TdxError("operator_not_authorized")
            return runtime.jobs.submit(
                await body(request, max_size=160000), origin="manual"
            )
        except Exception as error:
            return fail(error)

    @router.post("/jobs/resume", status_code=202)
    async def resume(request: Request):
        try:
            ready(True)
            if not admitted_tdx_write(request, origin=runtime.options.origin):
                raise TdxError("operator_not_authorized")
            command = await body(request)
            require(set(command) == {"request_id"}, "tdx_resume_shape")
            return runtime.jobs.resume(command["request_id"])
        except Exception as error:
            return fail(error)

    @router.get("/strategy")
    def strategy():
        try:
            ready()
            if runtime.strategy is None:
                raise TdxError("tdx_stock_strategy_not_assembled")
            return runtime.strategy.read()
        except Exception as error:
            return fail(error)

    @router.post("/strategy")
    async def set_strategy(request: Request):
        try:
            ready(True)
            if not admitted_tdx_write(request, origin=runtime.options.origin):
                raise TdxError("operator_not_authorized")
            command = await body(request)
            require(
                set(command) == {"enabled"} and type(command["enabled"]) is bool,
                "tdx_strategy_shape",
            )
            return runtime.strategy.set(command["enabled"])
        except Exception as error:
            return fail(error)

    return router
