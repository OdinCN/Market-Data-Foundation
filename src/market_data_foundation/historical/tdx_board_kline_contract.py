"""Retained native daily and weekly observations for ordinary TDX boards."""

from dataclasses import replace

from market_data_foundation.historical import tdx_board_roster_contract

PREFIX = "/api/r5/tdx/sector/daily"
WEEKLY = "/api/r5/tdx/sector/weekly"
TITLE = "TDX 板块原生 K 线"
CAPABILITY_ID = "sector_daily_native"

DEFINITION = replace(
    tdx_board_roster_contract.DEFINITION,
    identity="mdf.market.tdx.sector.daily.native",
    domain_contract="Retained native daily and weekly ordinary board index bars",
    purpose="Historical board price series and single-session cross-sections",
    key_semantics="Native board identity, period and source observation date",
    unit_semantics="Native point and activity units with qualified conversions",
    temporal_semantics="Local publication cutoff, source date and unfinished weeks",
    revision_semantics="Frozen directory and publication identities for pagination",
    completeness_semantics="Locally retained bars with unfilled coverage gaps",
)
SOURCE = replace(
    tdx_board_roster_contract.SOURCE,
    identity="mdf.source-candidate.tdx-r1.sector.daily.native",
    product=TITLE,
    operation="read retained native TDX ordinary board bars",
    pagination_contract="Fixed cutoff, retained versions and stable row order",
    projection_revision="tdx-board-kline-local-read-r1",
)
