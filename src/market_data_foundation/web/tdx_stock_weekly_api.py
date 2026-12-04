"""Public local read routes for retained native stock weeks."""

import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_stock_weekly import INVALID, PERIODS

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
        latest="true 取单标的最新留存周，须不带日期。",
        as_of="带时区的发布可见截止；续页固定响应时间。",
        version="周行情发布身份；续页固定响应版本。",
        order="desc 或 asc；同日市场和代码升序。",
        offset_limit="offset 从 0 开始；行情页最多 1000，选择器页最多 100。",
        search="选择器匹配留存代码，可带 sz、sh、bj 前缀。",
        local_only="只读本地留存，false/0 为兼容输入。",
    ),
    notes=[
        "按周发布读取原生事实，保留未收周、来源日期、原接收时间和各自可用时点。",
        "选择器与行情共用所选发布；留存身份不表明历史全市场名册。",
        "有依据才换算元、手、股和元成交额。原生字段始终保留。",
        "空结果表示没有符合条件的留存。查询不访问来源端，不推断完整覆盖。",
    ],
    provider_requests=0,
)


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
        INVALID,
    )
    values = dict(q)
    require(values.get("period", "1w") in PERIODS, INVALID)
    if "market" in values:
        require(values["market"] in ("0", "1", "2"), INVALID)
        values["market"] = int(values["market"])
    for key in ("offset", "limit"):
        if key in values:
            require(re.fullmatch(r"[0-9]{1,10}", values[key]), INVALID)
            values[key] = int(values[key])
    require(
        0 <= values.get("offset", 0) <= 2147483647
        and 1 <= values.get("limit", 100) <= (1000 if method == "query" else 100),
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


def _read(request, read_session, method):
    try:
        values = parameters(request, method)
    except ContractError, ValueError:
        return response(dict(classification=INVALID, provider_requests=0), 400)
    if read_session is None:
        return response(
            dict(
                classification="tdx_stock_weekly_reader_not_assembled",
                provider_requests=0,
            ),
            503,
        )
    try:
        with read_session() as reader:
            return response(getattr(reader, method)(**values))
    except ContractError as error:
        classification, status = error.args[0], 400
    except Exception:
        classification, status = "tdx_stock_weekly_read_unavailable", 503
    return response(dict(classification=classification, provider_requests=0), status)


def stock_weekly_query(request, read_session):
    return _read(request, read_session, "query")


def stock_weekly_router(*, read_session=None):
    router = APIRouter(prefix=PREFIX, tags=["tdx-stock-weekly-local"])

    @router.get("/query")
    def query(request: Request):
        return stock_weekly_query(request, read_session)

    @router.get("/instruments")
    def instruments(request: Request):
        return _read(request, read_session, "instruments")

    @router.get("/help")
    def help():
        return response(HELP)

    return router
