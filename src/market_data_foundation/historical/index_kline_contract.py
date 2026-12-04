"""Read-only catalog entry for the retained native index query."""

from dataclasses import replace

from market_data_foundation.historical import index_roster_contract

PREFIX = "/api/r5/tdx/index/kline"
INSTRUMENTS = "/api/r5/tdx/index/daily/instruments"
CAPABILITY_ID = "index_daily_candidate"
TITLE = "指数原生 K 线"
DEFINITION = replace(
    index_roster_contract.DEFINITION,
    identity="mdf.market.tdx.index.daily.native",
    domain_contract="Retained native day and week index bars",
    purpose="Read stored official-index native K lines and exact-route holdings",
    key_semantics="Official identity, actual quote route, period and slot",
    unit_semantics="Native source units and wire evidence preserved per row",
    temporal_semantics="Native publication cutoff, retaining source times",
    revision_semantics="Pinned directory and coverage evidence",
    completeness_semantics="Observed bars, proven empty intervals, reported gaps",
)
SOURCE = replace(
    index_roster_contract.SOURCE,
    identity="mdf.source-candidate.tdx.index.native-kline",
    contract_revision="r1",
    product=TITLE,
    operation="read retained native index K lines",
    temporal_contract="native publication cutoff and pinned identity evidence",
    completeness_contract="bounded published native bars with explicit coverage gaps",
    pagination_contract="local slot order with cutoff, directory and coverage pins",
    freshness_contract="a later native release does not revise a fixed cutoff",
    variant="retained-native-day-week",
    build_revision=None,
    projection_revision="tdx-index-native-kline-r1",
)
