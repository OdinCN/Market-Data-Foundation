"""Run an explicitly adopted A-share calendar writer in DEV."""

import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import httpx
from fastapi import FastAPI
from mdf_cpi_timeseries_web import TimeSeriesHandler

from market_data_foundation.canonical.model import require
from market_data_foundation.storage.tdx_p0 import connect
from market_data_foundation.web.ashare_calendar_api import calendar_router
from market_data_foundation.web.ashare_calendar_write import (
    ADOPTED_WRITE_LISTENER,
    ADOPTED_WRITE_ORIGIN,
    bind_adopted_calendar_writer,
)


class AdoptedCalendarWriterHandler(TimeSeriesHandler):
    origin = ADOPTED_WRITE_ORIGIN
    listener = ADOPTED_WRITE_LISTENER


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("periodic", "serve"))
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--timer-unit", required=True)
    parser.add_argument("--service-unit", required=True)
    parser.add_argument("--dev-opt-in", action="store_true")
    args = parser.parse_args()
    require(args.dev_opt_in, "tdx_calendar_dev_opt_in_required")

    stop = Event()

    def timer_active():
        observation = binding.timer()
        return (
            observation is not None
            and observation.timer_state == "active"
            and observation.timer_substate in {"waiting", "running"}
        )

    def drain():
        while not stop.is_set():
            if timer_active():
                binding.jobs.run_next()
            stop.wait(1)

    worker = Thread(target=drain, name="calendar-write-drain", daemon=True)

    with httpx.Client(timeout=httpx.Timeout(15, connect=5)) as client:

        def get(url):
            response = client.get(url)
            response.raise_for_status()
            return response.content

        binding = bind_adopted_calendar_writer(
            args.state_file,
            connector=connect,
            get=get,
            worker_online=lambda: worker.is_alive() and timer_active(),
            timer_unit=args.timer_unit,
            service_unit=args.service_unit,
        )
        require(timer_active(), "calendar_not_authorized")
        if args.mode == "periodic":
            result = binding.jobs.run_periodic()
            return 0 if result["state"] in {"COMPLETE", "PAUSED", "PARTIAL"} else 1

        app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        app.state.calendar_write_binding = binding
        app.include_router(calendar_router(write_binding=binding))
        with ThreadingHTTPServer(
            ADOPTED_WRITE_LISTENER, AdoptedCalendarWriterHandler
        ) as server:
            server.app = app
            worker.start()
            try:
                server.serve_forever()
            finally:
                stop.set()
                worker.join()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
