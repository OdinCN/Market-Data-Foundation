"""Local TDX statistics values, independent of ordinary native board quotes."""

import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_board_statistics import (
    PERIODS,
    PUBLIC_FIELDS,
)

PREFIX = "/api/r5/tdx/sector/statistics"
PARAMETERS = {"code", "period", "start", "end", "as_of", "offset", "limit"}
HELP = dict(
    title="TDX 板块统计指数值",
    endpoints={method: PREFIX + "/" + method for method in ("query", "help")},
    parameters=dict(
        code="六位统计指数代码；省略查询全部留存统计值。",
        period="1d（默认）或 1w。",
        start="起始来源日期 YYYY-MM-DD，可省略。",
        end="截止来源日期 YYYY-MM-DD，可省略。",
        as_of="带时区的 MDF 发布可见截止；翻页沿用此回执。",
        offset="从 0 开始的偏移；翻页使用 next_offset。",
        limit="每页 1–100 条，默认 100。",
    ),
    fields=list(PUBLIC_FIELDS),
    notes=[
        "日周均按来源日期筛选，周返回原生来源日期与所属周。",
        "日期倒序、同日代码升序，先选择截止可见版本再分页。",
        "每行独立返回发布、名录证明和原始报文摘要。翻页沿用原筛选与 as_of。",
        "已核定业务值和原生槽位分别返回；空单位或计数保持为空。",
        "业务数值和可用原生槽位沿用 JSON number，未核定字段保留 null。",
        "统计值接口零上游，普通行情与统计指标分别查询。",
    ],
    provider_requests=0,
)


def response(document, status=200):
    return JSONResponse(
        jsonable_encoder(document), status, headers={"Cache-Control": "no-store"}
    )


def parameters(request):
    params = request.query_params
    require(
        all(
            key in PARAMETERS and len(params.getlist(key)) == 1 and params[key]
            for key in params
        ),
        "tdx_statistics_parameters",
    )
    values = dict(params)
    require(
        values.get("period", "1d") in PERIODS
        and ("code" not in values or re.fullmatch(r"[0-9]{6}", values["code"])),
        "tdx_statistics_parameters",
    )
    for key in ("start", "end"):
        if key in values:
            require(
                re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[key]),
                "tdx_statistics_parameters",
            )
            values[key] = date.fromisoformat(values[key])
    if "as_of" in values:
        require(len(values["as_of"]) <= 40, "tdx_statistics_parameters")
        cutoff = datetime.fromisoformat(values["as_of"])
        require(cutoff.utcoffset() is not None, "tdx_statistics_parameters")
        values["as_of"] = cutoff
    for key in ("offset", "limit"):
        if key in values:
            require(
                re.fullmatch(r"[0-9]{1,19}", values[key]), "tdx_statistics_parameters"
            )
            values[key] = int(values[key])
    start, end = values.get("start"), values.get("end")
    require(
        (start is None or end is None or start <= end)
        and 0 <= values.get("offset", 0) <= 2**63 - 1
        and 1 <= values.get("limit", 100) <= 100,
        "tdx_statistics_parameters",
    )
    return values


def board_statistics_router(*, read_session=None):
    router = APIRouter(prefix=PREFIX, tags=["tdx-board-statistics-local"])

    @router.get("/query")
    def query(request: Request):
        try:
            values = parameters(request)
        except ContractError, ValueError:
            return response(
                dict(classification="tdx_statistics_parameters", provider_requests=0),
                400,
            )
        if read_session is None:
            return response(
                dict(
                    classification="tdx_statistics_reader_not_assembled",
                    provider_requests=0,
                ),
                503,
            )
        try:
            with read_session() as reader:
                return response(reader.query(**values))
        except ContractError:
            classification, status = "tdx_statistics_parameters", 400
        except Exception:
            classification, status = "tdx_statistics_read_unavailable", 503
        return response(
            dict(classification=classification, provider_requests=0), status
        )

    @router.get("/help")
    def help():
        return response(HELP)

    return router
