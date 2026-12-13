"""Public local read routes for retained native stock weeks."""

import re
from datetime import UTC, date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_stock_weekly import (
    INVALID,
    PERIODS,
    legacy_weekly_result,
)
from market_data_foundation.historical.tdx_stock_weekly_daily import (
    DailyStockWeekly,
    stock_weekly_projection,
)

PREFIX = "/api/r5/tdx/stock/weekly"
MAIN_QUERY = "/api/r5/tdx/daily/query"
COMMON = {"period", "market", "as_of", "version", "offset", "limit"}
QUERY = COMMON | {
    "instrument",
    "start",
    "end",
    "day",
    "latest",
    "order",
    "local_only",
    "security_type",
    "basis",
    "missing_offset",
    "missing_limit",
}
INSTRUMENTS = COMMON | {"search"}
HELP = dict(
    title="沪深北股票原生周 K",
    endpoints=dict(
        query=MAIN_QUERY + "?period=1w",
        compatibility_query=PREFIX + "/query",
        instruments=PREFIX + "/instruments",
        help=PREFIX + "/help",
    ),
    parameters=dict(
        period="1w 或 week；主入口须提供，兼容入口默认 1w。",
        market="0=深市，1=沪市，2=北交所；横截面可省略。",
        instrument="六位代码；单标的必须同时提供 market。",
        start_end="起止过滤按原生周归属；日期可单侧提供。",
        day="指定周内某天；若同传 start/end，日期必须相同。",
        latest="主入口 true 取单标的最新留存周，须不带日期；旧周入口只接受 false。",
        as_of="带时区的发布可见截止；续页固定响应时间。",
        version="可选。指定时只查该次发布；普通翻页沿用 as_of，不带版号。",
        order="desc 或 asc；同日市场和代码升序。",
        offset_limit="offset 从 0 开始；行情页最多 1000，选择器页最多 100。",
        search="选择器匹配留存代码，可带 sz、sh、bj 前缀。",
        local_only="只读本地留存，false/0 为兼容输入。",
        missing_offset_limit="独立缺口分页；无执行证据时 assessed=false。",
    ),
    notes=[
        "旧 weekly/query 返回 coverage=null 及两个空执行字段；"
        "原始接收字符串和有证据的旧行字段原样带出。"
        "参数校验失败为400；不将此 GET 合约改为框架422。",
        "按周发布读取原生事实，保留未收周、来源日期、原接收时间和各自可用时点。",
        "普通查询每个股票交易周取当时可见的留存；跨发布结果的顶层版号为空。",
        "选择器和行情共用可见留存；留存身份不表明历史全市场名册。",
        "有依据才换算元、手、股和元成交额。原生字段始终保留。",
        "空结果表示没有符合条件的留存。查询不访问来源端，不推断完整覆盖。",
    ],
    provider_requests=0,
)


# The original templated route advertised this shared validation schema.
WEEKLY_VALIDATION_RESPONSE = {
    "description": "Validation Error",
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "detail": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["loc", "msg", "type"],
                            "properties": {
                                "loc": {
                                    "type": "array",
                                    "items": {
                                        "anyOf": [
                                            {"type": "string"},
                                            {"type": "integer"},
                                        ]
                                    },
                                },
                                "msg": {"type": "string"},
                                "type": {"type": "string"},
                            },
                        },
                    }
                },
            },
        }
    },
}


def response(document, status=200):
    return JSONResponse(
        jsonable_encoder(document), status, headers={"Cache-Control": "no-store"}
    )


def validate_legacy_weekly(q, family, fields):
    """The old GET parser raises contract errors (HTTP 400), not model 422."""
    require(
        all(key in fields and len(q.getlist(key)) == 1 for key in q),
        "tdx_weekly_parameters",
    )
    require(q.get("period", "1w") in PERIODS, "tdx_weekly_period")
    require(q.get("security_type", family) == family, "tdx_weekly_security_type")
    require(q.get("basis", "native") == "native", "tdx_weekly_native_basis")
    require(
        all(q[k] for k in ("as_of", "version") if k in q),
        "tdx_weekly_empty_cutoff_or_identity",
    )
    require(q.get("market", "0") in {"0", "1", "2"}, "tdx_weekly_market")
    require(
        not q.get("instrument") or re.fullmatch(r"[0-9]{6}", q["instrument"]),
        "tdx_weekly_instrument",
    )
    require(
        q.get("local_only", "false") in {"true", "false", "0", "1"},
        "tdx_weekly_local_only",
    )
    require(q.get("latest", "false") == "false", "tdx_weekly_latest")
    if "as_of" in q:
        require(
            datetime.fromisoformat(q["as_of"]).utcoffset() is not None,
            "tdx_weekly_as_of_zone",
        )
    for key in ("start", "end", "day"):
        if key in q:
            date.fromisoformat(q[key])
    require(
        not (q.get("start") and q.get("end")) or q["start"] <= q["end"],
        "tdx_weekly_query_range",
    )
    require("instrument" not in q or "market" in q, "tdx_weekly_exchange_required")
    require(q.get("order", "desc") in {"asc", "desc"}, "tdx_weekly_query")
    require(
        int(q.get("offset", "0")) >= 0 and 1 <= int(q.get("limit", "100")) <= 1000,
        "tdx_weekly_pagination",
    )
    require(
        int(q.get("missing_offset", "0")) >= 0
        and 1 <= int(q.get("missing_limit", "100")) <= 1000,
        "tdx_weekly_missing_pagination",
    )


def parameters(request, method, *, legacy=False):
    q = request.query_params
    fields = (
        (QUERY if legacy else QUERY | {"weekly_source"})
        if method == "query"
        else (INSTRUMENTS | {"source"})
    )
    if legacy:
        validate_legacy_weekly(q, "stock", fields)
    require(
        all(
            key in fields and len(q.getlist(key)) == 1 and (q[key] or key == "search")
            for key in q
        ),
        INVALID,
    )
    values = dict(q)
    require(values.get("period", "1w") in PERIODS, INVALID)
    require(values.get("weekly_source", "auto") in {"auto", "native"}, INVALID)
    require(values.get("source", "native") in {"daily", "native"}, INVALID)
    if "market" in values:
        require(values["market"] in ("0", "1", "2"), INVALID)
        values["market"] = int(values["market"])
    for key in ("offset", "limit", "missing_offset", "missing_limit"):
        if key in values:
            require(re.fullmatch(r"[0-9]{1,10}", values[key]), INVALID)
            values[key] = int(values[key])
    require(
        0 <= values.get("offset", 0) <= 2147483647
        and 1 <= values.get("limit", 100) <= (1000 if method == "query" else 100),
        INVALID,
    )
    require(
        values.get("missing_offset", 0) <= 2147483647
        and 1 <= values.get("missing_limit", 100) <= 1000,
        INVALID,
    )
    for key in ("start", "end", "day"):
        if key in values:
            require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[key]), INVALID)
            values[key] = date.fromisoformat(values[key])
    if "version" in values:
        require(re.fullmatch(r"[A-Za-z0-9:_.@-]{1,180}", values["version"]), INVALID)
    if "as_of" in values:
        require(len(values["as_of"]) <= 40, INVALID)
        cutoff = datetime.fromisoformat(values["as_of"])
        require(cutoff.utcoffset() is not None, INVALID)
        values["as_of"] = cutoff
    return values


def daily_weekly_store(runtime):
    if runtime is not None and runtime.options.allow_read:
        store = getattr(runtime, "store", None)
        if callable(getattr(store, "weekly_daily_inputs", None)):
            return store
    return None


def _read(
    request,
    read_session,
    method,
    *,
    legacy=False,
    daily_store=None,
    materialized_read=None,
    materialized_active_from=None,
):
    try:
        values = parameters(request, method, legacy=legacy)
    except (ContractError, ValueError) as error:
        return response(
            dict(
                classification=error.args[0]
                if isinstance(error, ContractError)
                else "tdx_invalid_parameter"
                if legacy
                else INVALID,
                provider_requests=0,
                **({"status": "NOT_AVAILABLE"} if legacy else {}),
            ),
            400,
        )
    try:
        weekly_source = values.pop("weekly_source", "auto")
        picker_source = values.pop("source", "native")
        if not legacy and values.get("version") is None:
            if method == "instruments" and picker_source == "daily":
                if daily_store is None:
                    return response(
                        dict(
                            classification="tdx_stock_daily_reader_not_assembled",
                            provider_requests=0,
                        ),
                        503,
                    )
                return response(DailyStockWeekly(daily_store).instruments(**values))
            if method == "query" and weekly_source == "auto":
                if values.get("instrument") is not None and daily_store is not None:
                    reader = DailyStockWeekly(daily_store, native_session=read_session)
                    return response(reader.query(**values))
                if (
                    values.get("instrument") is None
                    and materialized_active_from is not None
                ):
                    now = datetime.now(UTC)
                    if (values.get("as_of") or now) >= materialized_active_from:
                        section = stock_weekly_projection(
                            materialized_read, values, now
                        )
                        if section is not None:
                            return response(section)
        if read_session is None:
            return response(
                dict(
                    classification="tdx_stock_weekly_reader_not_assembled",
                    provider_requests=0,
                ),
                503,
            )
        with read_session() as reader:
            result = getattr(reader, method)(
                **values, **({"include_retained_evidence": True} if legacy else {})
            )
            return response(legacy_weekly_result(result, values) if legacy else result)
    except ContractError as error:
        classification, status = error.args[0], 400
    except Exception:
        classification, status = "tdx_stock_weekly_read_unavailable", 503
    return response(
        dict(
            classification=classification,
            provider_requests=0,
            **({"status": "NOT_AVAILABLE"} if legacy else {}),
        ),
        status,
    )


def stock_weekly_query(
    request,
    read_session,
    *,
    daily_store=None,
    materialized_read=None,
    materialized_active_from=None,
):
    return _read(
        request,
        read_session,
        "query",
        daily_store=daily_store,
        materialized_read=materialized_read,
        materialized_active_from=materialized_active_from,
    )


def stock_weekly_router(*, read_session=None, daily_runtime=None):
    router = APIRouter(prefix=PREFIX, tags=["tdx-stock-weekly-local"])

    @router.get("/query", responses={422: WEEKLY_VALIDATION_RESPONSE})
    def query(request: Request):
        return _read(request, read_session, "query", legacy=True)

    @router.get("/instruments", responses={422: WEEKLY_VALIDATION_RESPONSE})
    def instruments(request: Request):
        return _read(
            request,
            read_session,
            "instruments",
            daily_store=daily_weekly_store(daily_runtime),
        )

    @router.get("/help", responses={422: WEEKLY_VALIDATION_RESPONSE})
    def help():
        return response(HELP)

    return router
