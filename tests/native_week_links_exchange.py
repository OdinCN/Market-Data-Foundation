"""ASGI bridge with synthetic inputs, not retained production data."""

import json
import socket
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.historical.tdx_stock_weekly import StockWeekly
from market_data_foundation.web.tdx_daily_api import tdx_router
from market_data_foundation.web.tdx_index_kline_api import kline_router
from market_data_foundation.web.tdx_stock_weekly_api import stock_weekly_router
from tests.test_index_kline_legacy_api import FRI, MON, NOW, SZ, Reader, row
from tests.test_tdx_stock_weekly import native_row

STEP = datetime.fromisoformat("2026-11-28T11:30:00.123457+00:00")
FIRST = STEP - timedelta(hours=1)


class LocalStockStore:
    """Two synthetic releases separated exactly at the second requested cutoff."""

    def __init__(self):
        base = native_row(0, "300999") | {
            "week_start": MON,
            "week_end": FRI,
            "source_trading_day": FRI,
            "trading_day": FRI,
        }
        self.rows = [
            base
            | dict(
                first_available_at=t,
                snapshot_available_at=t,
                open_native=price,
                version_identity=tag,
            )
            for t, price, tag in ((FIRST, 12345, "test-v1"), (STEP, 24567, "test-v2"))
        ]

    def selected(self, cutoff, version, market=None, instrument=None):
        return next(
            (
                item
                for item in reversed(self.rows)
                if item["first_available_at"] <= cutoff
                and version in (None, item["version_identity"])
                and market in (None, item["market"])
                and instrument in (None, item["instrument"])
            ),
            None,
        )

    def version(self, cutoff, version):
        item = self.selected(cutoff, version)
        return item["version_identity"] if item else None

    def bars(self, cutoff, version, market, instrument, start, end, **page):
        item = self.selected(cutoff, version, market, instrument)
        visible = item and (not start or start <= FRI) and (not end or end >= MON)
        return dict(
            rows=[dict(item)] if visible and not page["offset"] else [],
            total=int(bool(visible)),
            version=item["version_identity"] if visible else None,
        )

    def instruments(self, cutoff, version, market, *, search, offset, limit):
        item = self.selected(cutoff, version, market)
        visible = item and (not search or search in "sz300999")
        return dict(
            rows=[dict(market=0, instrument="300999", start=MON, end=FRI)]
            if visible and not offset
            else [],
            version=item["version_identity"] if visible else None,
            total=int(bool(visible)),
        )


def forbidden(*args, **kwargs):
    raise AssertionError("external_io_forbidden")


def main():
    socket.create_connection = forbidden
    socket.socket.bind = socket.socket.connect = socket.socket.listen = forbidden
    psycopg.connect = forbidden
    index = Reader()
    index.store.rows.append(
        row(MON, period="1w", sid=SZ, official="series:szse:399001", available=STEP)
    )
    stock = StockWeekly(LocalStockStore(), lambda: NOW)

    def stock_session():
        return nullcontext(stock)

    app = FastAPI()
    app.include_router(kline_router(read_session=lambda: nullcontext(index)))
    app.include_router(tdx_router(None, stock_weekly_read_session=stock_session))
    app.include_router(stock_weekly_router(read_session=stock_session))
    with TestClient(app) as client:
        for line in sys.stdin:
            request = json.loads(line)
            assert request["method"] == "GET"
            response = client.get(request["path"])
            print(json.dumps(dict(status=response.status_code, body=response.json())))


if __name__ == "__main__":
    main()
