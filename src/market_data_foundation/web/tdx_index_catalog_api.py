"""HTTP access to retained official index directory publications."""

from contextlib import nullcontext
from datetime import datetime
from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)
from market_data_foundation.historical.index_roster_contract import (
    PREFIX,
    QUALIFICATION,
)

_PIN = {"as_of", "snapshot_id", "coverage_snapshot_id"}
_LEGACY_QUERY_PARAMETERS = _PIN | {"search", "offset", "limit"}
_FILTERS = {
    "view",
    "series",
    "index_category",
    "compiler",
    "search",
    "coverage_period",
    "coverage_status",
    "projection",
    *_PIN,
}

HELP = {
    "endpoints": {name: f"{PREFIX}/{name}" for name in ("metadata", "query", "picker")},
    "parameters": {
        "view": "official_series",
        "series": "all, sse, szse, bse, csi, cni",
        "index_category": "原始分类，unclassified 表示来源未分类",
        "compiler": "主编制或共同编制机构的准确名称",
        "search": "官方代码、名称、全拼、简拼或有证行情路由",
        "as_of": "带时区的 ISO 8601 可用截止",
        "snapshot_id": "锁定首次结果中的名录发布",
        "coverage_snapshot_id": "锁定首次结果的覆盖证据；none 明确不使用覆盖批次",
        "projection": "full 返回原有成员证据；summary 返回列表字段",
        "coverage_period": "选择 1d 或 1w 的留存覆盖证据",
        "coverage_status": "按留存覆盖状态筛选",
        "offset": "从零起算的服务端偏移",
        "limit": "query 每页 1 至 100，picker 每页 1 至 20",
    },
    "coverage": "留存覆盖证据独立于 K 线端点或实时库存。",
    "provider_requests": 0,
}


def _read_filters(q, fields):
    require(
        all(k in fields and len(q.getlist(k)) == 1 for k in q),
        "tdx_index_directory_parameters",
    )
    require(
        all(q[k] or k == "search" for k in q),
        "tdx_index_directory_parameters",
    )
    params = dict(q)
    for key in ("offset", "limit"):
        if key in params:
            params[key] = int(params[key])
    require(
        all(
            len(params.get(k, "")) <= 160
            for k in ("security_id", "snapshot_id", "coverage_snapshot_id")
        ),
        "tdx_index_directory_parameters",
    )
    if "as_of" in params:
        params["as_of"] = datetime.fromisoformat(params["as_of"])
    return params


def catalog_router(reader=None, *, read_session=None, strategy_path=None):
    router = APIRouter(prefix=PREFIX, tags=["tdx-index-roster"])
    if read_session is None and reader is not None:
        read_session = partial(nullcontext, reader)

    def run(method, request, fields):
        try:
            params = _read_filters(request.query_params, fields)
            if method == "query" and _LEGACY_QUERY_PARAMETERS.issuperset(params):
                params["legacy_wire"] = True
            if read_session is None:
                raise IndexRelationalUnavailable(
                    "tdx_index_directory_runtime_not_assembled"
                )
            with read_session() as bound:
                return getattr(bound, method)(**params)
        except IndexRelationalUnavailable as error:
            classification, status = error.classification, 503
        except ContractError as error:
            classification, status = error.args[0], 400
        except ValueError:
            classification, status = "tdx_index_directory_parameters", 400
        except Exception:
            classification, status = "tdx_index_directory_read_unavailable", 503
        return JSONResponse(
            dict(classification=classification, provider_requests=0), status
        )

    @router.get("/metadata")
    def metadata(request: Request):
        return run("metadata", request, _FILTERS)

    @router.get("/query")
    def query(request: Request):
        return run("query", request, _FILTERS | {"offset", "limit", "official_id"})

    @router.get("/picker")
    def picker(request: Request):
        return run(
            "picker",
            request,
            _PIN | {"search", "official_id", "security_id", "offset", "limit"},
        )

    @router.get("/status")
    def status():
        return dict(
            assembled=read_session is not None,
            collect=False,
            strategy=strategy_path("index-list") if strategy_path else None,
            provider_requests=0,
            qualification=QUALIFICATION,
        )

    @router.get("/help")
    def help():
        return HELP

    return router
