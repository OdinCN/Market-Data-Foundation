import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest

from market_data_foundation.historical.census_retail import HEADERS
from market_data_foundation.historical.census_retail_timeseries_source import (
    parse_range_response,
)
from market_data_foundation.historical.lineage_macro import (
    lookup_macro,
    lookup_retail,
)

MONTH = date(2026, 10, 1)
OBSERVED = datetime(2026, 11, 18, 14, 30, tzinfo=UTC)
AVAILABLE = OBSERVED + timedelta(seconds=1)
BATCH = "b" * 64
RETAIL_LOCATOR = f"/mdf/artifacts/retail-replay/{BATCH}.json"
SERIES = "CUSR0000SA0"
CPI_RAW = (
    b'{"status":"REQUEST_SUCCEEDED","Results":{"series":[{"seriesID":"CUSR0000SA0",'
    b'"data":[{"year":"2026","period":"M10","value":"321.1"}]}]}}\n'
)


def _connection(row):
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = row
    return connection


def _retail(connection, *, cutoff=AVAILABLE, revision=None):
    return lookup_retail(
        connection,
        month="2026-10",
        category_code="44X72",
        data_type_code="SM",
        cutoff=cutoff,
        revision=revision,
    )


def _cpi(connection, *, cutoff=AVAILABLE, revision=None):
    return lookup_macro(
        connection,
        family="cpi",
        series_id=SERIES,
        month=MONTH,
        cutoff=cutoff,
        revision=revision,
    )


def _assert_query(connection, schema, parameters):
    connection.execute.assert_called_once()
    sql, actual = connection.execute.call_args.args
    assert f"FROM {schema}.revisions AS r" in sql
    assert f"JOIN {schema}.batches AS b USING (batch_id)" in sql
    assert "r.available_at <= %(cutoff)s" in sql
    assert "(%(revision)s::integer IS NULL OR r.revision = %(revision)s)" in sql
    assert "ORDER BY r.revision DESC LIMIT 1" in " ".join(sql.split())
    assert actual == parameters
    return sql


def test_retail_reuses_cell_pointer_and_pg_hash_of_envelope_member():
    raw = json.dumps(
        [
            HEADERS,
            ["44X72", "SM", "yes", "742301", "no", "2026-10", "1"],
            ["441", "SM", "yes", "非公開", "no", "2026-10", "1"],
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    envelope = json.dumps(
        {"raw": raw.decode("utf-8"), "observed_at": OBSERVED.isoformat(), "attempts": 1}
    ).encode("utf-8")
    cell = next(
        cell
        for cell in parse_range_response(raw, "2026-10", "2026-10")
        if cell.key == ("2026-10", "44X72", "SM")
    )
    connection = _connection(
        (
            MONTH,
            "44X72",
            "SM",
            2,
            BATCH,
            OBSERVED,
            AVAILABLE,
            cell.source_pointer,
            cell.raw_sha256,
            cell.raw_sha256,
            RETAIL_LOCATOR,
        )
    )

    result = _retail(connection, cutoff=AVAILABLE.isoformat(), revision=2)

    sql = _assert_query(
        connection,
        "mdf_retail_timeseries_dev_r1",
        dict(
            month=MONTH,
            category_code="44X72",
            data_type_code="SM",
            cutoff=AVAILABLE,
            revision=2,
        ),
    )
    assert "r.month = %(month)s" in sql
    assert "r.category_code = %(category_code)s" in sql
    assert "r.data_type_code = %(data_type_code)s" in sql
    original = result["originals"][0]
    assert result == {
        "asset": "mdf.macro.census.retail",
        "key": {"month": MONTH, "category_code": "44X72", "data_type_code": "SM"},
        "revision": 2,
        "publication_id": None,
        "batch_id": BATCH,
        "observed_at": OBSERVED,
        "received_at": None,
        "available_at": AVAILABLE,
        "originals": [
            {
                "backend": "local",
                "locator": RETAIL_LOCATOR,
                "sha256": hashlib.sha256(
                    json.loads(envelope)["raw"].encode()
                ).hexdigest(),
                "selector": "/1/3",
                "role": "provider_original",
                "representation": "retail_raw",
            }
        ],
    }
    assert original["sha256"] != hashlib.sha256(envelope).hexdigest()


@pytest.mark.parametrize(
    ("row_sha", "locator"),
    [
        ("c" * 64, RETAIL_LOCATOR),
        ("a" * 64, f"/mdf/artifacts/../{BATCH}.json"),
        ("a" * 64, f"/mdf/elsewhere/{BATCH}.json"),
        ("a" * 64, f"/mdf/artifacts/{'c' * 64}.json"),
    ],
)
def test_retail_keeps_revision_without_matching_batch_material(row_sha, locator):
    connection = _connection(
        (
            MONTH,
            "44X72",
            "SM",
            2,
            BATCH,
            OBSERVED,
            AVAILABLE,
            "/1/3",
            row_sha,
            "a" * 64,
            locator,
        )
    )
    result = _retail(connection)
    assert result["batch_id"] == BATCH
    assert result["revision"] == 2
    assert result["originals"] == []


def test_missing_census_row_keeps_response_with_null_selector():
    sha = "a" * 64
    connection = _connection(
        (
            MONTH,
            "44X72",
            "SM",
            2,
            BATCH,
            OBSERVED,
            AVAILABLE,
            None,
            sha,
            sha,
            RETAIL_LOCATOR,
        )
    )
    assert _retail(connection)["originals"][0]["selector"] is None


def test_cpi_readback_uses_existing_garage_store_and_source_selector():
    sha = hashlib.sha256(CPI_RAW).hexdigest()
    connection = _connection(
        (MONTH, SERIES, 1, BATCH, OBSERVED, AVAILABLE, "active", sha)
    )
    result = _cpi(connection)
    sql = _assert_query(
        connection,
        "mdf_cpi_timeseries_dev_r1",
        dict(month=MONTH, series_id=SERIES, cutoff=AVAILABLE, revision=None),
    )
    assert "r.series_id = %(series_id)s" in sql
    assert "r.month = %(month)s" in sql
    assert result == {
        "asset": "mdf.macro.bls.cpi.headlines",
        "key": {"series_id": SERIES, "month": MONTH},
        "revision": 1,
        "publication_id": None,
        "batch_id": BATCH,
        "observed_at": OBSERVED,
        "received_at": None,
        "available_at": AVAILABLE,
        "originals": [
            {
                "backend": "garage",
                "locator": (
                    "mdf-s3://mdf-artifacts/cpi-timeseries/dev-r1/sha256/"
                    f"{sha}/raw-response.bin"
                ),
                "sha256": sha,
                "selector": {"seriesID": SERIES, "year": "2026", "period": "M10"},
                "role": "provider_original",
                "representation": "bytes",
            }
        ],
    }
    assert "pending.observed_at <= %(cutoff)s" in sql
    assert "pending.available_at IS NULL" in sql


def test_cpi_withdrawn_revision_carries_manifest_evidence():
    connection = _connection(
        (MONTH, SERIES, 2, BATCH, OBSERVED, AVAILABLE, "withdrawn", "a" * 64)
    )
    result = _cpi(connection, revision=2)
    assert result["revision"] == 2
    assert result["available_at"] == AVAILABLE
    assert result["originals"][0]["role"] == "withdrawal_manifest"
    assert result["originals"][0]["selector"] == "/evidence_url"
    sql, parameters = connection.execute.call_args.args
    assert sql.count("version_status") == 1  # Selected, never used to skip withdrawal.
    assert parameters["revision"] == 2


@pytest.mark.parametrize("lookup", [_retail, _cpi])
def test_revision_absent_at_cutoff_does_not_retry_or_fall_back(lookup):
    connection = _connection(None)
    cutoff = AVAILABLE - timedelta(microseconds=1)
    assert lookup(connection, cutoff=cutoff, revision=2) is None
    connection.execute.assert_called_once()
    assert connection.execute.call_args.args[1]["cutoff"] == cutoff


def test_macro_validates_binding_and_aware_cutoff_before_sql():
    connection = _connection(None)
    with pytest.raises(ValueError, match="family_unsupported"):
        lookup_macro(
            connection, family="pce", series_id=SERIES, month=MONTH, cutoff=AVAILABLE
        )
    with pytest.raises(ValueError, match="aware_cutoff_required"):
        _cpi(connection, cutoff=AVAILABLE.replace(tzinfo=None))
    connection.execute.assert_not_called()
