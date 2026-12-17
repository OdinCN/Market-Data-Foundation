"""Publication-bound local TDX board directory GET routes."""

import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_board_roster_contract import (
    CATEGORIES,
    DEFAULT,
    DEFINITION,
    INDUSTRY,
    PREFIX,
    TITLE,
)

QUERY = {
    "category",
    "industry_scope",
    "summary",
    "day",
    "as_of",
    "snapshot_id",
    "search",
    "offset",
    "limit",
}
IDENTITY = QUERY - {"category", "industry_scope", "summary"} | {
    "source_version",
    "archive_sha256",
}
DETAIL = {"sector_id", "snapshot_id", "as_of", "day"}
LIMITATION = "retained_replay_only; live_sector_executor_not_qualified"
HELP = dict(
    title=TITLE,
    dataset_id=DEFINITION.identity,
    revision=DEFINITION.revision,
    categories=list(CATEGORIES),
    industry_scope=list(INDUSTRY),
    endpoints={
        method: PREFIX + "/" + method
        for method in ("query", "detail", "help", "status")
    },
    parameters=dict(
        category="省略选 concept；页面默认 all。",
        industry_scope=f"全部板块、行业板块默认 {DEFAULT}，共五套行业口径。",
        day="分类观测截止日，YYYY-MM-DD。省略为 as_of 对应北京时间日期。",
        as_of="带时区的发布可见截止时间。后续页沿用首查 search_as_of。",
        snapshot_id="后续页和明细使用首查的名录发布标识。",
        search="代码、板块名称、全拼或简拼，先匹配再分页。",
        offset_limit="offset ≥ 0，limit 1–100，默认 100。",
        summary="接受 true 或 false，均返回当前本地板块目录投影。",
        detail="使用 sector_id、snapshot_id，沿用列表截止时间与观测日期。",
    ),
    notes=[
        "按发布时间和分类观测日期选取本地名录，不访问上游。",
        "未有可见发布返回 CATEGORY_UNAVAILABLE；有发布但搜索未命中返回 NO_MATCH。",
        "统计指数在本查询中提供名录身份及证据；行情与统计指标查询独立。",
        "分类归属是板块名录视图证据，不是成分证券列表。",
    ],
    provider_requests=0,
)


def response(document, status=200):
    return JSONResponse(
        jsonable_encoder(document), status, headers={"Cache-Control": "no-store"}
    )


def parameters(request, method):
    query = request.query_params
    fields = {
        "query": QUERY,
        "detail": DETAIL,
        "identity": IDENTITY,
        "members": IDENTITY | {"market", "code"},
    }.get(method, ())
    require(
        all(
            k in fields and len(query.getlist(k)) == 1 and (query[k] or k == "search")
            for k in query
        ),
        "sector_query_parameters",
    )
    values = dict(query)
    if method in {"identity", "members"}:
        require("source_version" in values, "sector_source_version")
        require(len(values.get("search", "")) <= 128, "sector_search")
        if "archive_sha256" in values:
            require(
                re.fullmatch(r"[0-9a-f]{64}", values["archive_sha256"]),
                "sector_archive_sha256",
            )
    if method == "detail":
        require(
            0 < len(values.get("sector_id", "")) <= 180 and "snapshot_id" in values,
            "sector_detail_parameters",
        )
    if method == "query":
        values.setdefault("category", "concept")
        require(values["category"] in CATEGORIES, "sector_category")
        require(values.pop("summary", "false") in {"true", "false"}, "sector_summary")
        require(
            values.get("industry_scope", DEFAULT) in INDUSTRY,
            "tdx_board_industry_scope",
        )
        require(len(values.get("search", "")) <= 128, "sector_search")
    if "snapshot_id" in values:
        require(
            re.fullmatch(r"[A-Za-z0-9:_.@-]{1,180}", values["snapshot_id"]),
            "sector_snapshot_id",
        )
    for key in ("offset", "limit"):
        if key in values:
            require(re.fullmatch(r"[0-9]{1,10}", values[key]), "sector_pagination")
            values[key] = int(values[key])
    require(
        0 <= values.get("offset", 0) <= 2147483647
        and 1 <= values.get("limit", 100) <= 100,
        "sector_pagination",
    )
    if "day" in values:
        require(
            re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values["day"]),
            "sector_date_format",
        )
        values["day"] = date.fromisoformat(values["day"])
    if "as_of" in values:
        require(len(values["as_of"]) <= 40, "sector_cutoff")
        cutoff = datetime.fromisoformat(values["as_of"])
        require(cutoff.utcoffset() is not None, "sector_cutoff")
        values["as_of"] = cutoff
    return values


def board_roster_router(*, read_session=None, identity_directory=None):
    router = APIRouter(prefix=PREFIX, tags=["tdx-board-roster-local"])

    def read(request, method):
        try:
            values = parameters(request, method)
            if method in {"identity", "members"}:
                if identity_directory is None:
                    return response(
                        {
                            "classification": "sector_identity_not_assembled",
                            "provider_requests": 0,
                        },
                        503,
                    )
                from market_data_foundation.historical.tdx_board_identity_read import (
                    read_board_identity,
                )
                from market_data_foundation.historical.tdx_board_members import (
                    read_board_members,
                )

                lookup = (
                    read_board_members if method == "members" else read_board_identity
                )
                result = lookup(identity_directory, read_session=read_session, **values)
            elif read_session is None:
                return response(
                    {
                        "classification": "tdx_board_reader_not_assembled",
                        "provider_requests": 0,
                    },
                    503,
                )
            else:
                with read_session() as reader:
                    result = getattr(reader, method)(**values)
            return response({**result, "title": TITLE, "provider_requests": 0})
        except ContractError as error:
            classification, status = error.args[0], 400
        except ValueError:
            classification, status = "sector_query_parameters", 400
        except Exception:
            classification, status = "tdx_board_read_unavailable", 503
        return response(
            {"classification": classification, "provider_requests": 0}, status
        )

    @router.get("/query")
    def query(request: Request):
        return read(request, "query")

    @router.get("/identity")
    def identity(request: Request):
        return read(request, "identity")

    @router.get("/members")
    def members(request: Request):
        return read(request, "members")

    @router.get("/detail")
    def detail(request: Request):
        return read(request, "detail")

    @router.get("/help")
    def help():
        if identity_directory is None:
            return response(HELP)
        return response(
            {
                **HELP,
                "endpoints": {
                    **HELP["endpoints"],
                    "identity": PREFIX + "/identity",
                    "members": PREFIX + "/members",
                },
                "parameters": {
                    **HELP["parameters"],
                    "members": (
                        "按 identity 的 source_version 和可见时点核同包成分。"
                        "search 默认且仅覆盖概念 880524 含可转债。"
                        "反查同时传 market（0 深、1 沪、2 北）和六位 code。"
                        "仅为观察记录，不推断生效日或权重。"
                    ),
                    "identity": (
                        "source_version 必填，使用原始采集号而非发布号。"
                        "search 精确核对简称、全称或代码；省略查全名录。"
                        "可用 snapshot_id 和 archive_sha256 核对同版。"
                    ),
                },
            }
        )

    @router.get("/status")
    def status(request: Request):
        return read(request, "status")

    @router.get("/jobs")
    def jobs():
        return dict(jobs=[], collect=False, limitation=LIMITATION)

    @router.get("/strategy")
    def strategy():
        return dict(exists=False, enabled=False, strategy=None, limitation=LIMITATION)

    return router
