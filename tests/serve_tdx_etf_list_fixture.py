"""Serve the built public workbench with seven synthetic ETF-list rows on loopback."""

import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path

import psycopg
from mdf_cpi_timeseries_web import TimeSeriesHandler

from market_data_foundation.web.pce_dev_host import isolated_etf_list_origin
from tests.tdx_etf_list_fixture import Fixture


def forbidden(*args, **kwargs):
    raise AssertionError("fixture_external_storage_forbidden")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-directory", type=Path, required=True)
    parser.add_argument("--read-only", action="store_true")
    args = parser.parse_args()
    origin = f"http://127.0.0.1:{args.port}"
    if not isolated_etf_list_origin(origin):
        parser.error("separate loopback port required")
    dist = Path(__file__).resolve().parents[1] / "web/dist"
    if not (dist / "index.html").is_file():
        parser.error("build the product UI before running the fixture")
    psycopg.connect = forbidden
    args.state_directory.mkdir(parents=True, exist_ok=False)
    fixture = Fixture(args.state_directory)

    class Handler(TimeSeriesHandler):
        listener = ("127.0.0.1", args.port)

    Handler.origin = origin
    if args.read_only:
        fixture.writer.submit("00000000-0000-4000-8000-000000003399")
        assert fixture.writer.run_next()["state"] == "COMPLETE"
    else:
        fixture.writer = fixture.rebuild(observe=False)
    app = fixture.app(read_only=args.read_only, ui=dist, origin=origin)
    with ThreadingHTTPServer(Handler.listener, Handler) as server:
        server.app = app
        if not args.read_only:
            fixture.writer.start()
        try:
            server.serve_forever()
        finally:
            fixture.writer.close()


if __name__ == "__main__":
    main()
