"""Check the stock daily writer prerequisites on the configured MDF-DEV binding."""

import argparse

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.storage.market_dataset_postgres import preflight
from market_data_foundation.storage.tdx_p0 import connect, require_daily_write_ready


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        with connect() as conn:
            preflight(conn)
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                require_daily_write_ready(conn)
    except ContractError as error:
        parser.exit(1, f"{error}\n")
    print("tdx_p0_daily_write_ready")


if __name__ == "__main__":
    main()
