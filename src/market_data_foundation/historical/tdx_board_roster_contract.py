"""Contract of the retained TDX board directory."""

from dataclasses import replace

from market_data_foundation.domain_contracts.dense_market import RAW_DAILY_BARS
from market_data_foundation.historical.tdx_roster import SOURCE as DIRECTORY_SOURCE

PREFIX = "/api/r5/tdx/sector"
TITLE = "TDX 板块列表"
CAPABILITY_ID = "sector_list_candidate"
DEFAULT = "ordinary_detail"
INDUSTRY = ("ordinary_l2", DEFAULT, "research_l1", "research_l2", "research_l3")
CATEGORIES = ("all", "industry", "concept", "style", "region", "statistics")

DEFINITION = replace(
    RAW_DAILY_BARS,
    identity="mdf.market.tdx.sector.roster",
    revision="r1",
    source_qualified=False,
    domain_contract="Publication-pinned native TDX board directory",
    purpose="Read native identities, classification memberships and retained evidence",
    key_semantics="TDX native code, sector identity and directory publication",
    unit_semantics="Directory identity and classification; no quote observations",
    temporal_semantics="Separate observation, receipt and publication times",
    revision_semantics="Publication visible at cutoff and fixed across pages",
    completeness_semantics="Published views with explicit statistic identity gaps",
)
SOURCE = replace(
    DIRECTORY_SOURCE,
    identity="mdf.source-candidate.tdx-r1.sector.roster",
    product=TITLE,
    operation="read retained native TDX board directory",
    acquisition_mode="historical_query",
    pagination_contract="Frozen publication, match rank and retained view order",
    projection_revision="tdx-board-roster-local-read-r1",
)
