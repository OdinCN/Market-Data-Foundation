"""Ordinary-board weekly HTTP compatibility over the public BoardKline reader."""

import re
from datetime import date, datetime

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_board_kline import CATEGORIES, board_identity
from market_data_foundation.historical.tdx_board_kline_contract import PREFIX, WEEKLY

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
QUERY = COMMON | {
    "start",
    "end",
    "order",
    "market",
    "instrument",
    "security_type",
    "basis",
    "latest",
    "missing_offset",
    "missing_limit",
    "request_id",
    "directory_versions",
}
INSTRUMENTS = COMMON | {"search", "selection"}

HELP = dict(
    period="1w",
    wire_period=5,
    family="sector",
    query=WEEKLY + "/query",
    instruments=WEEKLY + "/instruments",
    main_query=PREFIX + "/query?period=1w",
    jobs=None,
    strategy=None,
    plan=None,
    parameters=dict(
        period="1w（默认）或 week；不接受日线。",
        market_instrument=(
            "market=1、六位 instrument；单代码须同时带 market。"
            "sector_id 可直接指定普通板块。"
        ),
        category="all、industry、concept、style、region；统计板块不准入。",
        start_end="周内日期定位同一周；可单侧提供，均省略时查询所选发布全部留存周。",
        day="单周日期别名，与 start/end 同传时必须同日。",
        as_of="带时区的发布可见截止，续页沿用响应 as_of/search_as_of。",
        version=(
            "固定行情发布；snapshot_id 为别名，两者同传须一致。不可见固定版返回400。"
        ),
        board_version="同一截止的名录版本；续页沿用响应，不用较新名录补历史名称。",
        basis_security_type="只接受 basis=native、security_type=sector、latest=false。",
        offset_limit=(
            "offset>=0；行情 limit=1..1000；选择器 limit=1..100，"
            "支持 search/selection。"
        ),
        missing_offset_limit=(
            "缺口分页保留原字段；无执行范围时 assessed=false，total=0 不代表没有缺口。"
        ),
        local_only="true/1/false/0 均只读留存，无补源能力。",
    ),
    notes=[
        "与主入口共用 BoardKline 和 members_at/weekly_at；不以日线重算周线。",
        "as_of、version/snapshot_id 为 restricted_local；其余查询为 local_only，"
        "provider_requests 恒为0。",
        "保留六位 instrument、sector_id、quote_code、原生整数、原生日、"
        "接收和首次可用时点。",
        "只透传关系已提供的公开证据字段；缺失的逐日核对、原包检查、执行范围均不编造。",
        "coverage/execution_scope/execution_request_id 未装配时为null；"
        "request_id、directory_versions 明确返回400。",
        "选择器 memberships 仅表示所钉名录已核实的归属，不是历史成员全集；"
        "无证据返回空列表。",
        "directory_versions 仅标识本次名录；"
        "query_defaults.end 为本页最近留存周末，无行情时为null。",
        "错误为400（参数/不可见固定版）或503（未装配/读取失败），均返回分类与零来源请求。",
    ],
    provider_requests=0,
)


def weekly_openapi(method):
    """Describe the manually validated wire strings and actual error statuses."""
    fields = (QUERY if method == "query" else INSTRUMENTS) - {
        "request_id",
        "directory_versions",
    }
    enums = dict(
        period=["1w", "week"],
        category=["all", *CATEGORIES],
        market=["0", "1", "2"],
        security_type=["sector"],
        basis=["native"],
        latest=["false"],
        local_only=["true", "false", "0", "1"],
        order=["asc", "desc"],
    )
    parameters = []
    for name in sorted(fields):
        schema = {"type": "string"}
        if name in enums:
            schema["enum"] = enums[name]
        if name in ("start", "end", "day"):
            schema["format"] = "date"
        if name == "as_of":
            schema["format"] = "date-time"
        if name in ("offset", "limit", "missing_offset", "missing_limit"):
            schema["pattern"] = "^[0-9]{1,10}$"
        if name == "instrument":
            schema["pattern"] = "^[0-9]{6}$"
        parameters.append(
            dict(name=name, **{"in": "query"}, required=False, schema=schema)
        )
    error = dict(
        type="object",
        required=["status", "classification", "provider_requests"],
        properties=dict(
            status={"const": "NOT_AVAILABLE"},
            classification={"type": "string"},
            provider_requests={"const": 0},
        ),
        additionalProperties=False,
    )
    row = dict(
        type="object",
        required=["sector_id", "quote_code", "instrument", "market"],
        properties=dict(
            sector_id={"type": "string", "pattern": "^tdx:board:sh:[0-9]{6}$"},
            quote_code={"type": "string", "pattern": "^sh[0-9]{6}$"},
            instrument={"type": "string", "pattern": "^[0-9]{6}$"},
            market={"const": 1},
        ),
    )
    page = dict(
        type="object",
        required=[
            "rows",
            "total",
            "as_of",
            "board_version",
            "version",
            "offset",
            "limit",
            "next_offset",
            "period",
            "local_only",
            "provider_requests",
        ],
        properties=dict(
            rows={"type": "array", "items": row},
            total={"type": "integer", "minimum": 0},
            as_of={"type": "string", "format": "date-time"},
            board_version={"type": "string"},
            version={"type": ["string", "null"]},
            offset={"type": "integer", "minimum": 0},
            limit={"type": "integer", "minimum": 1},
            next_offset={"type": ["integer", "null"]},
            period={"const": "1w"},
            local_only={"const": True},
            provider_requests={"const": 0},
        ),
    )
    if method == "query":
        page["required"].remove("board_version")
        page["properties"].pop("board_version")
        row["required"] = ["instrument", "market"]
        row["properties"].pop("sector_id")
        row["properties"].pop("quote_code")
        page["required"] += [
            "read_mode",
            "coverage",
            "execution_scope",
            "execution_request_id",
            "missing",
        ]
        page["properties"].update(
            read_mode={"enum": ["restricted_local", "local_only"]},
            coverage={"type": "null"},
            execution_scope={"type": "null"},
            execution_request_id={"type": "null"},
            missing={
                "type": "object",
                "required": ["assessed", "rows", "total"],
                "properties": {
                    "assessed": {"const": False},
                    "rows": {"const": []},
                    "total": {"const": 0},
                },
            },
        )
    else:
        page["required"] += ["directory_versions", "query_defaults"]
        row["required"] += ["code", "memberships"]
    return dict(
        parameters=parameters,
        description="Retained ordinary boards only; no provider access. "
        "request_id/directory_versions are unsupported and return 400.",
        responses={
            "200": dict(
                description="Local publication page",
                content={
                    "application/json": {"schema": page},
                },
            ),
            **{
                str(status): dict(
                    description=description,
                    content={
                        "application/json": {"schema": error},
                    },
                )
                for status, description in (
                    (400, "Invalid parameter or unavailable pinned publication"),
                    (503, "Reader not assembled or retained read unavailable"),
                )
            },
        },
    )


def weekly_parameters(request, method):
    q = request.query_params
    fields = QUERY if method == "query" else INSTRUMENTS
    require(
        all(key in fields and len(q.getlist(key)) == 1 for key in q),
        "tdx_weekly_parameters",
    )
    require(
        all(q[key] for key in ("as_of", "version", "request_id") if key in q),
        "tdx_weekly_empty_cutoff_or_identity",
    )
    require(all(q[key] or key == "search" for key in q), "tdx_weekly_parameters")
    require(q.get("period", "1w") in ("1w", "week"), "tdx_weekly_period")
    require(q.get("security_type", "sector") == "sector", "tdx_weekly_security_type")
    require(q.get("basis", "native") == "native", "tdx_weekly_native_basis")
    require(q.get("latest", "false") == "false", "tdx_weekly_latest")
    require(q.get("market", "1") in ("0", "1", "2"), "tdx_weekly_market")
    require(
        "instrument" not in q or re.fullmatch(r"[0-9]{6}", q["instrument"]),
        "tdx_weekly_instrument",
    )
    require(
        "instrument" not in q or "market" in q or "sector_id" in q,
        "tdx_weekly_exchange_required",
    )
    require(
        q.get("local_only", "true") in ("true", "false", "0", "1"),
        "tdx_weekly_local_only",
    )
    require(q.get("category", "all") in ("all", *CATEGORIES), "tdx_weekly_category")
    require(q.get("order", "desc") in ("asc", "desc"), "tdx_weekly_query")
    require(
        not ({"request_id", "directory_versions"} & q.keys()),
        "tdx_weekly_execution_not_assembled",
    )
    values = {"period": "1w", **dict(q)}
    for key in ("offset", "limit", "missing_offset", "missing_limit"):
        if key in values:
            classification = (
                "tdx_weekly_missing_pagination"
                if key.startswith("missing_")
                else "tdx_weekly_pagination"
            )
            require(re.fullmatch(r"[0-9]{1,10}", values[key]), classification)
            values[key] = int(values[key])
    for prefix, maximum in (
        ("", 1000 if method == "query" else 100),
        ("missing_", 1000),
    ):
        require(
            0 <= values.get(prefix + "offset", 0) <= 2147483647
            and 1 <= values.get(prefix + "limit", 100) <= maximum,
            "tdx_weekly_missing_pagination" if prefix else "tdx_weekly_pagination",
        )
    for key in ("start", "end", "day"):
        if key in values:
            require(
                re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[key]),
                "tdx_invalid_parameter",
            )
            values[key] = date.fromisoformat(values[key])
            require(
                date(1990, 1, 1) <= values[key] <= date(2100, 12, 31),
                "tdx_weekly_query_range",
            )
    for key in ("board_version", "snapshot_id", "version"):
        if key in values:
            require(
                re.fullmatch(r"[A-Za-z0-9:_.@-]{1,180}", values[key]),
                "tdx_weekly_parameters",
            )
    if "as_of" in values:
        require(len(values["as_of"]) <= 40, "tdx_invalid_parameter")
        values["as_of"] = datetime.fromisoformat(values["as_of"])
        require(values["as_of"].utcoffset() is not None, "tdx_weekly_as_of_zone")
    if method == "query":
        for key in ("security_type", "basis", "latest"):
            values.pop(key, None)
        if "sector_id" in values:
            identity = board_identity(values["sector_id"])
            require(
                q.get("market", "1") == "1"
                and ("instrument" not in q or identity[-6:] == q["instrument"]),
                "tdx_weekly_sector_identity",
            )
        elif "instrument" in q:
            require(q["market"] == "1", "tdx_weekly_identity_outside_family")
            values["sector_id"] = board_identity(q["instrument"])
        values.pop("instrument", None)
        if "day" in values:
            day = values["day"]
            require(
                all(values.get(k, day) == day for k in ("start", "end")),
                "tdx_weekly_range",
            )
            values.update(start=day, end=day)
        else:
            # Adapt the legacy open interval to the existing paired-range reader.
            # Do not change the main route's default newest-week cross-section.
            values.setdefault("start", date(1990, 1, 1))
            values.setdefault("end", date(2100, 12, 31))
        require(values["start"] <= values["end"], "tdx_weekly_query_range")
    return values


def weekly_read(reader, method, values, *, continuation_pins=False):
    values = dict(values)
    restricted = any(key in values for key in ("as_of", "version", "snapshot_id"))
    market = values.pop("market", "1")
    missing_offset = values.pop("missing_offset", 0)
    missing_limit = values.pop("missing_limit", 100)
    if method == "query":
        result = reader.query(**values, legacy_weekly=True)
        for key in ("category", "search_as_of", "snapshot_id"):
            result.pop(key, None)
        if not continuation_pins:
            result.pop("board_version", None)
        if market != "1":
            result.update(rows=[], total=0, next_offset=None)
        result.update(
            read_mode="restricted_local" if restricted else "local_only",
            coverage=None,
            execution_scope=None,
            execution_request_id=None,
            missing=dict(
                assessed=False,
                rows=[],
                total=0,
                offset=missing_offset,
                limit=missing_limit,
                next_offset=None,
            ),
        )
    else:
        result = reader.instruments(**values)
        for row in result["rows"]:
            row.update(market=1, instrument=row["sector_id"][-6:])
            row.setdefault("memberships", [])
        catalog = result["board_version"]
        result["directory_versions"] = (
            {"sector-list": catalog} if catalog != "none" else {}
        )
        result["query_defaults"] = dict(
            end=max(
                (row["end"] for row in result["rows"] if row.get("end")), default=None
            )
        )
    return result
