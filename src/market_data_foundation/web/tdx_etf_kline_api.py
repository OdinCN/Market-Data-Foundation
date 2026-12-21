"""ETF native K-line reads with optional bounded weekly source access."""

import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.etf_kline import EtfReadUnavailable
from market_data_foundation.historical.etf_kline_contract import PREFIX, TITLE, WEEKLY
from market_data_foundation.historical.etf_weekly_readthrough import (
    plan_etf_weekly_readthrough,
)
from market_data_foundation.historical.fund_roster import FundReadUnavailable
from market_data_foundation.historical.tdx_stock_weekly import legacy_weekly_result
from market_data_foundation.web.fund_roster_api import etf_status
from market_data_foundation.web.tdx_stock_weekly_api import (
    WEEKLY_VALIDATION_RESPONSE,
    validate_legacy_weekly,
)

QUERY = {
    "period",
    "market",
    "instrument",
    "security_type",
    "start",
    "end",
    "day",
    "as_of",
    "version",
    "catalog_version",
    "offset",
    "limit",
    "search",
    "order",
    "basis",
    "latest",
    "local_only",
    "missing_offset",
    "missing_limit",
}
PICKER = {"period", "as_of", "catalog_version", "version", "search", "offset", "limit"}
HELP = dict(
    title=TITLE,
    dataset_id="mdf.market.tdx.etf.daily.native",
    revision="r1",
    endpoints=dict(
        query=PREFIX + "/query",
        instruments=PREFIX + "/instruments",
        help=PREFIX + "/help",
        weekly_compatibility=WEEKLY + "/query",
    ),
    query_parameters=dict(
        period="1d/day（默认日 K）；1w/week（周 K）",
        weekly_source="单标默认 auto，从可见日线合成；native 读取原生留存。",
        market="0=深市，1=沪市；instrument 必须同时带 market",
        instrument="六位 ETF 代码；省略时为本地行情横截面，不证明历史全市场成员",
        start_end=(
            "日 K 起止日期成对，周 K 可单侧；周内日期定位相同原生周；"
            "省略时日 K 取最近留存日，周 K 取所选发布全部周"
        ),
        latest="兼容 false；ETF 的 latest=true 在现役协议亦不准入",
        day="兼容周 K 的单周日期别名；不能与不同的 start/end 并用",
        as_of="带时区的本地发布截止；翻页必须固定响应 as_of",
        version="日 K 可限定单个发布，默认跨发布逐行保留版本；周 K 固定响应所选发布",
        catalog_version="同一截止的 ETF 名录发布；翻页固定；none 表示未有名录发布",
        order="asc/desc；同日市场、代码升序，排序后分页",
        offset_limit="offset>=0；日 K limit=1..10000，周 K=1..1000；页面每页50",
        search="在同截止名录名称与代码中匹配；无历史名称时仅代码，不回填较新名称",
        local_only=(
            "默认 true，读取本地。已装配的服务接受 false/0，"
            "对单个 ETF 的近期有界周线补缺。"
            "显式截止、版本、横截面和续页走本地。"
        ),
        basis="只接受 native；security_type 只接受 etf",
        missing_offset_limit=(
            "兼容缺口分页；没有执行计划证据时 assessed=false，不伪造缺口总数"
        ),
    ),
    boundaries=[
        "旧 weekly/query 保留 coverage=null、空执行字段和缺口分页；"
        "有证据的原生上下文、逐日对账、原包哈希与原接收字符串原样返回。"
        "参数错误沿用400，不改为422。",
        "周线补缺须显式请求及服务准入，只读源响应，临时行不发布。",
        "旧行补充字段仅取同版本同原生值及接收身份的正式留存；缺失或不可读则省略。"
        "执行范围未装配，不推断。",
        "返回 HTTP 状态、原始响应；页面显示耗时与北京时间完成。",
        "价格及成交额千分之一元、成交量手仅在关系单位证据匹配时转换。",
        "周 K 为原生发布，绝不以日线重算；保留未收周、来源日期、首次可用和发布时点。",
        "日历为同一 as_of 的已发布安排；unknown_days 与未收时段独立展示。",
        "本地空结果表示无符合条件的留存，实际补取及缺口以响应为准。",
        "request_id、directory_versions 等执行/计划语义未移植，明确拒绝。",
        "关系函数无行时不能证明一个空发布的版本身份，显式钉该版本返回400。",
    ],
    provider_requests=0,
)


def etf_kline_router(
    *,
    read_session=None,
    weekly_readthrough=None,
    strategy_path=None,
    continuation_pins=False,
):
    router = APIRouter(tags=["tdx-etf-native-local"])

    @router.get(PREFIX + "/status")
    def status():
        return etf_status(
            read_session, strategy_path("etf-daily") if strategy_path else None
        )

    def run(method, request, default_period):
        legacy = default_period == "1w" and method == "query"
        try:
            q = request.query_params
            if legacy:
                validate_legacy_weekly(q, "etf", QUERY)
            require(
                all(
                    k
                    in (
                        PICKER
                        if method == "instruments"
                        else QUERY
                        if legacy
                        else QUERY | {"weekly_source"}
                    )
                    and len(q.getlist(k)) == 1
                    and (q[k] or k == "search")
                    for k in q
                ),
                "tdx_etf_parameters",
            )
            params = {"period": default_period, **dict(q)}
            if default_period == "1w":
                require(params["period"] in ("1w", "week"), "tdx_etf_period")
            for key in ("market", "offset", "limit", "missing_offset", "missing_limit"):
                if key in params:
                    require(
                        re.fullmatch(r"[0-9]{1,10}", params[key]), "tdx_etf_parameters"
                    )
                    params[key] = int(params[key])
            for key in ("start", "end", "day"):
                if key in params:
                    require(
                        re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", params[key]),
                        "tdx_etf_range",
                    )
                    params[key] = date.fromisoformat(params[key])
            if "as_of" in params:
                params["as_of"] = datetime.fromisoformat(params["as_of"])
            if read_session is None:
                raise EtfReadUnavailable("tdx_etf_reader_not_assembled")
            plan = None
            with read_session() as reader:
                result = getattr(reader, method)(
                    **params, **({"include_retained_evidence": True} if legacy else {})
                )
                if weekly_readthrough is not None and method == "query":
                    plan = plan_etf_weekly_readthrough(reader, result, params)
            if plan is not None:
                result = weekly_readthrough.fill(result, plan)
            if legacy:
                pins = (
                    {"catalog_version": result["catalog_version"]}
                    if continuation_pins
                    else {}
                )
                result = {**legacy_weekly_result(result, params), **pins}
            return JSONResponse(
                jsonable_encoder(result), headers={"Cache-Control": "no-store"}
            )
        except (EtfReadUnavailable, FundReadUnavailable) as error:
            classification, status = error.classification, 503
        except ContractError as error:
            classification, status = error.args[0], 400
        except TypeError, ValueError:
            classification, status = (
                "tdx_invalid_parameter" if legacy else "tdx_etf_parameters",
                400,
            )
        except Exception:
            classification, status = "tdx_etf_read_unavailable", 503
        return JSONResponse(
            dict(
                classification=classification,
                provider_requests=0,
                **({"status": "NOT_AVAILABLE"} if legacy else {}),
            ),
            status,
            headers={"Cache-Control": "no-store"},
        )

    for prefix, period in ((PREFIX, "1d"), (WEEKLY, "1w")):

        def register(prefix, period):
            responses = {422: WEEKLY_VALIDATION_RESPONSE} if period == "1w" else {}

            @router.get(prefix + "/query", responses=responses)
            def query(request: Request):
                return run("query", request, period)

            @router.get(prefix + "/instruments", responses=responses)
            def instruments(request: Request):
                return run("instruments", request, period)

            @router.get(prefix + "/help", responses=responses)
            def help():
                return {**HELP, "readthrough_enabled": weekly_readthrough is not None}

        register(prefix, period)
    return router
