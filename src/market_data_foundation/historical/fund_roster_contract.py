"""Retained exchange-fund directory: compatible asset identity, read access only."""

from dataclasses import replace

from market_data_foundation.canonical.model import DatasetDefinition, Scope
from market_data_foundation.historical.tdx_roster import SOURCE as DIRECTORY_SOURCE

PREFIX = "/api/r5/tdx/etf/list"
CAPABILITY_ID = "etf_list"
TITLE = "沪深场内基金名录"
DEFINITION = DatasetDefinition(
    "mdf.market.tdx.etf.directory",
    "r1",
    "Retained exchange fund identities and separately qualified investment facts",
    "Exchange fund directory lookup",
    True,
    "exchange and fund code, independent of quotation routes",
    "Source fund type and investment/trading attributes",
    "Local publication cutoff, separate from source effective dates",
    "Pinned fund publication and official index publication",
    "Retained locally published members only",
    Scope(),
)
SOURCE = replace(
    DIRECTORY_SOURCE,
    identity="mdf.source-candidate.tdx.etf.directory",
    product="Retained Shanghai and Shenzhen fund directory",
    operation="read published fund directory",
    acquisition_mode="historical_query",
    temporal_contract="local publication cutoff for every classification",
    completeness_contract="bounded retained members; missing fields unverified",
    projection_revision="exchange-fund-read-r1",
)
PRODUCT_GROUPS = {"etf": "ETF", "lof": "LOF", "closed": "封闭式", "reits": "REITs"}
