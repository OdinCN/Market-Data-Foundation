"""Explicit list projection; full evidence remains available by exact member id."""

from market_data_foundation.canonical.model import require

SUMMARY_FIELDS = frozenset(
    """official_id official_code official_name series series_memberships series_label
    source_official_ids identity_policy full_name short_name aliases related_codes
    related_returns matched_related_returns source_only_versions matched_source_versions
    return_type currency market_scope base_date base_point publish_date operator
    source_url official_page_url methodology_url joint_developers index_category
    name security_id market instrument quote_channel quote_market quote_category
    quote_market_name identity_status daily_available tested_periods route_ids
    quote_routes native_kline""".split()
)

COVERAGE_DETAILS = (
    "snapshots",
    "source_only_versions",
    "version_relationships",
    "absorbed_related_records",
    "return_entries_without_parent_evidence",
)


def summary_coverage(coverage):
    if not isinstance(coverage, dict):
        return coverage
    return {k: v for k, v in coverage.items() if k not in COVERAGE_DETAILS}


def validate_projection(projection, official_id, view, metadata_only):
    require(projection in ("full", "summary"), "tdx_index_directory_projection")
    require(
        (projection == "full" and official_id is None)
        or (view == "official_series" and (not metadata_only or official_id is None)),
        "tdx_index_directory_projection_view",
    )
    require(
        official_id is None or type(official_id) is str and 0 < len(official_id) <= 200,
        "tdx_index_directory_official_id",
    )


def summary_row(row):
    result = {k: v for k, v in row.items() if k in SUMMARY_FIELDS}
    result["native_kline"] = {
        period: {k: v for k, v in fact.items() if k != "attempts"}
        for period, fact in row["native_kline"].items()
    }
    return result
