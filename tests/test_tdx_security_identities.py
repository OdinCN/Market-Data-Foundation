"""Offline checks of a dated, retained roster comparison, including its GET."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_security_identities import identities
from market_data_foundation.web.tdx_roster_api import roster_router

DAY = date(2026, 5, 8)
AT = datetime(2026, 5, 8, 5, tzinfo=UTC)
PATH = "/api/r5/tdx/roster/identities"


def _raw(tmp_path, lists):
    root = tmp_path / "raw" / "published"
    root.mkdir(parents=True)
    steps = []
    for market, rows in enumerate(lists):
        evidence = []

        def add(op, count, start=0, items=None):
            ref = f"{market * 100 + len(evidence):032x}"
            req = dict(
                id=ref,
                operation=op,
                market=market,
                start=start,
                count=1000 if op == "GetCode" else 0,
            )
            raw = json.dumps(
                dict(
                    request=req,
                    classification="retained_raw",
                    received_at=AT.isoformat(),
                    source_projection=dict(Count=count, List=items),
                )
            ).encode()
            path = root / f"{ref}.json"
            path.write_bytes(raw)
            evidence.append(dict(path=str(path), sha256=sha256(raw).hexdigest()))

        items = [dict(Code=code, Name=name) for code, name in rows]
        if market == 2:
            add("GetBJDirectory", len(items), items=items)
        else:
            add("GetCount", len(items))
            for start in range(0, len(items) + 1, 1000):
                page = items[start : start + 1000]
                add("GetCode", len(page), start, page)
        steps.append(
            dict(
                market=market,
                state="COMPLETE",
                offset=len(items),
                count=len(items) if market < 2 else None,
                evidence=evidence,
            )
        )
    return dict(
        snapshot_id="directory",
        observed_at=AT,
        available_at=AT,
        members=[],
        details=dict(
            markets=steps,
            producer=dict(
                request_id="published",
                source_binding="mdf.binding.tdx-v100.stock.roster",
            ),
        ),
    )


def _stock(market, code, name, **facts):
    return dict(
        market=market,
        instrument=code,
        name=name,
        evidence={
            "listing_date": "2025-01-01",
            "valid_through": DAY.isoformat(),
            **facts,
        },
    )


def _snapshot(tmp_path, *, sz=None):
    directory = _raw(
        tmp_path,
        [
            sz
            if sz is not None
            else [("000001", "深一"), ("160002", "基金"), ("150001", "混合")],
            [
                ("000001", "沪指"),
                ("880001", "板块"),
                ("600001", "旧"),
                ("100003", "债券"),
            ],
            [("920001", "北一")],
        ],
    )
    published = dict(
        snapshot_id="stocks",
        observed_at=AT,
        available_at=AT,
        details=dict(
            markets=directory["details"]["markets"],
            valid_through=DAY.isoformat(),
            roster_kind="exchange_lifecycle",
        ),
        members=[
            _stock(0, "000001", "深一"),
            _stock(1, "600002", "股票"),
            _stock(1, "600001", "旧", delist_date=DAY.isoformat()),
            _stock(2, "920001", "未核", listing_date=None),
        ],
    )

    def universe(*, day, as_of, prefer_directory=False):
        if day == DAY and as_of >= AT:
            return directory if prefer_directory else published

    def changes(day, cutoff, market):
        assert day == DAY and cutoff >= AT and market is None
        return {
            (0, "000001"): [
                dict(
                    effective_date=d,
                    old_name="原",
                    new_name="深一",
                    raw_sha256="ab" * 32,
                )
                for d in (DAY, DAY + timedelta(days=1), date(2024, 12, 31))
            ]
        }

    runtime = SimpleNamespace(
        store=SimpleNamespace(universe=universe, name_changes=changes),
        options=SimpleNamespace(directory=tmp_path, allow_read=True),
    )
    return runtime, directory


def _funds(cutoff, fixed):
    if cutoff < AT:
        return None, [], "no_publication"
    return (
        dict(version="funds", available_at=AT),
        [
            dict(market=0, instrument=c, name="基金", category=cat, fund_type=cat)
            for c, cat in (("160002", "LOF"), ("150001", "ETF"), ("158002", "ETF"))
        ],
        "members_at",
    )


def _index_query(q):
    assert q == dict(vid="indices", cutoff=AT, upper="none")

    def standard(m, code):
        return dict(
            market=m,
            instrument=code,
            name="指数",
            quote_channel="standard",
            security_id=f"index:{m}:{code}",
        )

    return [
        standard(1, "000001"),
        standard(1, "880001"),
        standard(0, "150001"),
        dict(market=None, instrument="000001", quote_channel=None),
        dict(market=62, instrument="000001", quote_channel="exhq"),
    ]


def _select(cutoff, fixed, *, projection):
    assert projection == "summary" and fixed is None
    if cutoff >= AT:
        return dict(
            version_identity="indices", available_at=AT, has_official_series=True
        )


def _fund_session():
    return nullcontext(SimpleNamespace(store=SimpleNamespace(funds=_funds)))


def _index_session():
    return nullcontext(
        SimpleNamespace(select=_select, legacy_directory_rows=_index_query)
    )


def _read(runtime, **params):
    return identities(
        runtime,
        DAY,
        AT,
        fund_session=_fund_session,
        index_session=_index_session,
        **params,
    )


def test_same_code_two_markets_and_distinct_classifications(tmp_path):
    runtime, _ = _snapshot(tmp_path)
    result = _read(runtime)
    rows = {(r["market"], r["instrument"]): r for r in result["items"]}
    assert len(rows) == result["total"] == 10
    assert rows[0, "000001"]["catalog_assets"] == ["stock"]
    assert rows[1, "000001"]["catalog_assets"] == ["index"]
    assert rows[1, "000001"]["index_status"] == "UNVERIFIED"
    assert rows[0, "000001"]["name_changes"] == [
        dict(effective_date=DAY, old_name="原", new_name="深一", raw_sha256="ab" * 32)
    ]
    assert rows[1, "880001"]["conflicts"] == ["sector_index_overlap"]
    assert rows[1, "880001"]["catalog_assets"] == []
    assert rows[0, "160002"]["conflicts"] == ["non_etf_fund"]
    assert rows[0, "160002"]["sdk_only"] == ["etf"]
    assert rows[0, "150001"]["conflicts"] == ["asset_mismatch"]
    assert rows[0, "150001"]["catalog_only"] == ["index"]
    assert rows[0, "158002"]["catalog_only"] == ["etf"]
    assert rows[1, "600001"]["conflicts"] == ["outside_listing_interval"]
    assert rows[1, "100003"]["category_hints"] == []
    assert rows[2, "920001"]["stock_status"] == "UNKNOWN"
    assert rows[2, "920001"]["uncompared"] == ["stock"]
    assert not rows[2, "920001"]["sdk_only"]
    assert _read(runtime, asset="stock", difference="catalog_only")["items"] == [
        rows[1, "600002"]
    ]
    assert _read(runtime, market=0, instrument="000001")["items"] == [rows[0, "000001"]]
    assert result["coverage"]["index"]["unbound"] == 1
    assert result["coverage"]["index"]["extended"] == 1


def test_no_future_or_made_up_differences(tmp_path):
    runtime, _ = _snapshot(tmp_path)
    v = identities(
        runtime,
        DAY,
        AT - timedelta(microseconds=1),
        fund_session=_fund_session,
        index_session=_index_session,
    )
    assert v["total"] == 0 and v["coverage"]["directory"]["state"] == "MISSING"
    without = identities(runtime, DAY, AT, instrument="160002")
    assert without["items"][0]["uncompared"] == ["etf"]
    assert without["items"][0]["sdk_only"] == []
    runtime.options.directory = None
    no_raw = _read(runtime)
    assert no_raw["coverage"]["directory"]["state"] == "UNBOUND"
    assert not any(r["catalog_only"] for r in no_raw["items"])


@pytest.mark.parametrize(
    "fault", ["digest", "path", "count", "missing_page", "duplicate", "future"]
)
def test_reject_wrong_or_incomplete_evidence(tmp_path, fault):
    sz = [("160002", "基金")] * 2 if fault == "duplicate" else None
    runtime, directory = _snapshot(tmp_path, sz=sz)
    step = directory["details"]["markets"][0]
    if fault == "digest":
        step["evidence"][-1]["sha256"] = "00" * 32
    elif fault == "path":
        step["evidence"][-1]["path"] = str(tmp_path / "elsewhere")
    elif fault == "count":
        step["count"] += 1
    elif fault == "missing_page":
        step["evidence"].pop()
    elif fault == "future":
        directory["available_at"] = AT + timedelta(microseconds=1)
    with pytest.raises(ContractError):
        _read(runtime)


def test_complete_terminal_and_page_binding(tmp_path):
    sz = [(f"{i:06d}", "股票") for i in range(1000)]
    runtime, directory = _snapshot(tmp_path, sz=sz)
    v = _read(runtime, market=0, limit=500)
    pages = v["coverage"]["directory"]["markets"][0]["pages"]
    assert [p["count"] for p in pages] == [1000, 0]
    assert v["total"] == 1003
    sid = v["snapshot_id"]
    nxt = _read(runtime, market=0, limit=500, offset=500, snapshot_id=sid)
    assert v["items"][-1]["instrument"] == "000499"
    assert nxt["items"][0]["instrument"] == "000500"
    with pytest.raises(ContractError, match="snapshot_drift"):
        _read(runtime, market=1, limit=500, offset=500, snapshot_id=sid)
    directory["details"]["markets"][0]["evidence"].pop()
    with pytest.raises(ContractError, match="total_drift"):
        _read(runtime, market=0, limit=500, offset=500, snapshot_id=sid)


def test_retained_product_roster_route(tmp_path):
    runtime, _ = _snapshot(tmp_path)
    app = FastAPI()
    app.include_router(
        roster_router(
            runtime,
            readonly_profile=True,
            fund_roster_read_session=_fund_session,
            index_roster_read_session=_index_session,
        )
    )
    q = dict(day=DAY.isoformat(), as_of=AT.isoformat(), limit=2)
    with TestClient(app) as client:
        assert (
            client.get("/api/r5/tdx/roster/help").json()["endpoints"]["identities"]
            == PATH
        )
        page = client.get(PATH, params=q)
        assert page.status_code == 200
        result = page.json()
        assert result["provider_requests"] == 0
        assert result["total"] == 10 and len(result["items"]) == 2
        assert result["items"][0]["stock_name"] == "深一"
        assert client.get(PATH, params=dict(q, offset=2)).status_code == 400
        nxt = client.get(
            PATH, params=dict(q, offset=2, snapshot_id=result["snapshot_id"])
        )
        assert (
            nxt.status_code == 200 and nxt.json()["items"][0]["instrument"] == "158002"
        )
        for invalid in (
            dict(market=3),
            dict(asset="other"),
            dict(offset=-1),
            dict(limit=1001),
            dict(as_of="2026-05-08"),
            dict(path="ignored"),
        ):
            assert client.get(PATH, params=q | invalid).status_code == 400
        assert client.post(PATH).status_code == 405
        assert (
            client.get(PATH, params=list(q.items()) + [("limit", "1")]).status_code
            == 400
        )
        assert client.get(PATH, params={"day": DAY.isoformat()}).status_code == 400
        assert client.get(PATH, params={"as_of": AT.isoformat()}).status_code == 400
        assert (
            client.get(
                PATH, params=q | {"asset": "etf", "instrument": "158002"}
            ).json()["total"]
            == 1
        )
        runtime.options.allow_read = False
        assert client.get(PATH, params=q).status_code == 403


def test_unified_host_binds_the_same_dated_readers(tmp_path, monkeypatch):
    from market_data_foundation.web.cpi_timeseries_host import create_timeseries_preview
    from market_data_foundation.web.pce_dev_host import UNIFIED_DEV_ORIGIN
    from market_data_foundation.web.tdx_daily_api import DailyRuntime, TdxOptions
    from tests import test_readonly_host as host

    _, previous, *_ = host.setup(tmp_path, monkeypatch, enabled_caps=("cpi",))
    rt, _ = _snapshot(tmp_path / "tdx")

    def unexpected(*args, **kwargs):
        pytest.fail("identity lookup must not consult a provider")

    tdx = DailyRuntime(
        TdxOptions(rt.options.directory, tmp_path / "unused", "unused:1"),
        store=rt.store,
        source_factory=unexpected,
        query_source_factory=unexpected,
    )
    app = create_timeseries_preview(
        previous.settings,
        enabled=True,
        connector=previous.connector,
        cpi_access=host.ALLOW,
        pce_access=host.ALLOW,
        clock=previous.clock,
        schedule_path=tmp_path / "schedule.json",
        job_directory=tmp_path / "jobs",
        tdx_runtime=tdx,
        dev_origin=UNIFIED_DEV_ORIGIN,
        fund_roster_read_session=_fund_session,
        index_roster_read_session=_index_session,
    )
    with TestClient(
        app, base_url=UNIFIED_DEV_ORIGIN, client=("192.168.10.25", 1234)
    ) as client:
        params = dict(day=DAY.isoformat(), as_of=AT.isoformat())
        reply = client.get(PATH, params=params)
        assert reply.status_code == 200, reply.text[:240]
        result = reply.json()
        assert result["provider_requests"] == 0
        assert result["coverage"]["fund"]["version"] == "funds"
        assert result["coverage"]["index"]["version"] == "indices"
        rows = {(x["market"], x["instrument"]): x for x in result["items"]}
        assert rows[0, "158002"]["catalog_assets"] == ["etf"]
        assert rows[1, "000001"]["catalog_assets"] == ["index"]
        assert client.post(PATH).status_code == 405
