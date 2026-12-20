"""Native TDX board quotes from retained local publications."""

import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_board_kline import CATEGORIES, PERIODS
from market_data_foundation.historical.tdx_board_kline_contract import (
    PREFIX,
    TITLE,
    WEEKLY,
)
from market_data_foundation.web.tdx_board_kline_compat import (
    HELP as WEEKLY_HELP,
)
from market_data_foundation.web.tdx_board_kline_compat import (
    weekly_openapi,
    weekly_parameters,
    weekly_read,
)
from market_data_foundation.web.tdx_stock_weekly_api import WEEKLY_VALIDATION_RESPONSE

COMMON = {
    "period",
    "category",
    "sector_id",
    "day",
    "as_of",
    "board_version",
    "snapshot_id",
    "version",
    "offset",
    "limit",
    "local_only",
}
QUERY = COMMON | {"start", "end", "order", "weekly_source"}
INSTRUMENTS = COMMON | {"search", "selection"}
HELP = dict(
    title=TITLE,
    dataset_id="mdf.market.tdx.sector.daily.native",
    revision="r1",
    endpoints={
        method: PREFIX + "/" + method for method in ("query", "instruments", "help")
    },
    parameters=dict(
        period="1d/day（默认）或 1w/week。",
        weekly_source="单标默认 auto，从可见日线合成；native 读取原生留存。",
        category="all（默认）、industry、concept、style 或 region。",
        sector_id="沪市板块身份，如 tdx:board:sh:880302；省略查询横截面。",
        start_end="起止日期同时提供；单日用于横截面。均省略时取最新留存日或所属周。",
        day="周线行情为单周日期别名；日线行情和选择器为分类观测截止日。",
        as_of="带时区的发布可见截止时间；下一页沿用回执。",
        board_version="截止可见的板块名录版本；下一页沿用回执。",
        version="snapshot_id 与 version 兼容。周线选择发布，日线跨类别默认逐行带版本。",
        offset_limit="offset ≥ 0；行情页限 1000、选择器页限 100。",
        search="选择器支持板块代码或名称；selection 固定一个板块。",
        order="asc 或 desc；同行情日按板块身份排序。",
        local_only="仅对本地留存读取，兼容 false/0 输入。",
    ),
    notes=[
        "行业、概念、风格和地区的原生行情独立于统计指数。",
        "关系支持的原生量纲为千分之一点、手和千分之一元；无证据的数值保持原生。",
        "同周任意日期查询同一周。派生行标记日线来源，原生留存保留原接收时间。",
        "名录、行情版本和行数来自本地留存；不推断全市场覆盖。",
        "无同版名录归属的普通行保留行情身份；名称留空，身份标记为 retained_identity。",
    ],
    provider_requests=0,
)
HELP["endpoints"]["weekly_compatibility"] = WEEKLY + "/query"


def response(document, status=200):
    return JSONResponse(
        jsonable_encoder(document), status, headers={"Cache-Control": "no-store"}
    )


def parameters(request, method):
    q = request.query_params
    fields = QUERY if method == "query" else INSTRUMENTS
    require(
        all(
            key in fields and len(q.getlist(key)) == 1 and (q[key] or key == "search")
            for key in q
        ),
        "tdx_board_kline_parameters",
    )
    values = dict(q)
    require(values.get("period", "1d") in PERIODS, "tdx_board_kline_period")
    require(
        values.get("category", "all") in ("all", *CATEGORIES),
        "tdx_board_kline_category",
    )
    for key in ("offset", "limit"):
        if key in values:
            require(re.fullmatch(r"[0-9]{1,10}", values[key]), "tdx_board_kline_page")
            values[key] = int(values[key])
    require(
        0 <= values.get("offset", 0) <= 2147483647
        and 1 <= values.get("limit", 100) <= (1000 if method == "query" else 100),
        "tdx_board_kline_page",
    )
    for key in ("day", "start", "end"):
        if key in values:
            require(
                re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[key]),
                "tdx_board_kline_range",
            )
            values[key] = date.fromisoformat(values[key])
    for key in ("board_version", "snapshot_id", "version"):
        if key in values:
            require(
                re.fullmatch(r"[A-Za-z0-9:_.@-]{1,180}", values[key]),
                "tdx_board_kline_parameters",
            )
    if "as_of" in values:
        require(len(values["as_of"]) <= 40, "tdx_board_kline_cutoff")
        cutoff = datetime.fromisoformat(values["as_of"])
        require(cutoff.utcoffset() is not None, "tdx_board_kline_cutoff")
        values["as_of"] = cutoff
    return values


class BoardReadUnavailable(RuntimeError):
    """The selected read capability is not assembled on this binding."""


def board_kline_router(*, read_session=None, continuation_pins=False):
    router = APIRouter(tags=["tdx-board-native-kline-local"])

    def read(request, method, *, legacy=False):
        try:
            values = (
                weekly_parameters(request, method)
                if legacy
                else parameters(request, method)
            )
            if read_session is None:
                return response(
                    dict(
                        classification="tdx_board_kline_reader_not_assembled",
                        provider_requests=0,
                        **({"status": "NOT_AVAILABLE"} if legacy else {}),
                    ),
                    503,
                )
            with read_session() as reader:
                document = (
                    weekly_read(
                        reader, method, values, continuation_pins=continuation_pins
                    )
                    if legacy
                    else getattr(reader, method)(**values)
                )
            return response(document)
        except BoardReadUnavailable as error:
            classification, status = error.args[0], 503
        except ContractError as error:
            classification, status = error.args[0], 400
        except ValueError:
            classification, status = (
                ("tdx_invalid_parameter" if legacy else "tdx_board_kline_parameters"),
                400,
            )
        except Exception:
            classification, status = "tdx_board_kline_read_unavailable", 503
        if legacy:
            classification = {
                "tdx_board_kline_identity": "tdx_weekly_sector_identity",
                "tdx_board_kline_range": "tdx_weekly_query_range",
                "tdx_board_kline_search": "tdx_weekly_search",
            }.get(classification, classification)
        return response(
            dict(
                classification=classification,
                provider_requests=0,
                **({"status": "NOT_AVAILABLE"} if legacy else {}),
            ),
            status,
        )

    @router.get(PREFIX + "/query")
    def query(request: Request):
        return read(request, "query")

    @router.get(PREFIX + "/instruments")
    def instruments(request: Request):
        return read(request, "instruments")

    @router.get(PREFIX + "/help")
    def help():
        return response(HELP)

    @router.get(
        WEEKLY + "/query",
        responses={422: WEEKLY_VALIDATION_RESPONSE},
        openapi_extra=weekly_openapi("query"),
    )
    def weekly_query(request: Request):
        return read(request, "query", legacy=True)

    @router.get(
        WEEKLY + "/instruments",
        responses={422: WEEKLY_VALIDATION_RESPONSE},
        openapi_extra=weekly_openapi("instruments"),
    )
    def weekly_instruments(request: Request):
        return read(request, "instruments", legacy=True)

    @router.get(WEEKLY + "/help", responses={422: WEEKLY_VALIDATION_RESPONSE})
    def weekly_help():
        return response(WEEKLY_HELP)

    return router
