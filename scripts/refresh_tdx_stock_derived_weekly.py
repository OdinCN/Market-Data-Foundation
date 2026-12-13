"""Publish local stock weekly cross-sections using already retained daily facts."""

import argparse
import json
from datetime import date

from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    StockWeeklyProjector,
    install,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev-opt-in", action="store_true", required=True)
    parser.add_argument("--calendar-schema", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("install")
    refresh = commands.add_parser("refresh")
    refresh.add_argument("week_start", type=date.fromisoformat)
    drain = commands.add_parser("drain")
    drain.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()

    store = PgStore(calendar_schema=args.calendar_schema)
    if args.action == "install":
        with store.connector() as conn:
            install(conn)
        return

    projection = StockWeeklyProjector(store)
    result = (
        projection.refresh(args.week_start)
        if args.action == "refresh"
        else projection.drain(limit=args.limit)
    )
    print(json.dumps(result, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
