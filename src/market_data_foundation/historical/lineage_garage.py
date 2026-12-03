"""Select the archive already bound to a published macro dataset."""

from market_data_foundation.domain_contracts.macro import (
    BLS_CPI_HEADLINES,
    BLS_PPI_FINAL_DEMAND,
)
from market_data_foundation.historical.bea_pce import PCE_DEFINITION
from market_data_foundation.historical.bls_timeseries_profile import (
    CONSUMPTION_PROFILE,
    CPI_PROFILE,
    EMPLOYMENT_PROFILE,
    JOLTS_PROFILE,
    PCE_PROFILE,
    PPI_PROFILE,
)
from market_data_foundation.historical.claims_contract import ASSET_ID as CLAIMS_ID
from market_data_foundation.historical.claims_store import GarageClaimsRawStore
from market_data_foundation.historical.consumption_contract import (
    CONSUMPTION_DEFINITION,
)
from market_data_foundation.historical.cpi_timeseries_store import GarageCpiRawStore
from market_data_foundation.historical.employment_contract import BLS_EMPLOYMENT
from market_data_foundation.historical.financial_daily import DATASET_ID as FINANCIAL_ID
from market_data_foundation.historical.financial_daily_store import GarageDailyRawStore
from market_data_foundation.historical.gdp_contract import ASSET_ID as GDP_ID
from market_data_foundation.historical.gdp_store import GarageGdpRawStore
from market_data_foundation.historical.jolts_contract import JOLTS_DEFINITION
from market_data_foundation.historical.lineage_macro_releases_archive import (
    m3_archive_reader,
)
from market_data_foundation.historical.m3_contract import M3_DEFINITION

_MONTHLY = {
    BLS_CPI_HEADLINES.identity: CPI_PROFILE,
    BLS_PPI_FINAL_DEMAND.identity: PPI_PROFILE,
    BLS_EMPLOYMENT.identity: EMPLOYMENT_PROFILE,
    JOLTS_DEFINITION.identity: JOLTS_PROFILE,
    PCE_DEFINITION.identity: PCE_PROFILE,
    CONSUMPTION_DEFINITION.identity: CONSUMPTION_PROFILE,
}
_OTHER_STORES = {
    CLAIMS_ID: GarageClaimsRawStore,
    GDP_ID: GarageGdpRawStore,
    FINANCIAL_ID: GarageDailyRawStore,
}


def archive_reader(asset, credentials):
    """Return a GET-only reader that admits the named asset's exact locator."""
    if asset == M3_DEFINITION.identity:
        return m3_archive_reader(credentials)
    if asset in _MONTHLY:
        store = GarageCpiRawStore(credentials, profile=_MONTHLY[asset])
    elif asset in _OTHER_STORES:
        store = _OTHER_STORES[asset](credentials)
    else:
        raise ValueError("lineage_asset_archive_not_registered")
    return store.read_retained
