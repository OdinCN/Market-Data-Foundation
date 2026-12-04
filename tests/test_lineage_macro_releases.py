"""Deterministic synthetic lineage; execute selection SQL without any LAN service."""

import hashlib
import json
import re
import socket
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from market_data_foundation.historical import lineage_macro_releases as lineage
from market_data_foundation.historical.bls_cpi_material_store import GarageCredentials
from market_data_foundation.historical.claims_timeseries import (
    ClaimsObservation,
    project_range,
)
from market_data_foundation.historical.financial_daily_service import project
from market_data_foundation.historical.lineage_macro_releases_archive import (
    m3_archive_reader,
)
from market_data_foundation.historical.m3_capital_goods import (
    HEADERS,
    M3Request,
    parse_response,
)
from market_data_foundation.historical.m3_capital_goods_store import M3Batch, _select
from market_data_foundation.historical.record_lineage import evidence_report
from scripts import mdf_record_lineage as cli

STAMP = datetime(2026, 11, 26, 12, tzinfo=UTC)
WEEK = date(2026, 11, 21)
DAY = date(2026, 11, 25)
MONTH = date(2026, 10, 1)
M3_ID = "durable_goods_new_orders"
CLAIMS, M3, DAILY = lineage.ROUTES


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def utc(at):
    return at.astimezone(UTC).isoformat(timespec="microseconds")


sqlite3.register_converter("MDFDATE", lambda raw: date.fromisoformat(raw.decode()))
sqlite3.register_converter(
    "MDFINSTANT", lambda raw: datetime.fromisoformat(raw.decode())
)
sqlite3.register_converter("MDFDEC", lambda raw: Decimal(raw.decode()))
sqlite3.register_converter("MDFJSON", json.loads)


class Database:
    """Run the adapter's SELECTs, translating only DB-API placeholder spelling."""

    autocommit = True

    def __init__(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.statements = []
        for schema, period, extra, _ in lineage._FAMILIES.values():
            self.db.execute(f"ATTACH DATABASE ':memory:' AS {schema}")
            self.db.execute(f"""CREATE TABLE {schema}.revisions (
                series_id TEXT, {period} MDFDATE TEXT, dataset TEXT,
                revision INTEGER, value MDFDEC TEXT, observed_at MDFINSTANT TEXT,
                available_at MDFINSTANT TEXT, batch_id TEXT, {extra} MDFJSON TEXT)""")
            self.db.execute(f"""CREATE TABLE {schema}.batches (
                batch_id TEXT, raw_sha256 TEXT, raw_locator TEXT,
                request MDFJSON TEXT, captured_from MDFINSTANT TEXT,
                captured_to MDFINSTANT TEXT, origin TEXT, metadata_sha256 TEXT,
                metadata_locator TEXT, metadata_observed_at MDFINSTANT TEXT)""")

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=None):
        self.statements.append(sql)
        assert sql.startswith(("SELECT ", "SET TRANSACTION "))
        if sql.startswith("SET "):
            return Mock()
        converted = {}
        for k, v in params.items():
            converted[k] = (
                utc(v)
                if isinstance(v, datetime)
                else v.isoformat()
                if type(v) is date
                else v
            )
        return self.db.execute(re.sub(r"%\((\w+)\)s", r":\1", sql), converted)

    def add(
        self,
        family,
        *,
        series=None,
        period=None,
        revision=1,
        value="12.3400",
        observed=STAMP,
        available=STAMP + timedelta(seconds=1),
        dataset="m3",
        extra=None,
        raw=b"synthetic response",
        origin="us_treasury",
        batch_id=None,
        raw_sha=None,
        locator=None,
        metadata_sha=None,
        metadata_locator=None,
    ):
        schema, column, extra_column, prefix = lineage._FAMILIES[family]
        series = series or {CLAIMS: "ICSA", M3: M3_ID, DAILY: "DGS10"}[family]
        period = period or {CLAIMS: WEEK, M3: MONTH, DAILY: DAY}[family]
        sha = digest(raw) if raw_sha is None else raw_sha
        bid = batch_id or digest(
            f"{family}/{series}/{period}/{dataset}/{revision}/{observed}".encode()
        )
        locator = (
            locator
            if locator is not None
            else f"mdf-s3://{lineage.BUCKET}/macro/{prefix}/r1/{sha}/raw-response.bin"
        )
        meta_sha = (
            digest(b"synthetic metadata") if metadata_sha is None else metadata_sha
        )
        meta_locator = (
            metadata_locator
            if metadata_locator is not None
            else f"mdf-s3://{lineage.BUCKET}/macro/{prefix}/r1/{meta_sha}/raw-response.bin"
        )
        self.db.execute(
            f"INSERT INTO {schema}.batches VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                bid,
                sha,
                locator,
                json.dumps({"collection_id": "synthetic-collection"}),
                utc(observed),
                utc(observed),
                origin,
                meta_sha,
                meta_locator,
                utc(observed),
            ),
        )
        self.db.execute(
            f"INSERT INTO {schema}.revisions "
            f"(series_id,{column},dataset,revision,value,observed_at,"
            f"available_at,batch_id,{extra_column}) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                series,
                period.isoformat(),
                dataset,
                revision,
                value,
                utc(observed),
                utc(available) if available else None,
                bid,
                json.dumps(extra or {}),
            ),
        )
        return bid


@pytest.fixture
def db(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("deterministic lineage must not connect to any service")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    return Database()


def call(db, family, cutoff=STAMP + timedelta(hours=1), **overrides):
    args = {
        CLAIMS: dict(series_id="ICSA", week_ending=WEEK),
        M3: dict(dataset="m3", series_id=M3_ID, month=MONTH),
        DAILY: dict(series_id="DGS10", observation_date=DAY),
    }[family]
    args.update(overrides)
    function = {
        CLAIMS: lineage.lookup_claims,
        M3: lineage.lookup_m3,
        DAILY: lineage.lookup_financial,
    }[family]
    return function(db, cutoff=cutoff, **args)


@pytest.mark.parametrize("family", lineage.ROUTES)
def test_select_sql_inclusive_availability_revision_and_late_confirmation(db, family):
    first = db.add(family)
    second = db.add(
        family,
        revision=2,
        value="0",
        observed=STAMP + timedelta(seconds=10),
        available=STAMP + timedelta(seconds=20),
    )
    assert call(db, family, cutoff=STAMP) is None
    assert call(db, family, cutoff=STAMP + timedelta(seconds=1))["batch_id"] == first
    assert call(db, family, cutoff=STAMP + timedelta(seconds=19))["batch_id"] == first
    found = call(db, family, cutoff="2026-11-26T20:00:20+08:00")
    assert (
        found["revision"] == 2 and found["batch_id"] == second and found["value"] == "0"
    )
    assert found["available_at"] == STAMP + timedelta(seconds=20)
    assert found["received_at"] is None
    assert found["publication_id"] is None and found["job_id"] is None
    assert call(db, family, revision=1)["batch_id"] == first
    assert call(db, family, revision=2, cutoff=STAMP + timedelta(seconds=19)) is None
    assert call(db, family, revision=3) is None


@pytest.mark.parametrize("family", lineage.ROUTES)
def test_pending_is_scoped_to_key_cutoff_and_pin_is_explicit_audit(db, family):
    db.add(family, extra={"raw_sha256": "b" * 64})
    db.add(family, revision=2, observed=STAMP + timedelta(seconds=10), available=None)
    assert call(db, family, cutoff=STAMP + timedelta(seconds=9))["revision"] == 1
    assert call(db, family, cutoff=STAMP + timedelta(seconds=10)) is None
    assert call(db, family, revision=1)["revision"] == 1
    if family == M3:
        db.add(M3, dataset="advm3", revision=7, available=None)
        assert call(db, M3, dataset="advm3") is None
    db.add(
        family,
        revision=3,
        observed=STAMP + timedelta(seconds=20),
        available=STAMP + timedelta(seconds=21),
    )
    # Financial project() blocks on any pending row; the other readers allow
    # a confirmed higher revision. Do not unify these into one rule.
    found = call(db, family)
    assert found is None if family == DAILY else found["revision"] == 3


def test_m3_dataset_and_series_are_both_parts_of_business_identity(db):
    db.add(M3, dataset="m3", value="100", extra={"raw_sha256": "b" * 64})
    db.add(M3, dataset="advm3", revision=9, value="200", extra={"raw_sha256": "c" * 64})
    db.add(
        M3,
        series="nondefense_ex_aircraft_capital_goods_new_orders",
        revision=8,
        available=None,
    )
    assert call(db, M3)["value"] == "100"
    assert call(db, M3, dataset="advm3")["value"] == "200"
    assert call(db, M3)["collection_id"] == "synthetic-collection"


@pytest.mark.parametrize(
    "family,previous,new",
    [
        (
            CLAIMS,
            {"realtime_start": "2040-01-17", "realtime_end": "2040-01-23"},
            {"realtime_start": "2040-01-24", "realtime_end": "2040-01-30"},
        ),
        (
            M3,
            {
                "raw_sha256": digest(b"synthetic M3 source one"),
                "time_slot_id": "fixture-slot-1",
                "report_stage": "full",
                "unit": "million_current_usd",
                "seasonal_adjustment": "SA",
                "frequency": "monthly",
            },
            {
                "raw_sha256": digest(b"synthetic M3 source two"),
                "time_slot_id": "fixture-slot-2",
                "report_stage": "full",
                "unit": "million_current_usd",
                "seasonal_adjustment": "SA",
                "frequency": "monthly",
            },
        ),
    ],
)
def test_claims_and_m3_json_stays_on_its_selected_history_row(
    db, family, previous, new
):
    first = STAMP + timedelta(seconds=1)
    second = first + timedelta(minutes=1)
    db.add(family, value="12", available=first, extra=previous)
    db.add(
        family,
        value="24",
        revision=2,
        observed=first,
        available=second,
        extra=new,
    )
    assert call(db, family, cutoff=first - timedelta(microseconds=1)) is None
    selected = call(db, family, cutoff=second - timedelta(microseconds=1))
    pinned = call(db, family, cutoff=second, revision=1)
    for fact in (selected, pinned):
        assert fact["value"] == "12"
        assert fact["source_fields"] == previous
        if family == M3:
            assert fact["originals"][1]["sha256"] == previous["raw_sha256"]
            assert (
                fact["originals"][1]["selector"]["time_slot_id"]
                == previous["time_slot_id"]
            )
    latest = call(db, family, cutoff=second)
    assert latest["value"] == "24"
    assert latest["source_fields"] == new


def test_claims_uses_product_arithmetic_and_same_cutoff_operands(db):
    observations = []
    for n, value in enumerate(("10.250", "4", "0", "7.125")):
        week = WEEK - timedelta(weeks=n)
        bid = db.add(CLAIMS, period=week, value=value)
        observations.append(
            ClaimsObservation(
                "ICSA",
                week.isoformat(),
                Decimal(value),
                STAMP,
                STAMP + timedelta(seconds=1),
                1,
                batch_id=bid,
            )
        )
    db.add(
        CLAIMS,
        period=WEEK - timedelta(weeks=1),
        revision=2,
        value="1000",
        observed=STAMP + timedelta(days=1),
        available=STAMP + timedelta(days=1, seconds=1),
    )
    expected = project_range(
        observations,
        WEEK.isoformat(),
        WEEK.isoformat(),
        series_ids=("ICSA",),
        as_of=STAMP + timedelta(hours=1),
    )["rows"][0]
    for metric in ("weekly_change", "weekly_change_ratio", "local_four_week_average"):
        fact = call(db, CLAIMS, metric=metric)
        derived = fact["derivation"]
        assert derived["value"] == expected[metric]["value"]
        assert all(x["revision"] == 1 for x in derived["inputs"])
        assert len(derived["inputs"]) == (4 if metric.endswith("average") else 2)
        assert len(fact["originals"]) >= len(derived["inputs"])
    with pytest.raises(ValueError, match="metric_invalid"):
        call(db, CLAIMS, series_id="IC4WSA", metric="local_four_week_average")


@pytest.mark.parametrize(
    "previous,reason", [(None, "local_not_provided"), ("0", "zero_denominator")]
)
def test_claims_missing_and_zero_denominator_do_not_fabricate_values(
    db, previous, reason
):
    db.add(CLAIMS)
    if previous is not None:
        db.add(CLAIMS, period=WEEK - timedelta(weeks=1), value=previous)
    fact = call(db, CLAIMS, metric="weekly_change_ratio")
    assert fact["derivation"]["value"] is None
    assert fact["derivation"]["missing_reason"] == reason


def test_m3_mom_matches_six_decimal_product_precision_and_pending_selection(db):
    extra = {"raw_sha256": "d" * 64, "source_pointer": "/rows/1/cell_value"}
    db.add(M3, value="-2", extra=extra)
    db.add(M3, period=date(2026, 9, 1), value="3", extra=extra)
    fact = call(db, M3, metric="mom_percent")
    assert fact["derivation"]["value"] == "-166.666667"
    assert fact["derivation"]["inputs"][1]["key"]["dataset"] == "m3"
    # Compare the deployed store selector on the same availability facts.
    rows = [
        dict(
            dataset="m3",
            series_id=M3_ID,
            month="2026-10",
            revision=1,
            observed_at=STAMP.isoformat(),
            available_at=(STAMP + timedelta(seconds=1)).isoformat(),
        ),
        dict(
            dataset="m3",
            series_id=M3_ID,
            month="2026-10",
            revision=2,
            observed_at=(STAMP + timedelta(seconds=5)).isoformat(),
            available_at=None,
        ),
    ]
    db.add(M3, revision=2, observed=STAMP + timedelta(seconds=5), available=None)
    assert not _select(
        rows, "m3", "2026-10", "2026-10", STAMP + timedelta(hours=1), "available"
    )
    assert call(db, M3) is None


@pytest.mark.parametrize(
    "origin,role",
    [
        ("fred", "provider_original"),
        ("us_treasury", "provider_original"),
        ("new_york_fed", "provider_original"),
        ("federal_reserve_board", "policy_projection_source"),
        ("credit_archive", "pinned_credit_archive"),
        ("controlled_fixture", "controlled_fixture"),
    ],
)
def test_financial_origin_and_metadata_are_not_inferred_from_current_binding(
    db, origin, role
):
    db.add(
        DAILY,
        origin=origin,
        extra={"native_field": "BC_10YEAR", "policy_effective_date": "2026-11-01"},
    )
    fact = call(db, DAILY)
    assert fact["origin"] == origin
    assert fact["originals"][0]["role"] == role
    assert fact["originals"][1]["role"] == (
        "provider_metadata" if origin == "fred" else "binding_metadata"
    )
    assert fact["received_at"] is None
    assert fact["source_fields"]["policy_effective_date"] == "2026-11-01"


def test_financial_credit_conversion_preserves_precision_and_operand_identity(db):
    bid = db.add(
        DAILY,
        series="BAMLC0A0CM",
        value="1.234567890123456789",
        origin="credit_archive",
    )
    fact = call(db, DAILY, series_id="BAMLC0A0CM", metric="basis_points")
    assert fact["value"] == "1.234567890123456789"
    assert fact["derivation"]["value"] == "123.456789012345678900"
    assert fact["derivation"]["inputs"][0]["batch_id"] == bid


def treasury(db, *, broken=None):
    legs = []
    for sid, value in (("DGS10", "4.20"), ("DFII10", "1.75")):
        bid = db.add(DAILY, series=sid, value=value)
        legs.append(
            dict(
                series_id=sid,
                observation_date=DAY.isoformat(),
                revision=1,
                batch_id=bid,
                value=value,
                available_at=(STAMP + timedelta(seconds=1)).isoformat(),
                origin="us_treasury",
                state="observed",
            )
        )
    if broken:
        legs[0].update(broken)
    extra = dict(
        inputs=legs,
        cutoff=(STAMP + timedelta(seconds=2)).isoformat(),
        identity="MDF_derived_not_FRED_T10YIE",
    )
    db.add(
        DAILY,
        series="T10YIE",
        value="2.45",
        origin="mdf_derived",
        extra=extra,
        observed=STAMP + timedelta(seconds=3),
        available=STAMP + timedelta(seconds=4),
    )
    # Later revisions are visible at lookup cutoff, but were NOT inputs to
    # this retained derived revision and must never replace its original legs.
    db.add(
        DAILY,
        revision=2,
        value="9.99",
        observed=STAMP + timedelta(seconds=5),
        available=STAMP + timedelta(seconds=6),
    )


def test_treasury_manifest_expands_exact_persisted_legs_not_latest(db):
    treasury(db)
    fact = call(db, DAILY, series_id="T10YIE")
    derived = fact["derivation"]
    assert fact["value"] == derived["value"] == "2.45"
    assert derived["missing_reason"] is None
    assert derived["formula"] == "DGS10 - DFII10"
    assert [x["revision"] for x in derived["inputs"]] == [1, 1]
    assert [x["value"] for x in derived["inputs"]] == ["4.20", "1.75"]
    assert derived["cutoff"] == (STAMP + timedelta(seconds=2)).isoformat()
    assert fact["originals"][0]["role"] == "derivation_manifest"
    assert len(fact["originals"]) == 4  # shared identical synthetic raw/meta dedup


@pytest.mark.parametrize(
    "broken",
    [
        {"revision": None},
        {"batch_id": "not-the-original-batch"},
        {"value": "9.99"},
        {"origin": "fred"},
        {"observation_date": "2026-11-24"},
        {"available_at": (STAMP + timedelta(seconds=7)).isoformat()},
    ],
)
def test_treasury_unproven_leg_fails_evidence_even_if_manifest_digest_matches(
    db, broken
):
    treasury(db, broken=broken)
    fact = call(db, DAILY, series_id="T10YIE")
    assert fact["derivation"]["value"] is None
    assert (
        fact["derivation"]["missing_reason"] == "persisted_derivation_inputs_mismatch"
    )
    report = evidence_report(
        fact,
        verify=True,
        garage_get=lambda locator, sha: (
            b"synthetic response"
            if sha == digest(b"synthetic response")
            else b"synthetic metadata"
        ),
    )
    assert any(x["verification"] == "metadata_missing" for x in report["originals"])


def test_financial_pending_agrees_with_existing_project_instead_of_stale_value(db):
    bid = db.add(DAILY)
    db.add(DAILY, revision=2, available=None)
    snapshot = dict(
        values=[
            (
                "DGS10",
                DAY,
                1,
                Decimal("12.3400"),
                {},
                bid,
                STAMP,
                STAMP + timedelta(seconds=1),
                None,
                None,
                "us_treasury",
                {},
                None,
            )
        ],
        batches=[],
        attempts=[],
        pending=[("DGS10", DAY)],
        ranges=[],
        cutoff=STAMP + timedelta(hours=1),
        basis="available",
    )
    row = project(snapshot, ("DGS10",), DAY.isoformat(), DAY.isoformat())["rows"][0]
    assert row["state"] == "commit_pending" and row["revision"] is None
    assert call(db, DAILY) is None


def m3_capture():
    snapshots = []
    for category, kind, value in (
        ("MDM", "NO", "123.450"),
        ("NXA", "NO", "67"),
        ("NXA", "VS", "40"),
    ):
        raw = json.dumps(
            [list(HEADERS), [kind, "0", "yes", category, value, "no", "2026-10", "1"]]
        ).encode()
        snapshots.append(
            parse_response(
                raw,
                M3Request("m3", category, "2026-10", "2026-10", kind),
                obtained_at=STAMP,
            )
        )
    return M3Batch(tuple(snapshots))


def test_m3_verifies_real_embedded_provider_bytes_not_envelope_digest(db):
    batch = m3_capture()
    snapshot = batch.snapshots[0]
    db.add(
        M3,
        raw=batch.raw,
        batch_id=batch.identity,
        value="123.450",
        extra=dict(
            raw_sha256=snapshot.raw_sha256,
            source_pointer=snapshot.cells[0].source_pointer,
            category_code="MDM",
            data_type_code="NO",
            time_slot_id="0",
        ),
    )
    fact = call(db, M3)
    original = fact["originals"][1]
    assert original["sha256"] == digest(snapshot.raw) != fact["originals"][0]["sha256"]
    assert original["container"]["sha256"] == batch.identity
    assert original["selector"]["retained_source_pointer"] == "/rows/1/cell_value"
    transport = Mock(return_value=(200, batch.raw))
    get = m3_archive_reader(
        GarageCredentials("synthetic", "synthetic"), transport=transport
    )
    report = evidence_report(fact, verify=True, garage_get=get)
    assert [x["verification"] for x in report["originals"]] == ["verified", "verified"]
    assert [x["verified_bytes"] for x in report["originals"]] == [
        len(batch.raw),
        len(snapshot.raw),
    ]
    transport.assert_called_once()
    assert transport.call_args.args[0] == "GET"


@pytest.mark.parametrize(
    "status,body,verification",
    [
        (404, b"", "original_unavailable"),
        (200, b"tampered", "original_unavailable"),
    ],
)
def test_archive_absence_and_container_corruption_are_classified(
    db, status, body, verification
):
    batch = m3_capture()
    db.add(M3, raw=batch.raw, extra={"raw_sha256": batch.snapshots[0].raw_sha256})
    get = m3_archive_reader(
        GarageCredentials("synthetic", "synthetic"),
        transport=Mock(return_value=(status, body)),
    )
    report = evidence_report(call(db, M3), verify=True, garage_get=get)
    assert all(x["verification"] == verification for x in report["originals"])


def test_archive_reader_rejects_other_capabilities_without_get():
    transport = Mock()
    get = m3_archive_reader(
        GarageCredentials("synthetic", "synthetic"), transport=transport
    )
    for locator, sha in (
        ("https://provider.invalid/original", "a" * 64),
        (
            f"mdf-s3://{lineage.BUCKET}/macro/bls-cpi/r1/{'a' * 64}/raw-response.bin",
            "a" * 64,
        ),
        (
            f"mdf-s3://{lineage.BUCKET}/macro/claims-timeseries/r1/"
            f"{'a' * 64}/raw-response.bin",
            "b" * 64,
        ),
    ):
        with pytest.raises(ValueError):
            get(locator, sha)
    transport.assert_not_called()


@pytest.mark.parametrize("family", lineage.ROUTES)
def test_missing_metadata_is_not_replaced_with_snapshot_or_run_time(db, family):
    db.add(family, raw_sha="", locator="")
    fact = call(db, family)
    assert fact["originals_state"] == (
        "partial_original_metadata" if family == DAILY else "no_original_metadata"
    )
    get = Mock(return_value=b"synthetic metadata")
    report = evidence_report(fact, verify=True, garage_get=get)
    assert any(x["verification"] == "metadata_missing" for x in report["originals"])
    assert fact["received_at"] is None
    assert not any(
        x["representation"] == "canonical_snapshot" for x in fact["originals"]
    )


@pytest.mark.parametrize(
    "route",
    [
        ["claims-weekly", "ICSA", "2026-11-21"],
        ["m3-capital-goods", "m3", M3_ID, "2026-10"],
        ["financial-daily", "DGS10", "2026-11-25"],
    ],
)
def test_public_cli_dispatch_and_read_only_boundary(db, monkeypatch, capsys, route):
    db.add(route[0], extra={"raw_sha256": "a" * 64})
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(db))
    at = ["--as-of", (STAMP + timedelta(hours=1)).isoformat(), *route]
    assert cli.main(at) == 0
    assert (
        db.statements[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    fact = json.loads(capsys.readouterr().out)
    assert fact["state"] == "found"
    assert all(x["verification"] == "not_checked" for x in fact["originals"])
    before = datetime.fromisoformat(fact["available_at"]) - timedelta(microseconds=1)
    assert cli.main(["--as-of", before.isoformat(), *route]) == 1
    assert json.loads(capsys.readouterr().out) == {"state": "not_available"}


@pytest.mark.parametrize(
    "changes",
    [
        {"revision": 0},
        {"revision": True},
        {"revision": -1},
        {"cutoff": "2026-12-01T12:00:00"},
    ],
)
def test_invalid_revision_or_naive_cutoff_fails_before_query(db, changes):
    with pytest.raises(ValueError):
        call(db, CLAIMS, **changes)
    assert not db.statements


def test_invalid_business_keys_are_rejected_without_queries(db):
    for family, changes in (
        (CLAIMS, {"week_ending": "2026-11-20"}),
        (M3, {"dataset": "other"}),
        (M3, {"month": "2026-10-02"}),
        (DAILY, {"series_id": "unknown"}),
        (DAILY, {"metric": "basis_points"}),
    ):
        with pytest.raises(ValueError):
            call(db, family, **changes)
    assert not db.statements


def test_m3_envelope_alone_does_not_satisfy_provider_original_verification(db):
    db.add(M3)
    fact = call(db, M3)
    assert fact["originals_state"] == "partial_original_metadata"
    report = evidence_report(
        fact, verify=True, garage_get=lambda locator, sha: b"synthetic response"
    )
    assert [x["verification"] for x in report["originals"]] == [
        "verified",
        "metadata_missing",
    ]


def test_fred_t10yie_remains_fred_instead_of_becoming_treasury_derivation(db):
    db.add(
        DAILY,
        series="T10YIE",
        origin="fred",
        extra={"realtime_start": "2026-11-26", "realtime_precision": "date"},
    )
    fact = call(db, DAILY, series_id="T10YIE")
    assert "derivation" not in fact
    assert fact["source_fields"]["realtime_start"] == "2026-11-26"
    assert fact["originals"][0]["role"] == "provider_original"
    assert len(db.statements) == 1


def test_shared_cli_uses_evidence_report_and_exit_contract(db, monkeypatch, capsys):
    db.add(CLAIMS)
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(db))
    argv = [
        "--as-of",
        (STAMP + timedelta(hours=1)).isoformat(),
        CLAIMS,
        "ICSA",
        WEEK.isoformat(),
    ]
    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert (
        report["state"] == "found"
        and report["originals"][0]["verification"] == "not_checked"
    )
    monkeypatch.setattr(cli, "garage_reader", lambda asset: lambda locator, sha: None)
    assert cli.main(["--verify-originals", *argv]) == 3
    assert (
        json.loads(capsys.readouterr().out)["originals"][0]["verification"]
        == "original_unavailable"
    )
    assert (
        cli.main(["--as-of", STAMP.isoformat(), CLAIMS, "ICSA", WEEK.isoformat()]) == 1
    )
    assert json.loads(capsys.readouterr().out)["state"] == "not_available"


@pytest.mark.parametrize("revision", ["0", "-1", "bad"])
def test_cli_invalid_revision_is_an_argument_error(revision):
    with pytest.raises(SystemExit) as error:
        cli.parser().parse_args(
            [
                "--as-of",
                STAMP.isoformat(),
                CLAIMS,
                "ICSA",
                WEEK.isoformat(),
                "--revision",
                revision,
            ]
        )
    assert error.value.code == 2


def test_verified_zero_denominator_is_a_proven_record_not_archive_failure(
    db, monkeypatch, capsys
):
    db.add(CLAIMS)
    db.add(CLAIMS, period=WEEK - timedelta(weeks=1), value="0")
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(db))
    monkeypatch.setattr(
        cli,
        "garage_reader",
        lambda asset: lambda locator, sha: b"synthetic response",
    )
    assert (
        cli.main(
            [
                "--as-of",
                (STAMP + timedelta(hours=1)).isoformat(),
                "--verify-originals",
                CLAIMS,
                "ICSA",
                WEEK.isoformat(),
                "--metric",
                "weekly_change_ratio",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["derivation"]["missing_reason"] == "zero_denominator"
    assert all(x["verification"] == "verified" for x in report["originals"])
