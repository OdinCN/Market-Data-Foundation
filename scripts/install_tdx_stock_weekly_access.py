"""Install the stock-only weekly projection and public function in a chosen ledger."""

import argparse
import os

import psycopg

from market_data_foundation.canonical.postgres import PostgresLedger
from market_data_foundation.storage.tdx_stock_weekly_projection import install


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    with psycopg.connect(
        os.environ["MDF_TDX_STOCK_WEEKLY_PG_DSN"], autocommit=True
    ) as connection:
        install(PostgresLedger(connection, args.schema))


if __name__ == "__main__":
    main()
