"""HTTP reads of the retained native day and week index bars."""

import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.index_kline_contract import INSTRUMENTS, PREFIX
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)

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
}


def iso_date(value):
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value), "tdx_index_range")
    return date.fromisoformat(value)


def read_pins(params, fields):
    require(
        all(
            key in fields and len(params.getlist(key)) == 1 and params[key]
            for key in params
        ),
        "tdx_index_parameters",
    )
    return dict(
        snapshot_id=params.get("catalog_snapshot_id"),
        as_of=datetime.fromisoformat(params["as_of"]) if "as_of" in params else None,
        upper=params.get("coverage_snapshot_id"),
    )


def query(service, params):
    pins = read_pins(params, QUERY)
    require("period" in params, "tdx_index_quote_period")
    require(
        params.get("local_only", "true") in {"true", "false", "0", "1"},
        "tdx_index_local_only",
    )
    return service.query(
        period=params["period"],
        mode=params.get("mode", "range"),
        identity=params.get("official_id"),
        start=iso_date(params["start"]) if "start" in params else None,
        end=iso_date(params["end"]) if "end" in params else None,
        day=iso_date(params["date"]) if "date" in params else None,
        limit=int(params.get("limit", "100")),
        offset=int(params.get("offset", "0")),
        **pins,
    )


def instruments(service, params):
    pins = read_pins(params, PINS)
    return service.instruments(period=params.get("period", "1d"), **pins)


def kline_router(*, read_session=None):
    router = APIRouter(tags=["tdx-index-kline"])

    def run(method, request):
        try:
            if read_session is None:
                raise IndexRelationalUnavailable("tdx_index_runtime_not_assembled")
            with read_session() as reader:
                return JSONResponse(
                    jsonable_encoder(method(reader, request.query_params)),
                    headers={"Cache-Control": "no-store"},
                )
        except IndexRelationalUnavailable as error:
            classification, status = error.classification, 503
        except ContractError as error:
            classification, status = error.args[0], 400
        except ValueError:
            classification, status = "tdx_index_parameters", 400
        except Exception:
            classification, status = "tdx_index_read_unavailable", 503
        return JSONResponse(
            dict(classification=classification, provider_requests=0),
            status,
            headers={"Cache-Control": "no-store"},
        )

    @router.get(f"{PREFIX}/query")
    def read_query(request: Request):
        return run(query, request)

    @router.get(INSTRUMENTS)
    def read_instruments(request: Request):
        return run(instruments, request)

    return router
