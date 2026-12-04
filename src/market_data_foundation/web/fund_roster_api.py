"""Compatible fund list routes; no source or collection operations."""

from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.fund_roster import FundReadUnavailable
from market_data_foundation.historical.fund_roster_contract import PREFIX

FIELDS = {
    "as_of",
    "version",
    "index_snapshot_id",
    "security_type",
    "access_scope",
    "market",
    "instrument",
    "search",
    "fund_type",
    "product_group",
    "fund_subtype",
    "fund_classification_tags",
    "management_style",
    "investment_direction",
    "investment_scope",
    "tag",
    "trading_rule",
    "turnaround_status",
    "limit_20pct_status",
    "limit_20pct",
    "offset",
    "limit",
    "order",
    "projection",
}
HELP = {
    "endpoints": {k: PREFIX + "/" + k for k in ("query", "filters", "help")},
    "parameters": {
        "as_of": "带时区的本地发布截止；分类和指数均不得越过此时点",
        "version": "固定基金名录版本，翻页同时固定 as_of",
        "index_snapshot_id": "固定官方指数快照；none 明确未使用指数快照",
        "security_type": "旧默认 etf 为严格 ETF；fund 读取所有基金类型；all 为兼容别名",
        "access_scope": "all / listed / subscription / unknown；页面默认 listed",
        "product_group": "etf / lof / closed / reits；无核实类型保持未核实",
        "market": "0 深市，1 沪市；instrument 为准确六位代码",
        "search": "基金代码、名称、全拼、简拼或 SH/SZ 限定代码",
        "management_style": "已有主动、被动、指数增强投资属性；不从基准推断",
        "investment_direction / investment_scope": "名录发布内的原有投资属性",
        "turnaround_status": "yes / no / unknown / not_applicable",
        "limit_20pct_status": "applies / not_applies / unknown / not_applicable",
        "fund_type / tag / trading_rule / limit_20pct": (
            "已有精确筛选；原始20%标签明确拒绝"
        ),
        "offset / limit / order": "服务端偏移，每页 1 至 100，asc / desc",
        "fund_subtype / fund_classification_tags": (
            "已发布细分及属性交集；不使用当前值补历史"
        ),
        "projection": (
            "summary；detail 必须准确 market/instrument，offset=0、limit=1；full 拒绝"
        ),
    },
    "identity": (
        "仅有发布证据的被动/增强直接跟踪目标可精确关联 canonical official_id；"
        "行情编号、模糊名称、基准和外部指数家族不作官方身份。"
        "主动基金无跟踪代码，业绩基准独立。"
    ),
    "compatibility": (
        "兼容已有查询路径与资产。未装配的写入、K线及扩展投影不在此读侧切片中。"
    ),
    "provider_requests": 0,
}


def fund_roster_router(*, read_session=None):
    router = APIRouter(prefix=PREFIX, tags=["exchange-fund-roster"])

    def run(method, request):
        try:
            q = request.query_params
            require(
                all(
                    k in FIELDS and len(q.getlist(k)) == 1 and (q[k] or k == "search")
                    for k in q
                ),
                "fund_roster_parameters",
            )
            params = dict(q)
            for key in ("market", "offset", "limit"):
                if key in params:
                    params[key] = int(params[key])
            for key in ("version", "index_snapshot_id"):
                require(len(params.get(key, "")) <= 160, "fund_roster_parameters")
            if "as_of" in params:
                params["as_of"] = datetime.fromisoformat(params["as_of"])
            if read_session is None:
                raise FundReadUnavailable("fund_roster_runtime_not_assembled")
            with read_session() as reader:
                return getattr(reader, method)(**params)
        except FundReadUnavailable as error:
            classification, status = error.classification, 503
        except ContractError as error:
            classification, status = error.args[0], 400
        except TypeError, ValueError:
            classification, status = "fund_roster_parameters", 400
        except Exception:
            classification, status = "fund_roster_read_unavailable", 503
        return JSONResponse(
            dict(classification=classification, provider_requests=0), status
        )

    @router.get("/query")
    def query(request: Request):
        return run("query", request)

    @router.get("/filters")
    def filters(request: Request):
        return run("filters", request)

    @router.get("/help")
    def help():
        return HELP

    return router
