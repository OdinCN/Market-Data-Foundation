"""Exact, opt-in ETF list write routes for the shared workbench."""

import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.web.cpi_timeseries_jobs import WebError
from market_data_foundation.web.gdp_api import body, request_schema
from market_data_foundation.web.pce_dev_host import admitted_local_operator
from market_data_foundation.web.tdx_workbench_reads import PREFIX

BASE = PREFIX + "/etf-list"
PATHS = {BASE + "/jobs", BASE + "/strategy"}


def admitted_etf_list_write(request, *, origin):
    path, headers = request.scope["path"], request.headers
    length = headers.getlist("content-length")
    return (
        request.method == "POST"
        and path in PATHS
        and request.scope.get("raw_path") in (None, path.encode("ascii"))
        and not request.scope["query_string"]
        and headers.getlist("origin") == [origin]
        and headers.getlist("content-type") == ["application/json"]
        and "transfer-encoding" not in headers
        and (not length or (len(length) == 1 and re.fullmatch(r"[0-9]+", length[0])))
        and len(headers.getlist("sec-fetch-site")) <= 1
        and not any(
            name.startswith("x-forwarded-")
            or name in {"x-real-ip", "proxy-authorization"}
            for name in headers
        )
        and request.client is not None
        and request.client.host == "127.0.0.1"
        and admitted_local_operator(request, origin=origin)
    )


def etf_list_write_router(writer, *, origin):
    router = APIRouter(prefix=BASE, tags=["tdx-etf-list-write"])

    async def execute(request, *, strategy=False):
        try:
            require(
                admitted_etf_list_write(request, origin=origin),
                "tdx_live_not_authorized",
            )
            command = await body(request)
            if strategy:
                require(
                    type(command) is dict and set(command) == {"enabled"},
                    "tdx_live_strategy_fields",
                )
                return await run_in_threadpool(writer.set_strategy, command["enabled"])
            require(
                type(command) is dict
                and set(command) in ({"request_id"}, {"request_id", "history"}),
                "tdx_live_request_fields",
            )
            require("history" not in command, "tdx_live_history_fields")
            return await run_in_threadpool(writer.submit, command["request_id"])
        except WebError as error:
            classification, status = error.classification, error.status
        except ContractError as error:
            classification = error.args[0]
            status = {
                "tdx_live_not_authorized": 403,
                "tdx_live_capability_not_enabled": 403,
                "tdx_live_request_intent_conflict": 409,
                "tdx_live_publication_unresolved": 409,
                "tdx_live_request_identity": 400,
                "tdx_live_request_fields": 400,
                "tdx_live_history_fields": 400,
                "tdx_live_strategy_fields": 400,
                "tdx_live_strategy_intent": 400,
            }.get(classification)
            if status is None:
                classification, status = "tdx_etf_list_write_unavailable", 503
        except Exception:
            classification, status = "tdx_etf_list_write_unavailable", 503
        return JSONResponse(
            dict(classification=classification),
            status,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.post(
        "/jobs",
        status_code=202,
        openapi_extra=request_schema(
            {"request_id": {"type": "string", "format": "uuid"}}, ["request_id"]
        ),
    )
    async def submit(request: Request):
        return await execute(request)

    @router.post(
        "/strategy",
        openapi_extra=request_schema({"enabled": {"type": "boolean"}}, ["enabled"]),
    )
    async def save_strategy(request: Request):
        return await execute(request, strategy=True)

    return router
