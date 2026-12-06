"""GET compatibility for the unified A-share calendar; no write executor."""

from contextlib import contextmanager
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.ashare_calendar import (
    ASSET,
    BINDING,
    PREFIX,
    calendar_query,
    published_calendar_facts,
    validate_query,
)
from market_data_foundation.historical.tdx_trading_calendar import EXCHANGE_INDEX
from market_data_foundation.web.ashare_calendar_read import (
    CalendarReadUnavailable,
    ScopedTradeHistory,
)


def calendar_router(host=None):
    router = APIRouter(prefix=PREFIX, tags=["ashare-calendar"])

    def failure(error):
        if isinstance(error, CalendarReadUnavailable):
            classification = error.classification
            status = 404 if classification == "job_not_found" else 503
        elif isinstance(error, ContractError):
            classification, status = str(error), 400
        elif isinstance(error, ValueError):
            classification, status = "calendar_invalid_parameter", 400
        else:
            classification, status = "calendar_read_unavailable", 503
        return JSONResponse(
            dict(status="NOT_AVAILABLE", classification=classification), status
        )

    def fields(request, allowed):
        pairs = list(request.query_params.multi_items())
        require(
            len(dict(pairs)) == len(pairs) and set(dict(pairs)) <= allowed,
            "calendar_query_fields",
        )

    @contextmanager
    def calendar():
        if host is None or host.calendar_scope is None:
            raise CalendarReadUnavailable("calendar_read_not_configured")
        try:
            with host.calendar_scope() as store:
                yield store
        except Exception:
            raise CalendarReadUnavailable("calendar_read_unavailable") from None

    @router.get("/query")
    def query(
        request: Request,
        start: str,
        end: str,
        as_of: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ):
        try:
            fields(request, {"start", "end", "as_of", "offset", "limit"})
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            cutoff = (
                datetime.fromisoformat(as_of)
                if as_of is not None
                else host.clock()
                if host is not None
                else datetime.now(UTC)
            )
            validate_query(first, last, cutoff, offset, limit)
            with calendar() as store:
                result = calendar_query(
                    store,
                    first,
                    last,
                    as_of=cutoff,
                    offset=offset,
                    limit=limit,
                    history_store=ScopedTradeHistory(host.history_scope)
                    if host.history_scope is not None
                    else None,
                )
            if host.history_scope is None:
                result["history_error"] = "calendar_history_read_not_configured"
            return result
        except Exception as error:
            return failure(error)

    @router.get("/preview")
    def preview(request: Request, start: str, end: str):
        try:
            fields(request, {"start", "end"})
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            now = host.clock() if host is not None else datetime.now(UTC)
            validate_query(first, last, now, 0, 1)
            with calendar() as store:
                return calendar_query(store, first, last, as_of=now, limit=1)
        except Exception as error:
            return failure(error)

    @router.get("/help")
    def help():
        return dict(
            asset=ASSET,
            revision="r1",
            binding=BINDING,
            source=EXCHANGE_INDEX,
            query=PREFIX + "/query",
            jobs=PREFIX + "/jobs",
            semantics=(
                "国务院公告用于提前排程，交易所年度及追加公告用于确认、更正。"
                "缺少已发布年度时保留未知。历史正成交量可用于核验开市。"
                "本装配只读；年度、成交、任务与策略分别绑定，不提供采集提交。"
            ),
            write_eligible=False,
        )

    @router.get("/status")
    def status():
        try:
            with calendar() as store:
                now = host.clock()
                year = now.astimezone(ZoneInfo("Asia/Shanghai")).year
                years = published_calendar_facts(store, as_of=now)
            try:
                strategy = host.strategy()
            except CalendarReadUnavailable as error:
                strategy = dict(
                    status="NOT_AVAILABLE", classification=error.classification
                )
            return dict(
                asset=ASSET,
                capability_enabled=strategy.get("capability_enabled"),
                write_eligible=False,
                maintenance_error=strategy.get("maintenance_error"),
                defaults=dict(start=f"{year}-01-01", end=f"{year + 1}-12-31"),
                years=years,
                strategy=strategy,
            )
        except Exception as error:
            return failure(error)

    def jobs():
        if host is None or host.jobs is None:
            raise CalendarReadUnavailable("calendar_jobs_read_not_configured")
        return host.jobs

    @router.get("/jobs")
    def listing():
        try:
            return dict(jobs=jobs().list())
        except Exception as error:
            return failure(error)

    @router.get("/jobs/{identity}")
    def read(identity: str):
        try:
            return jobs().read(identity)
        except Exception as error:
            return failure(error)

    @router.get("/strategy")
    def strategy():
        try:
            if host is None:
                raise CalendarReadUnavailable("calendar_strategy_read_not_configured")
            return host.strategy()
        except Exception as error:
            return failure(error)

    return router
