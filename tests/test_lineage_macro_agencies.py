"""Synthetic offline SQL histories; no DEV connection, credentials or provider."""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from market_data_foundation.historical import lineage_macro_agencies as lineage
from market_data_foundation.historical.record_lineage import evidence_report
from scripts import mdf_record_lineage as cli

OBSERVED = datetime(2026, 11, 1, 12, tzinfo=UTC)
AVAILABLE = OBSERVED + timedelta(seconds=1)
LATER = AVAILABLE + timedelta(days=1)
RAW = b'{"synthetic":"retained bytes, not a live-provider fixture"}'
SHA = hashlib.sha256(RAW).hexdigest()
CASES = (
    ("bls-ppi", "WPSFD4", date(2026, 9, 1)),
    ("bls-employment", "CES0000000001", date(2026, 9, 1)),
    ("bls-jolts", "JTS000000000000000JOL", date(2026, 9, 1)),
    ("bea-pce", "DPCERG", date(2026, 9, 1)),
    ("bea-consumption-income", "DPCERC", date(2026, 9, 1)),
    ("bea-gdp", "A191RX", date(2026, 7, 1)),
)


def _schema(route):
    family = lineage.ROUTES[route]
    return lineage.GDP_SCHEMA if family == "gdp" else lineage.PROFILES[family].schema


def _args(case=CASES[0], *, cutoff=AVAILABLE, revision=None, verify=False):
    route, sid, period = case
    return SimpleNamespace(
        asset=route,
        series_id=sid,
        quarter=period,
        month=period,
        as_of=cutoff,
        revision=revision,
        verify_originals=verify,
        archive_root=[],
    )


def _encoded(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


class _Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is None:
            return None
        values = []
        for (name, *_), value in zip(self.cursor.description, row, strict=True):
            if value is not None:
                if name in {"observed_at", "available_at"}:
                    value = datetime.fromisoformat(value)
                elif name in {"month", "quarter"}:
                    value = date.fromisoformat(value)
                elif name in {"provider_extra", "footnotes"}:
                    value = json.loads(value)
            values.append(value)
        return tuple(values)


class History:
    """Execute the selection predicates in SQLite, translating only bind syntax.

    Numeric cells use TEXT here so the test engine cannot silently round them.
    The production SQL goes to PostgreSQL NUMERIC via the existing row decoder.
    """

    autocommit = True

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.commands = []
        for route in lineage.ROUTES:
            schema = _schema(route)
            self.db.execute(f"ATTACH DATABASE ':memory:' AS {schema}")
            self.db.execute(
                f"CREATE TABLE {schema}.batches (batch_id TEXT PRIMARY KEY,"
                "raw_sha256 TEXT,observed_at TEXT,provider_attempts INTEGER)"
            )
            self.db.execute(
                f"CREATE TABLE {schema}.revisions (series_id TEXT,month TEXT,"
                "quarter TEXT,revision INTEGER,observed_at TEXT,batch_id TEXT,"
                "value TEXT,index_value TEXT,provider_extra TEXT,footnotes TEXT,"
                "bls_pct_1m TEXT,bls_pct_3m TEXT,bls_pct_6m TEXT,bls_pct_12m TEXT,"
                "bea_pct_1m TEXT,available_at TEXT,version_status TEXT,"
                "evidence_url TEXT)"
            )

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, parameters=None):
        self.commands.append((sql, parameters))
        if sql.startswith("SET TRANSACTION"):
            return None
        sql = sql.replace("::integer", "")
        sql = re.sub(r"%\((\w+)\)s", r":\1", sql)
        return _Cursor(
            self.db.execute(sql, {k: _encoded(v) for k, v in parameters.items()})
        )

    def add(
        self,
        case=CASES[0],
        *,
        value="123.450",
        revision=1,
        available=AVAILABLE,
        observed=OBSERVED,
        status="active",
        sha=SHA,
        batch=None,
        **extra,
    ):
        route, sid, period = case
        schema = _schema(route)
        batch = batch or f"synthetic-batch-{sid}-{period}-{revision}"
        self.db.execute(
            f"INSERT OR IGNORE INTO {schema}.batches VALUES (?,?,?,?)",
            (batch, sha, _encoded(observed), 1),
        )
        values = dict(
            series_id=sid,
            month=period,
            quarter=period,
            revision=revision,
            observed_at=observed,
            batch_id=batch,
            value=value,
            index_value=value,
            provider_extra={},
            footnotes=[],
            available_at=available,
            version_status=status,
            evidence_url="https://example.invalid/withdrawal"
            if status == "withdrawn"
            else None,
        )
        values.update(extra)
        self.db.execute(
            f"INSERT INTO {schema}.revisions ({','.join(values)}) "
            f"VALUES ({','.join('?' for _ in values)})",
            tuple(_encoded(v) for v in values.values()),
        )
        return batch


@pytest.fixture
def history():
    store = History()
    yield store
    store.db.close()


@pytest.mark.parametrize("case", CASES)
def test_six_live_bindings_first_availability_and_fixed_revisions(history, case):
    batch = history.add(case, value="123.450")
    history.add(case, value="124.001", revision=2, observed=LATER, available=LATER)
    assert (
        lineage.lookup(
            history, _args(case, cutoff=AVAILABLE - timedelta(microseconds=1))
        )
        is None
    )
    first = lineage.lookup(history, _args(case))
    assert first["value"] == "123.450"
    assert first["revision"] == 1
    assert first["batch_id"] == batch
    assert first["available_at"] == AVAILABLE.isoformat()
    assert first["publication_id"] is None
    assert first["received_at"] is None
    assert first["job_id"] is None
    assert first["batch"]["observed_at"] == OBSERVED
    assert lineage.lookup(history, _args(case, cutoff=AVAILABLE, revision=2)) is None
    assert lineage.lookup(history, _args(case, cutoff=LATER))["revision"] == 2
    assert (
        lineage.lookup(history, _args(case, cutoff=LATER, revision=1))["value"]
        == "123.450"
    )
    assert all("latest" not in sql for sql, _ in history.commands)


@pytest.mark.parametrize("case", CASES)
def test_pending_revision_barrier_is_per_business_key_and_cutoff(history, case):
    route, sid, period = case
    history.add(case)
    history.add(case, revision=2, available=None, observed=LATER)
    assert lineage.lookup(history, _args(case))["revision"] == 1
    assert lineage.lookup(history, _args(case, cutoff=LATER)) is None
    assert (
        lineage.lookup(history, _args(case, cutoff=LATER, revision=1))["revision"] == 1
    )
    other_period = (route, sid, period.replace(year=2025))
    history.add(other_period, value="99.00")
    assert (
        lineage.lookup(history, _args(other_period, cutoff=LATER))["value"] == "99.00"
    )


def test_same_id_namespace_never_uses_another_family(history):
    history.add(CASES[0])
    assert lineage.lookup(history, _args(CASES[1])) is None
    bad = _args(CASES[0])
    bad.series_id = "CUSR0000SA0"
    with pytest.raises(ValueError, match="series_unsupported"):
        lineage.lookup(history, bad)


@pytest.mark.parametrize("case", CASES[:3])
def test_bls_original_bytes_and_exact_row_selector(history, case):
    history.add(case, value="0" if "jolts" in case[0] else "123.450")
    fact = lineage.lookup(history, _args(case))
    original = fact["originals"][0]
    profile = lineage.PROFILES[lineage.ROUTES[case[0]]]
    assert (
        original["locator"]
        == f"mdf-s3://mdf-artifacts/{profile.raw_prefix}{SHA}/raw-response.bin"
    )
    assert original["selector"] == dict(seriesID=case[1], year="2026", period="M09")
    assert original["role"] == "provider_original"
    assert fact["retained_materials"] == []
    get = Mock(return_value=RAW)
    assert (
        evidence_report(fact, verify=True, garage_get=get)["originals"][0][
            "verification"
        ]
        == "verified"
    )


@pytest.mark.parametrize("case", CASES[3:])
def test_bea_retains_projection_without_claiming_authenticated_original(history, case):
    history.add(case, bea_pct_1m="0.50" if case[0] == "bea-pce" else None)
    fact = lineage.lookup(history, _args(case))
    assert fact["original_metadata_status"] == "projection_only"
    assert fact["originals"][0]["locator"] is None
    assert fact["originals"][0]["sha256"] is None
    assert "exact_http_original_not_retained" in fact["gaps"]
    material = fact["retained_materials"][0]
    assert material["exact_original_retained"] is False
    assert material["role"] == "credential_free_results_projection"
    checked = evidence_report(fact, verify=True, garage_get=Mock(return_value=RAW))
    assert checked["originals"][0]["verification"] == "metadata_missing"
    if case[0] == "bea-pce":
        assert material["selector"] == [
            dict(
                container="/Results/Data",
                TableName="T20804",
                LineNumber="1",
                SeriesCode="DPCERG",
                TimePeriod="2026M09",
                field="DataValue",
            ),
            dict(
                container="/official_mom/Results/Data",
                TableName="T20807",
                LineNumber="1",
                SeriesCode="DPCERGM",
                TimePeriod="2026M09",
                field="DataValue",
            ),
        ]
    elif case[0] == "bea-gdp":
        assert (
            material["locator"]
            == f"mdf-s3://mdf-artifacts/macro/gdp-timeseries/r1/{SHA}/raw-response.bin"
        )
        assert material["selector"]["TimePeriod"] == "2026Q3"
        assert fact["estimate_kind"] == "unknown"
        assert fact["event_binding_status"] == "unconfirmed"


def test_consumption_second_table_and_saving_rate_are_distinct(history):
    real = ("bea-consumption-income", "DPCERX", date(2026, 9, 1))
    history.add(real, value="16781343.000")
    fact = lineage.lookup(history, _args(real))
    assert fact["metadata"]["value_unit"] == "million_chained_2017_USD"
    assert (
        fact["retained_materials"][0]["selector"]["container"]
        == "/second_table/Results/Data"
    )
    saving = (real[0], "A072RC", real[2])
    history.add(saving, value="0")
    history.add((saving[0], saving[1], date(2026, 8, 1)), value="-0.25")
    result = lineage.lookup(history, _args(saving))
    assert result["calculations"]["change_1m_percentage_points"]["value"] == "0.25"
    assert set(result["calculations"]) == {
        "change_1m_percentage_points",
        "change_12m_percentage_points",
    }


@pytest.mark.parametrize("case", CASES)
def test_missing_digest_preserves_business_fact_without_making_a_locator(history, case):
    history.add(case, sha=None)
    fact = lineage.lookup(history, _args(case))
    assert fact["revision"] == 1
    assert "no_original_metadata" in fact["gaps"]
    assert fact["originals"][0]["locator"] is None
    assert fact["retained_materials"] == []


def test_withdrawal_is_visible_and_only_manifest_is_evidence(history):
    history.add(value="123.00")
    history.add(
        revision=2, status="withdrawn", value=None, observed=LATER, available=LATER
    )
    result = lineage.lookup(history, _args(cutoff=LATER))
    assert result["version_status"] == "withdrawn"
    assert result["availability"] == "withdrawn"
    assert result["originals"][0]["selector"] == "/evidence_url"
    assert result["originals"][0]["role"] == "withdrawal_manifest"
    assert all(c["value"] is None for c in result["calculations"].values())


def test_fixed_current_revision_uses_latest_operands_at_same_cutoff(history):
    current = CASES[0]
    previous = (current[0], current[1], date(2026, 8, 1))
    history.add(current, value="110", revision=2)
    history.add(previous, value="90", revision=1)
    history.add(previous, value="100", revision=3, available=AVAILABLE)
    history.add(previous, value="50", revision=4, observed=LATER, available=LATER)
    result = lineage.lookup(history, _args(current, revision=2))
    assert result["calculations"]["change_1m_ratio"]["value"] == "0.1000"
    assert result["calculations"]["mom_pct"]["value"] == "10.00"
    operand = next(p for p in result["operands"] if p)
    assert operand["revision"] == 3
    assert operand["batch_id"].endswith("-3")
    assert operand["originals"][0] in result["originals"]
    assert len(result["operands"]) == 4  # 1/3/6/12 month endpoints, deduplicated.


@pytest.mark.parametrize(
    ("case", "value", "previous", "metric", "expected"),
    [
        (CASES[1], "159044", "159015", "net_change_1m_thousand_jobs", "29"),
        (
            ("bls-employment", "LNS14000000", CASES[1][2]),
            "4.2",
            "4.1",
            "change_1m_percentage_points",
            "0.1",
        ),
        (
            ("bls-employment", "CES0500000002", CASES[1][2]),
            "34.30",
            "34.20",
            "change_1m_hours",
            "0.10",
        ),
        (CASES[2], "0", "1", "change_1m_level", "-1"),
        (
            ("bls-jolts", "JTS000000000000000JOR", CASES[2][2]),
            "4.3",
            "4.1",
            "change_1m_percentage_points",
            "0.2",
        ),
        (CASES[3], "132.257", "131.611", "change_1m_ratio", "0.0049"),
        (CASES[5], "24611077", "24405377", "change_1q_ratio", "0.0084"),
    ],
)
def test_native_units_and_shared_decimal_precision(
    history, case, value, previous, metric, expected
):
    history.add(case, value=value)
    comparison = case[2].replace(month=4 if case[0] == "bea-gdp" else 8)
    history.add((case[0], case[1], comparison), value=previous)
    result = lineage.lookup(history, _args(case))
    assert result["calculations"][metric]["value"] == expected


def test_gdp_null_source_metadata_stays_on_its_available_revision(history):
    case = ("bea-gdp", "A019RY", date(2040, 7, 1))
    official_null = {
        "bea": {"DataValue": "(NA)"},
        "retained_notes": [{"NoteText": "Synthetic source note"}],
        "source_missing_reason": "official_null",
    }
    numeric = {
        "bea": {"DataValue": "21.25"},
        "retained_notes": [],
        "source_missing_reason": None,
    }
    history.add(case, value=None, provider_extra=official_null)
    history.add(
        case,
        value="21.25",
        revision=2,
        observed=LATER,
        available=LATER,
        provider_extra=numeric,
    )
    assert (
        lineage.lookup(
            history, _args(case, cutoff=AVAILABLE - timedelta(microseconds=1))
        )
        is None
    )
    at_release = lineage.lookup(history, _args(case))
    pinned = lineage.lookup(history, _args(case, cutoff=LATER, revision=1))
    for fact in (at_release, pinned):
        assert fact["value"] is None
        assert fact["availability"] == "source_unavailable"
        assert fact["provider_extra"] == official_null
    latest = lineage.lookup(history, _args(case, cutoff=LATER))
    assert latest["value"] == "21.25"
    assert latest["provider_extra"] == numeric


def test_official_gdp_contribution_is_not_recomputed_or_scaled(history):
    case = ("bea-gdp", "A019RY", date(2026, 7, 1))
    history.add(case, value="-3.320000000000000000000000000001")
    result = lineage.lookup(history, _args(case))
    assert result["value"] == "-3.320000000000000000000000000001"
    assert result["calculations"] == {}
    assert result["metadata"]["value_unit"] == "percentage_points"


@pytest.mark.parametrize(
    "unavailable", ["zero", "null", "withdrawn", "pending", "absent"]
)
def test_unavailable_or_zero_comparison_does_not_invent_derived_value(
    history, unavailable
):
    history.add(CASES[2], value="0")
    previous = (CASES[2][0], CASES[2][1], date(2026, 8, 1))
    if unavailable != "absent":
        history.add(
            previous,
            value="0"
            if unavailable == "zero"
            else None
            if unavailable in {"null", "withdrawn"}
            else "10",
            status="withdrawn" if unavailable == "withdrawn" else "active",
        )
    if unavailable == "pending":
        history.add(previous, revision=2, available=None, observed=AVAILABLE)
    result = lineage.lookup(history, _args(CASES[2]))
    change = result["calculations"]["change_1m_ratio"]
    assert change["value"] is None
    assert change["reason"] == (
        "zero_denominator"
        if unavailable == "zero"
        else "same_cutoff_endpoint_unavailable"
    )
    if unavailable == "zero":
        assert result["calculations"]["change_1m_level"]["value"] == "0"


def test_pce_official_percent_and_annualized_derivation_have_separate_lineage(history):
    history.add(CASES[3], value="110", bea_pct_1m="0.5")
    history.add((CASES[3][0], CASES[3][1], date(2026, 6, 1)), value="100")
    result = lineage.lookup(history, _args(CASES[3]))
    assert result["provider_calculations"]["bea_pct_1m"] == "0.5"
    assert result["calculations"]["annualized_3m_ratio"]["value"] == "0.4641"
    assert result["calculations"]["annualized_3m_ratio"]["exponent"] == 4


def test_invalid_cutoff_revision_and_period_fail_before_sql(history):
    for field, value in [
        ("as_of", OBSERVED.replace(tzinfo=None)),
        ("revision", 0),
        ("revision", True),
        ("month", date(2026, 9, 2)),
    ]:
        args = _args()
        setattr(args, field, value)
        with pytest.raises(ValueError):
            lineage.lookup(history, args)
    args = _args(CASES[5])
    args.quarter = date(2026, 8, 1)
    with pytest.raises(ValueError):
        lineage.lookup(history, args)
    assert history.commands == []


def test_route_registration_preserves_shared_global_options_and_real_keys():
    parser = cli.parser()
    for case in CASES:
        period = "2026-Q3" if case[0] == "bea-gdp" else "2026-09"
        args = parser.parse_args(
            [
                "--as-of",
                AVAILABLE.isoformat(),
                "--verify-originals",
                case[0],
                case[1],
                period,
                "--revision",
                "2",
            ]
        )
        assert args.asset == case[0]
        assert args.verify_originals is True
        assert args.revision == 2
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["--as-of", AVAILABLE.isoformat(), "bea-gdp", "A191RX", "2026-09"]
        )
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--as-of",
                AVAILABLE.isoformat(),
                "bls-ppi",
                "WPSFD4",
                "2026-09",
                "--revision",
                "0",
            ]
        )


@pytest.mark.parametrize(("case", "exit_code"), [(CASES[0], 0), (CASES[3], 3)])
def test_public_cli_preserves_original_and_projection_verification(
    history, case, exit_code, monkeypatch, capsys
):
    history.add(case)
    getter = Mock(return_value=RAW)
    archive = Mock(return_value=getter)
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(history))
    monkeypatch.setattr(cli, "garage_reader", archive)
    route = [case[0], case[1], case[2].strftime("%Y-%m"), "--revision", "1"]
    at = ["--as-of", AVAILABLE.isoformat(), "--verify-originals", *route]
    assert cli.main(at) == exit_code
    evidence = json.loads(capsys.readouterr().out)
    assert evidence["state"] == "found"
    archive.assert_called_once_with(evidence["asset"])
    getter.assert_called_once()
    assert (
        history.commands[0][0]
        == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    if exit_code == 0:
        assert evidence["originals"][0]["verification"] == "verified"
    else:
        assert evidence["originals"][0]["verification"] == "metadata_missing"
        assert evidence["retained_materials"][0]["verification"] == "verified"
        assert evidence["retained_materials"][0]["exact_original_retained"] is False
    before = (AVAILABLE - timedelta(microseconds=1)).isoformat()
    assert cli.main(["--as-of", before, *route]) == 1
    assert json.loads(capsys.readouterr().out) == {"state": "not_available"}
