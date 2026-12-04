"""Existing ETF native asset, with a separately assembled local reader."""

from dataclasses import replace

from market_data_foundation.historical import fund_roster_contract

PREFIX = "/api/r5/tdx/etf/daily"
WEEKLY = "/api/r5/tdx/etf/weekly"
CAPABILITY_ID = "etf_daily_candidate"
TITLE = "沪深 ETF 原生 K 线"
DEFINITION = replace(
    fund_roster_contract.DEFINITION,
    identity="mdf.market.tdx.etf.daily.native",
    domain_contract="Retained native ETF daily and weekly bars",
    purpose="Local publication reads with exchange and code identity",
    key_semantics="Exchange, ETF code and native day/week",
    unit_semantics="Native integers plus explicitly qualified economic units",
    temporal_semantics="Publication cutoff, source dates and unfinished weeks",
    revision_semantics="Daily row versions; weekly selected release; fixed cutoff",
    completeness_semantics="Retained observations and explicit local gaps",
)
SOURCE = replace(
    fund_roster_contract.SOURCE,
    identity="mdf.source-candidate.tdx.etf.daily.go-v1.0.0",
    product=TITLE,
    operation="read retained native ETF day/week bars",
    pagination_contract="SQL date order, exchange/code ties and fixed cutoff",
    projection_revision="etf-native-local-read-r1",
)
