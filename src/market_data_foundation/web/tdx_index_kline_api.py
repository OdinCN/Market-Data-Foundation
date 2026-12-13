"""HTTP reads of the retained native day and week index bars."""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.index_kline import (
    FIRST,
    LAST,
    SHANGHAI,
    SID,
    monday,
    public_row,
)
from market_data_foundation.historical.index_kline_contract import INSTRUMENTS, PREFIX
from market_data_foundation.historical.index_kline_store import VISIBLE
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)
from market_data_foundation.historical.index_roster_contract import PREFIX as ROSTER

DAILY = "/api/r5/tdx/index/daily"
WEEKLY = "/api/r5/tdx/index/weekly"
PINS = {"period", "catalog_snapshot_id", "as_of", "coverage_snapshot_id"}
QUERY = PINS | {
    "official_id",
    "start",
    "end",
    "date",
    "limit",
    "offset",
    "local_only",
    "mode",
    "weekly_source",
}
LEGACY_PINS = {"as_of", "version", "coverage_snapshot_id"}
ROSTER_QUOTE = {
    "security_id",
    "period",
    "snapshot_id",
    "coverage_snapshot_id",
    "as_of",
    "offset",
    "limit",
}
LEGACY_QUERY = LEGACY_PINS | {
    "period",
    "market",
    "quote_market",
    "quote_category",
    "quote_channel",
    "instrument",
    "security_id",
    "security_type",
    "start",
    "end",
    "day",
    "snapshot_id",
    "order",
    "offset",
    "limit",
    "local_only",
    "basis",
    "latest",
    "request_id",
    # The prior unified adapter accepted these without using them.
    "missing_offset",
    "missing_limit",
    "directory_versions",
}
LOCAL_FLAGS = {"true", "false", "0", "1"}
STANDARD_MARKETS = {"0", "1", "2"}
PRICE_FIELDS = ("open", "high", "low", "close")
LEGACY_UNITS = dict(price="0.001 index point", amount="0.001 CNY", volume="SDK native")
QUALIFICATION = dict(
    market_coverage="LOCAL_PUBLISHED_ROWS_ONLY",
    source_event_time="UNKNOWN",
    returns="NOT_QUALIFIED",
    live="NOT_ADMITTED",
)
DAILY_HELP = dict(
    dataset_id="mdf.market.tdx.index.daily.native",
    revision="r1",
    units=LEGACY_UNITS,
    qualification=QUALIFICATION,
    endpoints={k: DAILY + "/" + k for k in ("query", "help", "status", "quote-routes")},
    unified_query=PREFIX + "/query",
    modern_weekly_source=(
        "单指数 auto（默认日 K 合成，缺日可读留存原生）或 native（原生留存）"
    ),
    retained_route_query=dict(
        security_id="index:<market>:<code> 或 tdx-ex:<market>:<category>:<code>",
        period="1d/day 或 1w/week，按已发布留存",
        weekly_endpoint=WEEKLY + "/query?security_id=<id>&day=YYYY-MM-DD",
        week="同一自然周内日期对应同一条原生周线",
        version="显式路线固定目录版本；普通 market/instrument 固定行情来源版本",
        as_of="带时区的发布可见截止；分页沿用 as_of、snapshot_id、coverage_snapshot_id",
        units="标准行情原生千分之一点；扩展行情量额按已核实字段返回",
        range="start/end 成对提供，或用单个 day",
    ),
    query_parameters=dict(
        market="0=SZ, 1=SH, 2=BJ；普通 instrument 必须指定市场",
        local_only="兼容 true/false/1/0，所有兼容查询只读留存",
        latest="普通周线无日期时用 latest=true 选择最近留存周",
        version="根据路线模式固定目录版本或行情来源版本",
        request_id="限定已留存行情上的来源运行标识",
        order="asc/desc",
        limit="1..10000",
    ),
    provider_requests=0,
)
WEEKLY_HELP = dict(
    period="1w",
    wire_period=5,
    family="index",
    provider_requests=0,
    query=WEEKLY + "/query",
    instruments=WEEKLY + "/instruments",
    notes=[
        "同周任一日期使用同一原生周线，保留来源日期、周结束日和完成性。",
        "显式路线使用同一目录授权；普通 market/instrument 可固定已发布行情来源版本。",
        "固定分页时沿用 as_of、snapshot_id、coverage_snapshot_id。",
        "latest=true 用于无日期的普通周线查询；所有兼容查询仅使用本地留存。",
    ],
)


def iso_date(value):
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value), "tdx_index_range")
    return date.fromisoformat(value)


def read_pins(params, fields, *, snapshot_key="catalog_snapshot_id"):
    require(
        all(
            key in fields and len(params.getlist(key)) == 1 and params[key]
            for key in params
        ),
        "tdx_index_parameters",
    )
    return dict(
        snapshot_id=params.get(snapshot_key),
        as_of=datetime.fromisoformat(params["as_of"]) if "as_of" in params else None,
        upper=params.get("coverage_snapshot_id"),
    )


def query(service, params):
    pins = read_pins(params, QUERY)
    require("period" in params, "tdx_index_quote_period")
    require(params.get("local_only", "true") in LOCAL_FLAGS, "tdx_index_local_only")
    return service.query(
        period=params["period"],
        mode=params.get("mode", "range"),
        identity=params.get("official_id"),
        start=iso_date(params["start"]) if "start" in params else None,
        end=iso_date(params["end"]) if "end" in params else None,
        day=iso_date(params["date"]) if "date" in params else None,
        limit=int(params.get("limit", "100")),
        offset=int(params.get("offset", "0")),
        weekly_source=params.get("weekly_source", "auto"),
        **pins,
    )


def instruments(service, params):
    pins = read_pins(params, PINS)
    return service.instruments(period=params.get("period", "1d"), **pins)


def legacy_identity(params):
    require(
        not ("market" in params and "quote_market" in params),
        "tdx_index_quote_market_conflict",
    )
    market = params.get("quote_market", params.get("market"))
    sid, code = params.get("security_id"), params.get("instrument")
    channel, category = params.get("quote_channel"), params.get("quote_category")
    if sid is not None:
        require(SID.fullmatch(sid) is not None, "tdx_index_quote_identity_required")
        parts = sid.split(":")
        route = (
            ("standard", parts[1], None, parts[2])
            if len(parts) == 3
            else ("exhq", parts[1], parts[2], parts[3])
        )
        require(
            all(
                v is None or v == expected
                for v, expected in zip(
                    (channel, market, category, code), route, strict=True
                )
            ),
            "tdx_index_quote_identity_mismatch",
        )
    elif code and channel == "exhq":
        require(
            market is not None
            and re.fullmatch(r"[0-9]+", market)
            and category is not None
            and re.fullmatch(r"[0-9]+", category)
            and re.fullmatch(r"[A-Za-z0-9]{1,9}", code),
            "tdx_index_quote_identity_required",
        )
        sid = f"tdx-ex:{int(market)}:{int(category)}:{code}"
    else:
        require(
            channel in {None, "standard"}
            and category is None
            and (market is None or market in STANDARD_MARKETS)
            and (not code or market is not None and re.fullmatch(r"[0-9]{6}", code)),
            "tdx_index_quote_identity_required",
        )
        if code:
            sid = f"index:{market}:{code}"
    exact = "security_id" in params or "quote_channel" in params or market == "2"
    return sid, market, exact


def legacy_dates(params):
    start, end, day = (params.get(k) for k in ("start", "end", "day"))
    require(
        (start is None) == (end is None)
        and (day is None or start in {None, day} and end in {None, day}),
        "tdx_index_range",
    )
    if day is not None:
        start = end = day
    if start is None:
        return None, None
    start, end = iso_date(start), iso_date(end)
    require(FIRST <= start <= end <= LAST, "tdx_index_range")
    return start, end


def legacy_routes(service, selection, sid, market, exact):
    if sid:
        routes = service.admitted_identity(selection.routes, sid, selection.snapshot)
        if not exact:
            owner = routes[0]["official_id"]
            routes = [r for r in selection.routes if r["official_id"] == owner]
        return routes
    if market is not None:
        return [
            r
            for r in selection.routes
            if r["security_id"].startswith(f"index:{market}:")
        ]
    return selection.routes


def legacy_row(row, period, exact):
    row = public_row(row)
    row["trading_day"] = row["date"]
    row["received_at"] = row["observed_at"]
    row["prices"] = {k: str(row[k]) for k in PRICE_FIELDS}
    row["volume_lots"] = row["volume"]
    row["amount_yuan"] = str(row["amount"]) if row["amount"] is not None else None
    if period == "1w":
        row["source_trading_day"] = row["source_date"]
        row["is_final"] = row["is_complete"]
    # The exact-route view keeps normalized values and adds SDK field aliases.
    # The old market/code view uses SDK integers for its lowercase fields.
    if row["security_id"].startswith("index:"):
        native = {k: int(Decimal(v) * 1000) for k, v in row["prices"].items()}
        amount = (
            int(Decimal(row["amount"]) * 1000) if row["amount"] is not None else None
        )
        if exact:
            row.update({k.title(): v for k, v in native.items()})
            row.update(Amount=amount, Volume=row["volume"])
        else:
            _, market, instrument = row["security_id"].split(":")
            row.update(
                **native,
                amount=amount,
                market=int(market),
                instrument=instrument,
                security_type="index",
                close_points=row["prices"]["close"],
                volume_native=row["volume"],
            )
    return row


def legacy_query(service, params, *, default_period="1d", roster=False):
    if roster:
        require(
            all(
                key in ROSTER_QUOTE and len(params.getlist(key)) == 1 for key in params
            ),
            "tdx_index_quote_parameters",
        )
        require(
            params.get("security_id") and params.get("period"),
            "tdx_index_quote_identity_required",
        )
    pins = read_pins(params, LEGACY_QUERY, snapshot_key="snapshot_id")
    require(
        params.get("security_type", "index") == "index"
        and params.get("basis", "native") == "native",
        "tdx_index_identity_not_admitted",
    )
    require(params.get("local_only", "false") in LOCAL_FLAGS, "tdx_index_local_only")
    period = params.get("period", default_period)
    period = {"week": "1w", "day": "1d"}.get(period, period)
    require(period in {"1d", "1w"}, "tdx_index_quote_period")
    require(default_period != "1w" or period == "1w", "tdx_weekly_period")
    sid, market, exact = legacy_identity(params)
    start, end = legacy_dates(params)
    latest = params.get("latest", "false")
    require(latest in {"true", "false"}, "tdx_weekly_latest")
    order = params.get("order", "desc")
    require(order in {"asc", "desc"}, "tdx_index_order")
    offset, limit = int(params.get("offset", "0")), int(params.get("limit", "100"))
    require(0 <= offset <= 2147483647 and 1 <= limit <= 10000, "tdx_index_page")

    version = params.get("version")
    if exact and not pins["snapshot_id"]:
        pins["snapshot_id"] = version
    selection = service.selection(period, None, **pins)
    routes = legacy_routes(service, selection, sid, market, exact)
    filters = dict(
        selection.read_filters(),
        official_ids=[r["official_id"] for r in routes],
        security_ids=[r["security_id"] for r in routes],
        period=period,
        start=monday(start) if period == "1w" and start else start,
        end=monday(end) if period == "1w" and end else end,
        latest=start is None and not exact and (period == "1d" or latest == "true"),
        exact_sid=exact,
        source_version=None if exact else version,
        source_run=params.get("request_id"),
        offset=offset,
        limit=limit,
    )
    selection_pins = selection.pins()
    if roster:
        # The old quote path used a coverage bound only when the client pinned it.
        filters.update(
            upper=pins["upper"], exclude_read_through=pins["upper"] is not None
        )
        selection_pins.pop("coverage_snapshot_id")
    range_with_identity = sid is not None and start is not None
    page = service.store.read(
        service.conn, filters, slots=range_with_identity, order=order
    )
    coverage = (
        service.range_coverage(period, start, end, selection.cutoff, page)
        if range_with_identity
        else dict(
            coverage_status="complete" if page.total else "empty",
            coverage_reason=None,
            coverage_start=page.first,
            coverage_end=page.last,
            missing_windows=[],
        )
    )
    rows = [legacy_row(r, period, exact) for r in page.rows]
    result = dict(
        **selection_pins,
        **coverage,
        rows=rows,
        total=page.total,
        limit=limit,
        offset=offset,
        next_offset=offset + limit if offset + limit < page.total else None,
        period=period,
        provider_requests=0,
        provider_requests_complete=True,
        local_only=True,
        order=order,
        units=rows[0]["units"] if exact and rows else LEGACY_UNITS,
    )
    if sid:
        result["security_id"] = sid
    return result


# Keep inventory bounds on the native source dates, which can differ from the
# aligned slot on a weekly row. Selection and ACTIVE rules are shared with K lines.
_ROUTE_BOUNDS = (
    VISIBLE.format(identity="b.official_id,b.security_id")
    + """
SELECT official_id,security_id,min(source_date) observed_start,
       max(source_date) observed_end
FROM filtered GROUP BY official_id,security_id
"""
)
_ROUTE_NAMES = """
SELECT official_id,security_id,name FROM __SCHEMA__.index_resolved_routes(
    %(snapshot)s,%(cutoff)s,%(upper)s
)
"""
_DIRECTORY_CODES = """
SELECT quote_market market,instrument FROM __SCHEMA__.index_directory_row
WHERE version_identity=%(snapshot)s AND quote_channel='standard'
  AND identity_status IS DISTINCT FROM 'TDX_LOCAL_SERIES'
  AND NOT ('sector_index'=ANY(category_hints))
  AND ((quote_market=1 AND instrument ~ '^(000[0-9]{3}|999999)$')
    OR (quote_market=0 AND instrument ~ '^399[0-9]{3}$'))
"""


def quote_routes(service, params):
    pins = read_pins(params, LEGACY_PINS, snapshot_key="version")
    state = service.selection("1d", None, **pins)
    week = service.selection(
        "1w", None, as_of=state.cutoff, snapshot_id=state.snapshot, upper=state.coverage
    )
    names = (
        {
            (r["official_id"], r["security_id"]): r["name"]
            for r in service.catalog.fetch(
                _ROUTE_NAMES,
                dict(
                    snapshot=state.snapshot, cutoff=state.cutoff, upper=state.coverage
                ),
            )
        }
        if state.official_catalog
        else {}
    )
    owners = {}
    for route in (*state.routes, *week.routes):
        owners.setdefault(route["security_id"], set()).add(route["official_id"])
    routes = {}
    for period, selection in (("1d", state), ("1w", week)):
        rows = service.store.execute(
            service.conn,
            _ROUTE_BOUNDS,
            dict(
                selection.read_filters(),
                period=period,
                start=None,
                end=None,
                latest=False,
            ),
        )
        for row in rows:
            sid = row["security_id"]
            if len(owners[sid]) != 1:
                continue
            route_type, market, *tail = sid.split(":")
            start, end = row["observed_start"], row["observed_end"]
            if start is None or end is None:
                continue
            item = routes.setdefault(
                sid,
                dict(
                    security_id=sid,
                    name=names.get((row["official_id"], sid)),
                    quote_channel="standard" if route_type == "index" else "exhq",
                    quote_market=int(market),
                    quote_category=int(tail[0]) if len(tail) == 2 else None,
                    instrument=tail[-1],
                    periods=[],
                    observed_start=start,
                    observed_end=end,
                ),
            )
            item["periods"].append(period)
            item["observed_start"] = min(item["observed_start"], start)
            item["observed_end"] = max(item["observed_end"], end)
    return dict(
        **state.pins(),
        rows=[routes[sid] for sid in sorted(routes)],
        provider_requests=0,
    )


def weekly_instruments(service, params):
    pins = read_pins(params, {"as_of"})
    state = service.selection("1w", None, **pins)
    held = service.store.instruments(
        service.conn,
        dict(state.read_filters(), period="1w", start=None, end=None, latest=False),
    )
    directory = (
        service.catalog.fetch(_DIRECTORY_CODES, dict(snapshot=state.snapshot))
        if state.snapshot is not None
        else []
    )
    codes = {
        (r["market"], r["instrument"])
        for r in held
        if r["quote_channel"] == "standard" and str(r["market"]) in STANDARD_MARKETS
    }
    codes.update((r["market"], r["instrument"]) for r in directory)
    rows = [
        dict(
            code=("sz", "sh", "bj")[market] + code,
            market=market,
            instrument=code,
            memberships=[],
        )
        for market, code in codes
    ]
    today = state.cutoff.astimezone(SHANGHAI).date()
    start = monday(today)
    days = [start + timedelta(days=i) for i in range(7)]
    sessions = service.calendar(as_of=state.cutoff, start=days[0], end=days[-1])
    end = (
        max((day for day in days if sessions[day]), default=today)
        if all(type(sessions.get(day)) is bool for day in days)
        else today
    )
    return dict(
        **state.pins(),
        rows=sorted(rows, key=lambda r: r["code"]),
        directory_versions={"index-list": state.snapshot} if state.snapshot else {},
        query_defaults=dict(end=end),
        provider_requests=0,
    )


def daily_status(service, params):
    read_pins(params, set())
    inventory = service.instruments(period="1d")
    standard = [row for row in inventory["rows"] if row["quote_channel"] == "standard"]
    today = inventory["as_of"].astimezone(SHANGHAI).date()
    return dict(
        assembled=True,
        query_defaults=dict(
            start=min((row["start"] for row in standard), default=FIRST),
            end=max((row["end"] for row in standard), default=today),
        ),
        collect=False,
        strategy=None,
        provider_requests=0,
        qualification=QUALIFICATION,
        mode="offline_retained_replay",
    )


def kline_router(*, read_session=None):
    router = APIRouter(tags=["tdx-index-kline"])

    def response(document, status=200):
        return JSONResponse(
            jsonable_encoder(document), status, headers={"Cache-Control": "no-store"}
        )

    def run(method, request, *, missing="tdx_index_runtime_not_assembled"):
        try:
            if read_session is None:
                raise IndexRelationalUnavailable(missing)
            with read_session() as reader:
                return response(method(reader, request.query_params))
        except IndexRelationalUnavailable as error:
            classification, status = error.classification, 503
        except ContractError as error:
            classification, status = error.args[0], 400
        except ValueError:
            classification, status = "tdx_index_parameters", 400
        except Exception:
            classification, status = "tdx_index_read_unavailable", 503
        return response(
            dict(classification=classification, provider_requests=0), status
        )

    @router.get(f"{PREFIX}/query")
    def read_query(request: Request):
        return run(query, request)

    @router.get(INSTRUMENTS)
    def read_instruments(request: Request):
        return run(instruments, request)

    @router.get(f"{DAILY}/query")
    def read_daily(request: Request):
        return run(legacy_query, request)

    @router.get(f"{WEEKLY}/query")
    def read_weekly(request: Request):
        return run(partial(legacy_query, default_period="1w"), request)

    @router.get(f"{ROSTER}/quote")
    def read_roster_quote(request: Request):
        return run(
            partial(legacy_query, roster=True),
            request,
            missing="tdx_index_directory_runtime_not_assembled",
        )

    @router.get(f"{DAILY}/quote-routes")
    def read_quote_routes(request: Request):
        return run(quote_routes, request)

    @router.get(f"{WEEKLY}/instruments")
    def read_weekly_instruments(request: Request):
        return run(weekly_instruments, request)

    @router.get(f"{DAILY}/status")
    def read_daily_status(request: Request):
        return run(daily_status, request)

    @router.get(f"{DAILY}/help")
    def daily_help():
        return response(DAILY_HELP)

    @router.get(f"{WEEKLY}/help")
    def weekly_help():
        return response(WEEKLY_HELP)

    return router
