"""Index directory publication and retained quote-evidence vocabulary."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime

from market_data_foundation.canonical.model import DatasetDefinition, Scope
from market_data_foundation.historical.tdx_roster import SOURCE as TDX_DIRECTORY_SOURCE

PREFIX = "/api/r5/tdx/index/roster"
CAPABILITY_ID = "index_roster_candidate"
DEFINITION = DatasetDefinition(
    "mdf.market.tdx.index.roster",
    "r1",
    "Retained official directory and independently observed index identities",
    "Official index listing and point-in-time lookup",
    True,
    "official series and primary official ID",
    "Directory identity and source name",
    "Visible local publication instant, separate from source times",
    "Pinned directory versions and separately pinned retained coverage",
    "Observed official-source scope",
    Scope(),
)
SOURCE = replace(
    TDX_DIRECTORY_SOURCE,
    identity="mdf.source-candidate.tdx.index.directory",
    product="Retained official index directory",
    operation="read published catalog identities",
    acquisition_mode="historical_query",
    temporal_contract="local directory cutoff and separately visible coverage",
    completeness_contract="bounded observed official-series scope",
    projection_revision="tdx-index-directory-r1",
)
SCHEMA = "mdf.index.official-series.r1"
SERIES = {"sse": "上证", "szse": "深证", "bse": "北证", "csi": "中证", "cni": "国证"}
PERIODS = ("1d", "1w")
STATUSES = ("bars", "no_bars", "no_matching_identity", "ambiguous", "transport_error")
QUALIFICATION = dict(
    live="NOT_ADMITTED",
    market_coverage="KNOWN_MEMBERS_ONLY",
    lifecycle="UNKNOWN",
    termination="UPSTREAM_AGGREGATE_UNVERIFIED",
)


def decorate(row):
    """Add read-model facts to old snapshots without rewriting their bytes."""
    result = dict(row)
    channel = row.get("quote_channel", "standard")
    result.update(
        quote_channel=channel,
        quote_market=row.get("quote_market", row["market"]),
        quote_category=row.get("quote_category"),
        quote_market_name=row.get("quote_market_name"),
        official_identities=row.get("official_identities", []),
        candidate_routes=row.get("candidate_routes", []),
        candidate_route_sources=row.get("candidate_route_sources", []),
        candidate_routes_status=row.get("candidate_routes_status", "NOT_RECORDED"),
        historical_membership="UNKNOWN",
    )
    categories = {
        m["source_category"].strip()
        for m in result["official_identities"]
        if type(m.get("source_category")) is str
        and m["source_category"].strip() not in {"", "-"}
    }
    recorded = any("source_category" in m for m in result["official_identities"])
    result["index_category"] = (
        next(iter(categories)) if len(categories) == 1 else "unclassified"
    )
    result["index_category_status"] = (
        "CONFLICTING_SOURCE_CATEGORIES"
        if len(categories) > 1
        else "SOURCE_RECORDED"
        if categories
        else "SOURCE_UNCLASSIFIED"
        if recorded
        else "NOT_RECORDED"
    )
    result["identity_status"] = (
        "TDX_LOCAL_SERIES"
        if "sector_index" in row.get("category_hints", [])
        or (channel == "standard" and row["instrument"].startswith(("880", "881")))
        else "OFFICIAL_CATALOG_MATCH"
        if result["official_identities"]
        else "UNVERIFIED"
    )
    return result


def unbound(member):
    evidence = member["evidence_records"][0]
    identity = dict(
        official_id=member["official_id"],
        code=member["official_code"],
        name=member["official_name"],
        publisher=member["series"].upper(),
        publisher_name=member["series_label"],
        publisher_basis="EXPLICIT_OFFICIAL_SERIES",
        source_category=member["index_category"],
        source_url=member["source_url"],
        observed_at=member["observed_at"],
        raw_sha256=evidence.get("raw_sha256"),
        row_locator=evidence["row_locator"],
    )
    return decorate(
        dict(
            security_id="official:" + member["official_id"],
            security_type="index",
            market=None,
            instrument=member["official_code"],
            name=member["official_name"],
            quote_channel=None,
            quote_market=None,
            sdk="official-series",
            operation="official_series_input",
            origin="OFFICIAL_SERIES_EVIDENCE",
            category_hints=[],
            official_identities=[identity],
            raw_sha256=evidence.get("raw_sha256"),
            row_locator=evidence["row_locator"],
            termination="OFFICIAL_SOURCE_SCOPE",
        )
    )


def category_filter(value):
    # Keep the publisher's original value on the member and in its evidence.
    return value if value and value.strip() not in {"", "-", "--"} else "unclassified"


def identity_count(members, series="all"):
    """Count product rows and their memberships within the requested series."""
    return dict(
        independent_indices=len(members),
        series_entries=sum(
            len(set(m.get("series_memberships", [m["series"]])))
            if series == "all"
            else int(series in m.get("series_memberships", [m["series"]]))
            for m in members
        ),
    )


def summary(rows):
    periods = {
        p: dict.fromkeys((*STATUSES, "not_sampled", "native_available"), 0)
        for p in PERIODS
    }
    for row in rows:
        for period in PERIODS:
            state = row["native_kline"][period]
            periods[period][state["status"]] += 1
            periods[period]["native_available"] += state["native_available"]
    return dict(denominator=len(rows), periods=periods)


def combine_observations(previous, incoming):
    """Keep all verified observations; the reader exposes the latest per period.

    Reusing an input is idempotent. A new short capture does not erase older bar
    dates or turn those bars into freshly obtained data.
    """
    by_digest = {}
    for observation in [*previous, *incoming]:
        key = (observation["period"], observation["response_sha256"])
        existing = by_digest.get(key)
        if existing is None or datetime.fromisoformat(
            observation["observed_at"]
        ) < datetime.fromisoformat(existing["observed_at"]):
            by_digest[key] = deepcopy(observation)
    return sorted(
        by_digest.values(),
        key=lambda q: (
            q["period"],
            datetime.fromisoformat(q["observed_at"]),
            q["response_sha256"],
        ),
    )
