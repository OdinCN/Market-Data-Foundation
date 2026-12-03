"""Synthetic Treasury archives and query-era replay; no provider/storage access."""

from dataclasses import replace
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from market_data_foundation.historical.claims_source import ClaimsResponse
from market_data_foundation.historical.financial_daily import (
    DailyBatch,
    FinancialError,
    canonical,
    day,
)
from market_data_foundation.historical.financial_daily_origin import (
    TREASURY,
    TREASURY_ARCHIVES,
    OriginSource,
    binding,
    metadata,
    points,
    points_for_request,
    request_for,
    validate,
)
from market_data_foundation.historical.financial_daily_service import (
    FinancialDailyService,
)
from market_data_foundation.historical.financial_daily_store import PostgresDailyStore
from market_data_foundation.historical.treasury_archives import archive_years
from market_data_foundation.web import financial_daily_jobs as jobs
from tests.test_financial_daily import AT, END, START, Control, snapshot
from tests.test_financial_daily_jobs import Raw, command
from tests.test_financial_daily_origin import treasury_archive_raw, treasury_raw

CURVES = ("DGS2", "DGS10", "DFII10")

ARCHIVE_CASES = [
    ("DGS2", 2006, "par-yield-curve-rates-2000-2009.xml"),
    ("DGS10", 2006, "par-yield-curve-rates-2000-2009.xml"),
    ("DFII10", 2006, "par-real-yield-curve-rates-2003-2009.xml"),
    *[
        (sid, year, curve + "-" + suffix + ".xml")
        for sid, curve in [
            ("DGS2", "par-yield-curve-rates"),
            ("DGS10", "par-yield-curve-rates"),
            ("DFII10", "par-real-yield-curve-rates"),
        ]
        for year, suffix in [(2019, "2010-2019"), (2022, "2020-2023"), (2024, "2024")]
    ],
    ("DGS10", 1990, "par-yield-curve-rates-1990-1999.xml"),
    ("DFII10", 2003, "par-real-yield-curve-rates-2003-2009.xml"),
]


def source(transport, **options):
    return OriginSource(
        controls={"home.treasury.gov": Control()},
        transport=transport,
        clock=lambda: AT,
        sleep=lambda _: None,
        **options,
    )


def annual_response(request):
    first, last = archive_years(request.url)
    return ClaimsResponse(
        200,
        treasury_archive_raw(
            *(
                str(year) + suffix
                for year in range(first, last + 1)
                for suffix in ("-01-02", "-10-30", "-11-02", "-11-03")
            ),
            real="par-real-" in request.url,
        ),
    )


@pytest.mark.parametrize("sid,year,filename", ARCHIVE_CASES)
def test_exact_official_segments_slice_and_replay_both_retention_paths(
    sid, year, filename
):
    start, end = f"{year}-10-30", f"{year}-11-03"
    provider = source(annual_response)
    batch = provider.fetch(sid, start, end)
    assert batch.request == dict(url=TREASURY_ARCHIVES + filename, parameters={})
    assert [p.observation_date for p in batch.points] == [
        f"{year}-10-30",
        f"{year}-11-02",
        f"{year}-11-03",
    ]
    validate(batch)
    store, seed, saved, _ = recovery_store(batch)
    assert jobs.retained_batch(store, seed) == batch
    store.recover(batch.batch_id)
    assert saved == [batch]
    if year < 2024:
        first, last = archive_years(batch.request["url"])
        other_year = first if year != first else last
        other = provider.fetch(sid, f"{other_year}-10-30", f"{other_year}-11-03")
        validate(other)
        assert other.raw == batch.raw and other.request == batch.request
        assert other.batch_id != batch.batch_id and provider.request_count == 1


@pytest.mark.parametrize("sid,year,filename", ARCHIVE_CASES)
@pytest.mark.parametrize("edge", ["before", "after"])
def test_all_rows_must_belong_to_exact_archive_even_outside_requested_year(
    sid, year, filename, edge
):
    request = dict(url=TREASURY_ARCHIVES + filename, parameters={})
    first, last = archive_years(request["url"])
    wrong_year = first - 1 if edge == "before" else last + 1
    raw = treasury_archive_raw(
        f"{wrong_year}-01-02", f"{year}-10-30", real=sid == "DFII10"
    )
    provider = source(lambda _: ClaimsResponse(200, raw))
    with pytest.raises(FinancialError, match="financial_origin_response_invalid"):
        provider.fetch(sid, f"{year}-10-30", f"{year}-10-30")
    assert not provider.cache


@pytest.mark.parametrize("sid", CURVES)
@pytest.mark.parametrize("fault", ["curve", "duplicate", "value", "missing_date"])
def test_multiyear_bad_rows_outside_requested_year_cannot_be_hidden(sid, fault):
    raw = treasury_archive_raw("2006-10-30", "2007-01-02", real=sid == "DFII10")
    root = ET.fromstring(raw)
    props = root.findall(".//{*}properties")[-1]
    if fault == "curve":
        props.append(
            ET.fromstring(treasury_raw()).find(
                ".//{*}" + ("BC_10YEAR" if sid == "DFII10" else "TC_10YEAR")
            )
        )
    elif fault == "duplicate":
        props.find("{*}NEW_DATE").text = "2006-10-30T00:00:00"
    elif fault == "value":
        props.find(
            "{*}"
            + {"DGS2": "BC_2YEAR", "DGS10": "BC_10YEAR", "DFII10": "TC_10YEAR"}[sid]
        ).text = "bad"
    else:
        props.remove(props.find("{*}NEW_DATE"))
    with pytest.raises(FinancialError, match="financial_origin_"):
        source(lambda _: ClaimsResponse(200, ET.tostring(root))).fetch(
            sid, "2006-10-30", "2006-10-30"
        )


@pytest.mark.parametrize("sid", CURVES)
@pytest.mark.parametrize("shape", ["empty", "date_only", "missing_maturity", "null"])
def test_archive_preserves_empty_feed_and_native_field_gap_semantics(sid, shape):
    root = ET.fromstring(treasury_archive_raw("2006-10-30", real=sid == "DFII10"))
    if shape == "empty":
        root.clear()
    else:
        props = root.find(".//{*}properties")
        key = {"DGS2": "BC_2YEAR", "DGS10": "BC_10YEAR", "DFII10": "TC_10YEAR"}[sid]
        if shape == "date_only":
            for cell in list(props):
                if not cell.tag.endswith("}NEW_DATE"):
                    props.remove(cell)
        elif shape == "missing_maturity":
            props.remove(props.find("{*}" + key))
        else:
            cell = props.find("{*}" + key)
            cell.text = None
            cell.set(
                "{http://schemas.microsoft.com/ado/2007/08/dataservices/metadata}null",
                "true",
            )
    batch = source(lambda _: ClaimsResponse(200, ET.tostring(root))).fetch(
        sid, "2006-10-30", "2006-10-30"
    )
    validate(batch)
    if shape == "null":
        assert len(batch.points) == 1 and batch.points[0].value is None
    else:
        assert batch.points == ()
    if shape in {"date_only", "missing_maturity"}:
        assert batch.metadata["native_field_absent_dates"] == ["2006-10-30"]
    else:
        assert "native_field_absent_dates" not in batch.metadata


@pytest.mark.parametrize(
    "sid,year", [("DGS2", 1989), ("DGS10", 1989), ("DFII10", 2002)]
)
def test_before_declared_history_does_not_invent_archives_or_observations(sid, year):
    provider = source(lambda _: pytest.fail("unexpected request"))
    with pytest.raises(
        FinancialError, match="financial_origin_archive_year_unavailable"
    ):
        provider.fetch(sid, f"{year}-10-30", f"{year}-10-30")
    assert provider.request_count == 0


@pytest.mark.parametrize("year,limit", [(2006, 4_000_000), (2024, 2_000_000)])
def test_response_size_is_bounded_before_raw_retention_and_during_replay(year, limit):
    start = f"{year}-10-30"
    raw = treasury_archive_raw(start)
    raw += b" " * (limit + 1 - len(raw))
    retained = []
    provider = source(
        lambda _: ClaimsResponse(200, raw), raw_sink=lambda *a: retained.append(a)
    )
    with pytest.raises(FinancialError, match="financial_origin_response_too_large"):
        provider.fetch("DGS10", start, start)
    assert retained == [] and provider.cache == {} and provider.request_count == 1
    with pytest.raises(FinancialError, match="financial_origin_response_too_large"):
        points_for_request(
            raw, "DGS10", start, start, request_for("DGS10", start, start)
        )


def test_daily_collection_slices_shared_annual_entities_and_keeps_nondays_empty():
    batches = []

    def save(batch):
        validate(batch)
        batches.append(batch)
        return dict(batch_id=batch.batch_id, saved_points=len(batch.points))

    def read(selected, start, end, **kwargs):
        snapshots = [snapshot(b) for b in batches if b.series_id in selected]
        return dict(
            snapshots[0],
            **{
                key: [row for snap in snapshots for row in snap[key]]
                for key in ("values", "batches", "ranges")
            },
        )

    store = SimpleNamespace(save=save, read=read, record_attempt=lambda *a, **k: None)
    provider = source(annual_response)
    result = FinancialDailyService(store, provider).collect(START, END, selected=CURVES)
    assert result["state"] == "complete" and result["provider_requests"] == 2
    expected = {"DGS2": "0.00", "DGS10": "4.20", "DFII10": "-0.12"}
    for batch in batches:
        assert [p.observation_date for p in batch.points] == [
            "2026-10-30",
            "2026-11-02",
            "2026-11-03",
        ]
        assert {str(p.value) for p in batch.points} == {expected[batch.series_id]}
        assert batch.metadata["response_first_observation"] == START
        assert batch.metadata["response_last_observation"] == END
        assert batch.metadata["source_url"] == binding(batch.series_id)["source_url"]
    assert batches[0].raw == batches[1].raw != batches[2].raw
    for sid in CURVES:
        rows = [r for r in result["readback"]["rows"] if r["series_id"] == sid]
        assert [r["state"] for r in rows] == [
            "observed",
            "non_observation_day",
            "non_observation_day",
            "observed",
            "observed",
        ]
        assert rows[1]["value"] is None and rows[2]["value"] is None
    weekend = provider.fetch("DGS10", "2026-10-31", "2026-11-01")
    validate(weekend)
    assert not weekend.points and weekend.raw == batches[0].raw
    assert provider.request_count == 2


@pytest.mark.parametrize("action", ["init", "update"])
def test_normal_job_splits_years_and_shares_nominal_requests(
    tmp_path, monkeypatch, action
):
    # Exercise the actual job planner/executor, with only persistence replaced.
    monkeypatch.setattr(jobs, "coverage", lambda *a, **k: {})
    batches = []

    def save(batch):
        validate(batch)
        batches.append(batch)
        return dict(batch_id=batch.batch_id)

    provider = source(annual_response)
    service = SimpleNamespace(
        source=provider,
        store=SimpleNamespace(
            raw_store=Raw(),
            save=save,
            record_attempt=lambda *a, **k: None,
            close=lambda: None,
        ),
    )
    command_value = dict(command(), action=action, start="2025-12-30", end="2026-11-03")
    runner = jobs.FinancialJobs(tmp_path, service_factory=lambda **k: service)
    result = runner.submit(command_value, selected=CURVES)
    assert result["state"] == "complete" and result["provider_requests"] == 4
    assert len(batches) == 6
    assert {b.request["url"] for b in batches} == {
        TREASURY_ARCHIVES + curve + f"-{year}.xml"
        for curve in ("par-yield-curve-rates", "par-real-yield-curve-rates")
        for year in (2025, 2026)
    }
    assert all(b.start[:4] == b.end[:4] for b in batches)
    assert not any(b.points for b in batches if b.start[:4] == "2025")
    assert runner.submit(command_value, selected=CURVES) == result
    assert provider.request_count == 4


def test_disjoint_empty_subwindows_have_distinct_batch_identity_with_shared_raw():
    provider = source(annual_response)
    first = provider.fetch("DGS10", "2026-10-24", "2026-10-25")
    second = provider.fetch("DGS10", "2026-10-31", "2026-11-01")
    validate(first)
    validate(second)
    assert first.points == second.points == () and first.raw == second.raw
    assert first.batch_id != second.batch_id and provider.request_count == 1
    with pytest.raises(FinancialError, match="financial_origin_batch_invalid"):
        validate(replace(first, start=second.start, end=second.end))


def test_bad_other_maturity_in_shared_cache_is_evicted_before_explicit_retry():
    raw = treasury_archive_raw().replace(b"4.20", b"bad")
    replies = iter(
        [
            ClaimsResponse(200, raw),
            annual_response(
                SimpleNamespace(url=request_for("DGS10", START, END)["url"])
            ),
        ]
    )
    provider = source(lambda _: next(replies))
    validate(provider.fetch("DGS2", START, END))
    with pytest.raises(FinancialError, match="financial_origin_value_invalid"):
        provider.fetch("DGS10", START, END)
    validate(provider.fetch("DGS10", START, END))
    assert provider.request_count == 2


@pytest.mark.parametrize(
    "fault", ["missing_properties", "unknown_curve", "duplicate_field"]
)
def test_annual_shape_must_prove_the_curve_and_have_unique_native_fields(fault):
    root = ET.fromstring(treasury_archive_raw())
    if fault == "missing_properties":
        root.find(".//{*}content").clear()
    else:
        props = root.find(".//{*}properties")
        if fault == "unknown_curve":
            for cell in list(props):
                if cell.tag.split("}")[-1].startswith("BC_"):
                    cell.tag = cell.tag.replace("BC_", "UNRELATED_")
        else:
            props.append(props.find("{*}BC_10YEAR"))
    provider = source(lambda _: ClaimsResponse(200, ET.tostring(root)))
    with pytest.raises(FinancialError, match="financial_origin_response_invalid"):
        provider.fetch("DGS10", START, END)


@pytest.mark.parametrize("sid", CURVES)
@pytest.mark.parametrize("fault", ["year", "curve", "parameters", "field"])
def test_archive_descriptor_and_native_mapping_tampering_is_rejected(sid, fault):
    batch = source(annual_response).fetch(sid, START, END)
    request = dict(batch.request)
    if fault == "year":
        request["url"] = request["url"].replace("2026", "2025")
    elif fault == "curve":
        request["url"] = request_for(
            "DGS10" if sid == "DFII10" else "DFII10", START, END
        )["url"]
    elif fault == "parameters":
        request["parameters"] = dict(year="2026")
    else:
        wrong = replace(
            batch.points[0],
            provider_extra=dict(batch.points[0].provider_extra, native_field="other"),
        )
        batch = replace(batch, points=(wrong,) + batch.points[1:])
    with pytest.raises(FinancialError, match="financial_origin_batch_invalid"):
        validate(replace(batch, request=request))


def test_twenty_year_treasury_request_budget_and_small_budget_are_preserved():
    provider = source(annual_response, max_requests=160)
    planned = jobs.plan(dict(command(), start="2006-10-30", end=END), selected=CURVES)
    for step in planned:
        validate(
            provider.fetch(step["series_id"], step["start"], step["end"], period="year")
        )
    assert len(planned) == 63 and provider.request_count == 12
    provider = source(annual_response, max_requests=1)
    provider.fetch("DGS2", START, END)
    provider.fetch("DGS10", START, END)
    with pytest.raises(FinancialError, match="request_budget_exceeded"):
        provider.fetch("DFII10", START, END)
    assert provider.request_count == 1


@pytest.mark.parametrize("sid", CURVES)
@pytest.mark.parametrize("fault", ["year", "curve", "duplicate", "value"])
def test_invalid_annual_content_outside_slice_is_retained_and_can_recover(sid, fault):
    real = sid == "DFII10"
    raw = treasury_archive_raw("2026-01-02", "2026-10-30", real=real)
    if fault == "year":
        raw = raw.replace(b"2026-01-02", b"2025-01-02")
    elif fault == "curve":
        raw = treasury_archive_raw("2026-01-02", "2026-10-30", real=not real)
    elif fault == "duplicate":
        raw = treasury_archive_raw("2026-01-02", "2026-01-02", "2026-10-30", real=real)
    else:
        raw = raw.replace(
            b"-0.12" if real else b"0.00" if sid == "DGS2" else b"4.20", b"bad", 1
        )
    replies = iter(
        [
            ClaimsResponse(200, raw),
            annual_response(SimpleNamespace(url=request_for(sid, START, END)["url"])),
        ]
    )
    retained = []
    provider = source(
        lambda _: next(replies), raw_sink=lambda *a: retained.append(a[1].body)
    )
    with pytest.raises(FinancialError, match="financial_origin_"):
        provider.fetch(sid, "2026-10-30", "2026-10-30")
    assert retained == [raw] and not provider.cache
    recovered = provider.fetch(sid, "2026-10-30", "2026-10-30")
    validate(recovered)
    assert len(recovered.points) == 1 and provider.request_count == 2


@pytest.mark.parametrize("status,count", [(404, 1), (429, 1), (503, 3)])
def test_http_failure_has_no_fallback_and_explicit_retry_can_recover(status, count):
    calls = []

    def transport(request):
        calls.append(request)
        return (
            ClaimsResponse(status, b"error")
            if len(calls) <= count
            else annual_response(request)
        )

    provider = source(transport)
    with pytest.raises(FinancialError, match="financial_http_failure") as error:
        provider.fetch("DGS10", START, END)
    assert error.value.http_status == status and provider.request_count == count
    validate(provider.fetch("DGS10", START, END))
    assert provider.request_count == count + 1
    assert all(vars(c) == request_for("DGS10", START, END) for c in calls)


def legacy_batch(sid, period):
    start = "2026-01-01" if period == "year" else "2026-10-29"
    end, raw = "2026-10-31", treasury_raw()
    parsed = points(raw, sid, start, end, period=period)
    meta = metadata(sid, parsed, raw=raw, start=start, end=end)
    request = dict(
        url=TREASURY,
        parameters=dict(
            data="daily_treasury_real_yield_curve"
            if sid == "DFII10"
            else "daily_treasury_yield_curve",
            **(
                {"field_tdr_date_value": "2026"}
                if period == "year"
                else {"field_tdr_date_value_month": "202610"}
            ),
        ),
    )
    return DailyBatch(
        sid,
        start,
        end,
        parsed,
        raw,
        canonical(meta).encode(),
        meta,
        AT,
        AT,
        request,
        "us_treasury",
    )


def recovery_store(batch, raw_store=None):
    """Real recover() parser/identity checks, with the SQL boundary replaced."""
    raw_store = raw_store or Raw()
    seed = jobs.retain(SimpleNamespace(raw_store=raw_store), batch)
    row = (
        batch.series_id,
        day(batch.start),
        day(batch.end),
        seed["raw_sha"],
        seed["raw_bytes"],
        seed["metadata_sha"],
        seed["metadata_bytes"],
        batch.metadata,
        batch.metadata_observed_at,
        batch.observed_at,
        batch.request,
        batch.origin,
        batch.attempts,
    )
    store = PostgresDailyStore.__new__(PostgresDailyStore)
    store.schema, store.raw_store = "test_financial_daily_replay", raw_store
    store.connection = SimpleNamespace(
        execute=lambda *a: SimpleNamespace(fetchone=lambda: row)
    )
    saved, attempts = [], []

    def save(replayed):
        validate(replayed)
        saved.append(replayed)
        return dict(batch_id=replayed.batch_id)

    store.save = save
    store.record_attempt = lambda *a, **k: attempts.append((a, k))
    return store, seed, saved, attempts


# Frozen with ee800bb's descriptor, raw bytes, metadata and batch hashing.
@pytest.mark.parametrize(
    "sid,period,identity",
    [
        (
            "DGS2",
            "month",
            "a8f7dda482952c1c388a120aa665541f59dc493903b588390b0fa6527843e2a1",
        ),
        (
            "DGS2",
            "year",
            "0f42d43a5fd3d6ffc3cf4cf0b54186f0c18db5339efefcc4c652645f0e9d2122",
        ),
        (
            "DGS10",
            "month",
            "d9144694aa52fa57ce7db594301e73c68574e48c61a25b735ef50139d85d9c09",
        ),
        (
            "DGS10",
            "year",
            "137d50ca0530dba187514b4d583c53f3a0f76e8ccb37a84d720bf7b330e8c9cf",
        ),
        (
            "DFII10",
            "month",
            "55f8e2cf161f2266c64b3131c037dd435f9f0543cd577b79bda5d25f23d1b6d9",
        ),
        (
            "DFII10",
            "year",
            "dc36add8e736478969bb734319baef5b61503b204f414ff7f7cccc208a36f4cf",
        ),
    ],
)
def test_query_era_batch_hashes_and_both_replay_paths_remain_exact(
    sid, period, identity
):
    batch = legacy_batch(sid, period)
    validate(batch)
    assert batch.batch_id == identity
    store, seed, saved, attempts = recovery_store(batch)
    assert jobs.retained_batch(store, seed) == batch
    assert store.recover(identity) == dict(batch_id=identity)
    assert saved == [batch] and len(attempts) == 1


@pytest.mark.parametrize("sid", CURVES)
def test_annual_batches_replay_in_jobs_and_storage_with_the_original_interval(sid):
    batch = source(annual_response).fetch(sid, START, END)
    store, seed, saved, _ = recovery_store(batch)
    assert jobs.retained_batch(store, seed) == batch
    store.recover(batch.batch_id)
    assert saved == [batch]


@pytest.mark.parametrize("period", ["month", "year"])
@pytest.mark.parametrize(
    "fault",
    [
        "descriptor",
        "extra",
        "scope",
        "duplicate",
        "points",
        "metadata",
        "metadata_raw",
        "origin",
    ],
)
def test_query_era_validation_still_rejects_descriptor_raw_and_metadata_tampering(
    period, fault
):
    batch = legacy_batch("DGS10", period)
    if fault in {"descriptor", "extra"}:
        params = dict(batch.request["parameters"])
        params["data" if fault == "descriptor" else "unexpected"] = "other"
        batch = replace(batch, request=dict(batch.request, parameters=params))
    elif fault == "scope":
        batch = replace(batch, raw=treasury_raw(date="2025-10-30"))
    elif fault == "duplicate":
        # A duplicated selected date remains invalid even for old mixed fixtures.
        raw = batch.raw.replace(
            b"</feed>",
            batch.raw[batch.raw.index(b"<entry>") : batch.raw.index(b"</feed>")]
            + b"</feed>",
        )
        batch = replace(batch, raw=raw)
    elif fault == "points":
        batch = replace(batch, points=())
    elif fault == "metadata":
        batch = replace(batch, metadata=dict(batch.metadata, source_url="other"))
    elif fault == "metadata_raw":
        batch = replace(batch, metadata_raw=b"{}")
    else:
        batch = replace(batch, origin="fred")
    with pytest.raises(FinancialError):
        validate(batch)


def test_future_window_and_cross_year_single_entity_are_rejected_without_requests():
    provider = source(lambda _: pytest.fail("unexpected request"))
    for start, end in [("2025-12-31", "2026-01-02"), ("2026-11-06", "2026-11-06")]:
        with pytest.raises(FinancialError):
            provider.fetch("DGS10", start, end)
    assert provider.request_count == 0
