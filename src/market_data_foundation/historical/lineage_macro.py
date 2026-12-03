"""Point-in-time lineage for Census MARTS and continuous BLS CPI revisions."""

import re
from datetime import date, datetime
from pathlib import PurePosixPath

from market_data_foundation.domain_contracts.macro import BLS_CPI_HEADLINES
from market_data_foundation.historical.bls_timeseries_profile import CPI_PROFILE
from market_data_foundation.historical.cpi_timeseries_store import raw_locator
from market_data_foundation.historical.retail_contract import CENSUS_RETAIL

_SHA256 = re.compile(r"[0-9a-f]{64}")

# Use the deployed retail schema. The store's default schema is for candidates.
_RETAIL_SQL = """
SELECT r.month, r.category_code, r.data_type_code, r.revision, r.batch_id,
       r.observed_at, r.available_at, r.source_pointer, r.raw_sha256,
       b.raw_sha256, b.raw_locator
FROM mdf_retail_timeseries_dev_r1.revisions AS r
JOIN mdf_retail_timeseries_dev_r1.batches AS b USING (batch_id)
WHERE r.month = %(month)s AND r.category_code = %(category_code)s
  AND r.data_type_code = %(data_type_code)s
  AND r.available_at <= %(cutoff)s
  AND (%(revision)s::integer IS NULL OR r.revision = %(revision)s)
  AND (%(revision)s::integer IS NOT NULL OR NOT EXISTS (
      SELECT 1 FROM mdf_retail_timeseries_dev_r1.revisions AS pending
      WHERE pending.month=r.month AND pending.category_code=r.category_code
        AND pending.data_type_code=r.data_type_code
        AND pending.revision > r.revision AND pending.available_at IS NULL
        AND pending.observed_at <= %(cutoff)s
  ))
ORDER BY r.revision DESC
LIMIT 1
"""

_CPI_SQL = f"""
SELECT r.month, r.series_id, r.revision, r.batch_id, r.observed_at,
       r.available_at, r.version_status, b.raw_sha256
FROM {CPI_PROFILE.schema}.revisions AS r
JOIN {CPI_PROFILE.schema}.batches AS b USING (batch_id)
WHERE r.month = %(month)s AND r.series_id = %(series_id)s
  AND r.available_at <= %(cutoff)s
  AND (%(revision)s::integer IS NULL OR r.revision = %(revision)s)
  AND (%(revision)s::integer IS NOT NULL OR NOT EXISTS (
      SELECT 1 FROM {CPI_PROFILE.schema}.revisions AS pending
      WHERE pending.month=r.month AND pending.series_id=r.series_id
        AND pending.revision > r.revision AND pending.available_at IS NULL
        AND pending.observed_at <= %(cutoff)s
  ))
ORDER BY r.revision DESC
LIMIT 1
"""


def _parameters(month, cutoff, revision):
    if isinstance(month, str):
        month = date.fromisoformat(month + "-01")
    if type(month) is not date or month.day != 1:
        raise ValueError("lineage_month_required")
    if isinstance(cutoff, str):
        cutoff = datetime.fromisoformat(cutoff)
    if not isinstance(cutoff, datetime) or cutoff.utcoffset() is None:
        raise ValueError("lineage_aware_cutoff_required")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("lineage_positive_revision_required")
    return {"month": month, "cutoff": cutoff, "revision": revision}


def _is_digest(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _record(asset, key, revision, batch_id, observed_at, available_at, originals):
    return {
        "asset": asset,
        "key": key,
        "revision": revision,
        "publication_id": None,
        "batch_id": batch_id,
        "observed_at": observed_at,
        "received_at": None,
        "available_at": available_at,
        "originals": originals,
    }


def _retail_locator_matches(locator, batch_id):
    if not isinstance(locator, str) or "\x00" in locator or not _is_digest(batch_id):
        return False
    path = PurePosixPath(locator)
    return (
        path.is_absolute()
        and ".." not in path.parts
        and "artifacts" in path.parent.parts
        and path.name == f"{batch_id}.json"
    )


def lookup_retail(
    connection,
    *,
    month: date | str,
    category_code: str,
    data_type_code: str,
    cutoff: datetime | str,
    revision: int | None = None,
) -> dict | None:
    """Look up an available MARTS revision and its stored batch reference.

    The digest covers the envelope's ``raw`` string encoded as UTF-8. The
    selector is a JSON Pointer into that decoded provider response when present.
    """
    parameters = _parameters(month, cutoff, revision)
    row = connection.execute(
        _RETAIL_SQL,
        dict(parameters, category_code=category_code, data_type_code=data_type_code),
    ).fetchone()
    if row is None:
        return None
    (
        month,
        category_code,
        data_type_code,
        revision,
        batch_id,
        observed_at,
        available_at,
        selector,
        row_sha,
        batch_sha,
        locator,
    ) = row
    originals = []
    if (
        _is_digest(batch_sha)
        and row_sha == batch_sha
        and _retail_locator_matches(locator, batch_id)
    ):
        originals.append(
            {
                "backend": "local",
                "locator": locator,
                "sha256": batch_sha,
                "selector": selector,
                "role": "provider_original",
                "representation": "retail_raw",
            }
        )
    return _record(
        CENSUS_RETAIL.identity,
        {
            "month": month,
            "category_code": category_code,
            "data_type_code": data_type_code,
        },
        revision,
        batch_id,
        observed_at,
        available_at,
        originals,
    )


def lookup_macro(
    connection,
    *,
    family: str,
    series_id: str,
    month: date | str,
    cutoff: datetime | str,
    revision: int | None = None,
) -> dict | None:
    """Look up a confirmed BLS CPI revision, including a visible withdrawal.

    The CPI store derives the Garage locator from the saved batch digest. The
    selector identifies a BLS row by its source fields or a withdrawal notice
    link within the stored withdrawal manifest.
    """
    if family != CPI_PROFILE.key:
        raise ValueError("lineage_macro_family_unsupported")
    row = connection.execute(
        _CPI_SQL, dict(_parameters(month, cutoff, revision), series_id=series_id)
    ).fetchone()
    if row is None:
        return None
    month, series_id, revision, batch_id, observed_at, available_at, status, sha = row
    originals = []
    if _is_digest(sha):
        if status == "withdrawn":
            selector, role = "/evidence_url", "withdrawal_manifest"
        else:
            selector = {
                "seriesID": series_id,
                "year": f"{month.year:04d}",
                "period": f"M{month.month:02d}",
            }
            role = "provider_original"
        originals.append(
            {
                "backend": "garage",
                "locator": raw_locator(sha),
                "sha256": sha,
                "selector": selector,
                "role": role,
                "representation": "bytes",
            }
        )
    return _record(
        BLS_CPI_HEADLINES.identity,
        {"series_id": series_id, "month": month},
        revision,
        batch_id,
        observed_at,
        available_at,
        originals,
    )
