from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.historical.etf_kline import EtfKline
from market_data_foundation.historical.tdx_board_kline import BoardKline
from market_data_foundation.historical.tdx_derived_weekly_query import derived_weeks
from market_data_foundation.web.tdx_board_kline_api import board_kline_router
from market_data_foundation.web.tdx_etf_kline_api import etf_kline_router

MONDAY = date(2026, 11, 16)
THROUGH = MONDAY + timedelta(days=4)
AFTER_CLOSE = datetime(2026, 11, 20, 8, tzinfo=UTC)
WEDNESDAY_CLOSE = datetime(2026, 11, 18, 7, tzinfo=UTC)
ETF = "510300"
BOARD = "tdx:board:sh:880302"


def calendar(start, end):
    return {
        start + timedelta(days=i): (start + timedelta(days=i)).weekday() < 5
        for i in range((end - start).days + 1)
    }


def days():
    return [
        dict(
            trading_day=MONDAY + timedelta(days=i),
            available_at=datetime(2026, 11, 16 + i, 7, tzinfo=UTC),
            version_identity=f"daily-{i}",
            open_native=1000 + i,
            high_native=1004 + i,
            low_native=998 + i,
            close_native=1001 + i,
            volume_native=0 if i == 0 else 1,
            amount_native=None if i == 0 else 100,
        )
        for i in range(5)
    ]


def retained(first):
    return dict(
        days()[0],
        trading_day=first + timedelta(days=4),
        week_start=first,
        week_end=first + timedelta(days=4),
        source_native_day=first + timedelta(days=4),
        first_available_at=datetime(2026, 11, 13, 10, tzinfo=UTC),
        is_final=True,
    )


def test_local_aggregation_preserves_point_in_time_and_unknown_quantity():
    rows = [dict(row, open_native=Decimal(row["open_native"])) for row in days()]
    fits = calendar(MONDAY, MONDAY + timedelta(days=6))
    finished = derived_weeks(rows, fits, AFTER_CLOSE)[0]
    current = derived_weeks(rows, fits, WEDNESDAY_CLOSE)[0]
    assert finished["open"] == 1000 and finished["high"] == 1008
    assert finished["volume"] == 4 and finished["amount"] is None
    assert finished["is_complete"] and finished["input_versions"][-1] == "daily-4"
    assert current["is_complete"] is False and current["close"] == 1003
    assert current["source_trading_day"] == date(2026, 11, 18)
    assert current["input_versions"] == ["daily-0", "daily-1", "daily-2"]
    fits.pop(MONDAY + timedelta(days=6))
    assert not derived_weeks(rows, fits, AFTER_CLOSE)


def etf_fields(row):
    return dict(
        row,
        market=1,
        instrument=ETF,
        native_price_unit="0.001 CNY",
        native_volume_unit="lot",
        native_amount_unit="0.001 CNY",
    )


class EtfStore:
    daily_derivation_enabled = True  # Explicit simulated qualified binding.

    def catalog(self, cutoff, fixed):
        return fixed or "directory"

    def schedule(self, *args):
        return None

    def weekly_daily_inputs(self, params, start, end):
        assert params["cutoff"] == AFTER_CLOSE
        return [etf_fields(row) for row in days()], calendar(start, end)

    def page(self, *, cutoff, start, end, offset, limit, **unused):
        rows = [
            etf_fields(retained(MONDAY - timedelta(days=7))),
        ]
        return dict(rows=rows[offset : offset + limit], total=len(rows), version="raw")


def board_fields(row):
    row = dict(
        row,
        sector_id=BOARD,
        quote_code="sh880302",
        category="industry",
        categories=["industry"],
        name="测试板块",
        native_price_unit="0.001 index point",
        native_volume_unit="lot",
        native_amount_unit="0.001 CNY",
    )
    row["snapshot_id"] = row["version_identity"]
    return row


class BoardStore:
    daily_derivation_enabled = True  # Explicit simulated qualified binding.

    def catalog(self, cutoff, day, fixed):
        return fixed or "directory"

    def is_statistics(self, params):
        return False

    def selected_version(self, params, fixed):
        return fixed

    def weekly_daily_inputs(self, params, start, end):
        assert params["cutoff"] == AFTER_CLOSE
        return [board_fields(row) for row in days()], calendar(start, end)

    def bars(self, params, *, start, end, offset, limit, order):
        rows = [board_fields(retained(MONDAY - timedelta(days=7)))]
        return dict(rows=rows[offset : offset + limit], total=len(rows))


def test_unqualified_etf_and_board_keep_native_without_entering_daily_inputs():
    for store, reader, identity in (
        (EtfStore(), EtfKline, dict(market=1, instrument=ETF)),
        (BoardStore(), BoardKline, dict(sector_id=BOARD)),
    ):
        store.daily_derivation_enabled = False

        def forbidden(*_args, **_kwargs):
            raise AssertionError("unqualified daily projection entered")

        store.weekly_daily_inputs = forbidden
        service = reader(store, lambda: AFTER_CLOSE)
        params = dict(
            identity, period="1w", start=MONDAY, end=MONDAY + timedelta(days=4)
        )
        assert service.query(**params) == service.query(
            **params, weekly_source="native"
        )


def test_etf_and_board_modern_weekly_reads_prefer_daily_and_keep_native_route():
    @contextmanager
    def etf_session():
        yield EtfKline(EtfStore(), lambda: AFTER_CLOSE)

    @contextmanager
    def board_session():
        yield BoardKline(BoardStore(), lambda: AFTER_CLOSE)

    app = FastAPI()
    app.include_router(etf_kline_router(read_session=etf_session))
    app.include_router(board_kline_router(read_session=board_session))
    client = TestClient(app)
    for family, identity in [
        ("etf", {"market": 1, "instrument": ETF}),
        ("sector", {"sector_id": BOARD}),
    ]:
        path = f"/api/r5/tdx/{family}/daily/query"
        args = dict(
            identity,
            period="1w",
            start="2026-11-09",
            end="2026-11-20",
            limit=1,
        )
        response = client.get(path, params=args)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["provider_requests"] == 0 and result["local_only"] is True
        assert result["version"] is None and result["next_offset"] == 1
        assert result["source_mode"] == "mixed"
        current = result["rows"][0]
        assert current["week_start"] == MONDAY.isoformat()
        assert current["source_mode"] == current["source"] == "derived_daily"
        assert current["amount"] is None and current["prices"]["open"] == "1"
        older = client.get(path, params=args | {"offset": 1}).json()["rows"][0]
        assert older["source_mode"] == "native_retained"
        assert older["week_start"] == "2026-11-09"
        raw = client.get(path, params=args | {"weekly_source": "native"}).json()
        assert raw["total"] == 1 and raw["rows"][0]["week_start"] == "2026-11-09"
        fixed = client.get(path, params=args | {"version": "raw"}).json()
        assert fixed["total"] == 1 and fixed["version"] == "raw"


def test_modern_weekly_sections_read_ready_projection_and_label_stale_fallback():
    payload = dict(
        open=1000,
        high=1004,
        low=999,
        close=1002,
        volume=7,
        amount=None,
        available_at=AFTER_CLOSE,
        week_start=MONDAY,
        week_end=THROUGH,
        source_trading_day=THROUGH,
        is_complete=True,
        source_mode="derived_daily",
    )
    ready = dict(
        total=1,
        version="derived-version",
        source_cutoff=AFTER_CLOSE,
        published_at=AFTER_CLOSE,
        scope={"catalog_version": "directory"},
    )

    class ProjectedEtf(EtfStore):
        def projected_week(self, week, params):
            assert week == MONDAY and params["offset"] == 0
            return dict(ready, rows=[etf_fields(payload)])

    class StaleBoard(BoardStore):
        def projected_week(self, week, cutoff, catalog, *, offset, limit):
            assert week == MONDAY and cutoff == AFTER_CLOSE
            return None

    @contextmanager
    def etf_session():
        yield EtfKline(ProjectedEtf(), lambda: AFTER_CLOSE)

    @contextmanager
    def board_session():
        yield BoardKline(StaleBoard(), lambda: AFTER_CLOSE)

    app = FastAPI()
    app.include_router(etf_kline_router(read_session=etf_session))
    app.include_router(board_kline_router(read_session=board_session))
    client = TestClient(app)
    args = {"period": "1w", "start": "2026-11-16", "end": "2026-11-20"}
    base = "/api/r5/tdx/"
    etf_path, board_path = [
        base + family + "/daily/query" for family in ("etf", "sector")
    ]
    etf = client.get(etf_path, params=args).json()
    assert etf["projection_state"] == "ready"
    assert etf["version"] is None and etf["projection_version"] == "derived-version"
    assert etf["rows"][0]["prices"]["high"] == "1.004"
    assert etf["provider_requests"] == 0
    board = client.get(board_path, params=args).json()
    assert board["projection_state"] == "missing_or_stale"
    assert board["source_mode"] == "native_retained"
    raw = client.get(etf_path, params=args | {"weekly_source": "native"}).json()
    assert "projection_state" not in raw and raw["version"] == "raw"
