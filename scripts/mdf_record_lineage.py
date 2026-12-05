"""Look up a retained business fact and optionally verify its archived evidence."""

import argparse
import json
import re
import tomllib
from datetime import date, datetime
from pathlib import Path

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical import (
    lineage_fund_directory,
    lineage_index_directory,
    lineage_macro_agencies,
    lineage_macro_releases,
    lineage_market_board,
    lineage_market_fund,
    lineage_market_index,
)
from market_data_foundation.historical.bls_cpi_material_store import (
    BUCKET,
    GARAGE_ENDPOINT,
    GarageCredentials,
)
from market_data_foundation.historical.lineage_garage import archive_reader
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.storage.postgres_runtime_config import DEFAULT_RUNTIME_PATH
from market_data_foundation.storage.tdx_p0 import connect

_SECRET = DEFAULT_RUNTIME_PATH.with_name("secret.toml")


def cutoff_time(value):
    try:
        cutoff = datetime.fromisoformat(value)
        if cutoff.utcoffset() is not None:
            return cutoff
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("cutoff must be a timestamp with a timezone")


def month_start(value):
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value + "-01")
        except ValueError:
            pass
    raise argparse.ArgumentTypeError("month must use YYYY-MM")


def trading_day(value):
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError("trading day must use YYYY-MM-DD")


def calendar_query_day(value):
    day = trading_day(value)
    if not date(1990, 1, 1) <= day <= date(2100, 12, 31):
        raise argparse.ArgumentTypeError("calendar day must be between 1990 and 2100")
    return day


def security_code(value):
    if not re.fullmatch(r"[0-9]{6}", value):
        raise argparse.ArgumentTypeError("security code must contain six digits")
    return value


def positive_revision(value):
    try:
        revision = int(value)
        if revision > 0:
            return revision
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("revision must be a positive integer")


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--as-of", type=cutoff_time, required=True)
    root.add_argument("--verify-originals", action="store_true")
    root.add_argument("--archive-root", type=Path, action="append", default=[])
    routes = root.add_subparsers(dest="asset", required=True)
    retail = routes.add_parser("retail")
    retail.add_argument("month", type=month_start)
    retail.add_argument("category_code")
    retail.add_argument("data_type_code")
    retail.add_argument("--revision", type=positive_revision)
    macro = routes.add_parser("macro")
    macro.add_argument("family", choices=("cpi",))
    macro.add_argument("series_id")
    macro.add_argument("month", type=month_start)
    macro.add_argument("--revision", type=positive_revision)
    correction = routes.add_parser(
        "stock-correction", help="A-share daily bar correction"
    )
    correction.add_argument("exchange", type=str.upper, choices=("SH", "SZ", "BJ"))
    correction.add_argument("code", type=security_code)
    correction.add_argument("day", type=trading_day)
    correction.add_argument(
        "--revision", help="pin a visible new batch by ID or source/ID"
    )
    bars = routes.add_parser("stock-bars", help="A-share native daily or weekly bar")
    bars.add_argument("exchange", type=str.upper, choices=("SH", "SZ", "BJ"))
    bars.add_argument("code", type=security_code)
    bars.add_argument("day", type=trading_day)
    bars.add_argument("--period", choices=("1d", "1w"), default="1d")
    bars.add_argument(
        "--revision", help="pin a daily value batch (ID or source/ID) or weekly version"
    )
    roster = routes.add_parser("stock-roster", help="A-share roster and lifecycle")
    roster.add_argument("exchange", type=str.upper, choices=("SH", "SZ", "BJ"))
    roster.add_argument("code", type=security_code)
    roster.add_argument(
        "--day",
        type=trading_day,
        help="member day (defaults to the product roster day)",
    )
    roster.add_argument("--revision", help="pin a visible roster snapshot ID")
    calendar = routes.add_parser("calendar-day", help="A-share trading calendar day")
    calendar.add_argument("day", type=calendar_query_day)
    calendar.add_argument(
        "--revision",
        type=cutoff_time,
        help="pin a visible official calendar publication",
    )
    for adapter in (lineage_macro_agencies, lineage_macro_releases):
        adapter.register_routes(routes, revision_type=positive_revision)
    lineage_market_index.register_routes(routes, day_type=calendar_query_day)
    lineage_market_fund.register_routes(routes, day_type=calendar_query_day)
    lineage_index_directory.register_routes(routes)
    lineage_fund_directory.register_routes(routes)
    lineage_market_board.register_routes(routes, day_type=calendar_query_day)
    return root


def garage_reader(asset):
    with DEFAULT_RUNTIME_PATH.open("rb") as source:
        configured = tomllib.load(source)
    binding = configured["s3"]
    if configured["storage"]["backend"] != "s3" or any(
        binding[key] != expected
        for key, expected in (
            ("endpoint_url", GARAGE_ENDPOINT),
            ("bucket", BUCKET),
            ("region", "garage"),
            ("key_prefix", ""),
            ("addressing_style", "path"),
        )
    ):
        raise RuntimeError("lineage_garage_binding_mismatch")
    with _SECRET.open("rb") as source:
        keys = tomllib.load(source)["s3"]
    return archive_reader(
        asset, GarageCredentials(keys["access_key_id"], keys["secret_access_key"])
    )


def lookup(conn, args):
    if hasattr(args, "lineage_lookup"):
        return args.lineage_lookup(conn, args)
    context = dict(cutoff=args.as_of, revision=args.revision)
    if args.asset == "retail":
        from market_data_foundation.historical.lineage_macro import lookup_retail

        return lookup_retail(
            conn,
            month=args.month,
            category_code=args.category_code,
            data_type_code=args.data_type_code,
            **context,
        )
    if args.asset == "stock-correction":
        from market_data_foundation.historical.lineage_corrections import (
            lookup_stock_correction,
        )

        return lookup_stock_correction(
            conn,
            exchange=args.exchange,
            code=args.code,
            day=args.day,
            archive_roots=args.archive_root,
            **context,
        )

    if args.asset == "stock-bars":
        if args.period == "1w":
            from market_data_foundation.historical.lineage_stock_weekly import (
                lookup_stock_weekly,
            )

            return lookup_stock_weekly(
                conn,
                exchange=args.exchange,
                code=args.code,
                day=args.day,
                archive_roots=args.archive_root,
                **context,
            )

        from market_data_foundation.historical.lineage_stock_daily import (
            lookup_stock_daily,
        )

        return lookup_stock_daily(
            conn,
            exchange=args.exchange,
            code=args.code,
            day=args.day,
            archive_roots=args.archive_root,
            **context,
        )

    if args.asset == "stock-roster":
        from market_data_foundation.historical.lineage_roster import lookup_stock_roster

        return lookup_stock_roster(
            conn,
            exchange=args.exchange,
            code=args.code,
            day=args.day,
            archive_roots=args.archive_root,
            **context,
        )

    if args.asset == "calendar-day":
        from market_data_foundation.historical.lineage_calendar import (
            lookup_calendar_day,
        )

        return lookup_calendar_day(
            conn, day=args.day, archive_roots=args.archive_root, **context
        )

    from market_data_foundation.historical.lineage_macro import lookup_macro

    return lookup_macro(
        conn,
        family=args.family,
        series_id=args.series_id,
        month=args.month,
        **context,
    )


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.asset in ("stock-roster", "stock-bars"):
        from market_data_foundation.historical.tdx_p0_jobs import MARKETS
        from market_data_foundation.historical.tdx_p0_roster import a_share

        market = next(key for key, name in MARKETS.items() if name == args.exchange)
        if not a_share(market, args.code):
            cli.error(f"{args.asset} code does not match the selected A-share exchange")
        if args.asset == "stock-bars" and not date(1990, 1, 1) <= args.day <= date(
            2100, 12, 31
        ):
            cli.error("stock-bars day must be between 1990 and 2100")
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            fact = lookup(conn, args)
        except ContractError as error:
            if args.asset in (
                "index-bars",
                "fund-bars",
                "index-directory",
                "fund-directory",
                "board-record",
            ):
                cli.error(str(error))
            raise
    garage_get = None
    if (
        args.verify_originals
        and fact
        and any(
            row["backend"] == "garage"
            for row in (*fact["originals"], *fact.get("retained_materials", ()))
        )
    ):
        garage_get = garage_reader(fact["asset"])
    result = evidence_report(
        fact,
        verify=args.verify_originals,
        local_roots=args.archive_root,
        garage_get=garage_get,
    )
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
    if fact is None:
        return 1
    if args.verify_originals and (
        not result["originals"]
        or result.get("evidence_gaps")
        or any(
            row["verification"] != "verified"
            for row in (*result["originals"], *result.get("retained_materials", ()))
        )
    ):
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
