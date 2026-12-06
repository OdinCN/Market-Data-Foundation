"""Offline calendar router, official notice bytes and journal for UI tests."""

from contextlib import nullcontext
from datetime import UTC, datetime

import pytest

from market_data_foundation.historical.ashare_calendar import STRATEGY
from market_data_foundation.historical.tdx_p0_jobs import atomic
from market_data_foundation.web.ashare_calendar_read import CalendarReadHost
from market_data_foundation.web.ashare_calendar_write import (
    CalendarJobs,
    CalendarTimerObservation,
    CalendarWriteBinding,
)
from tests.test_ashare_calendar_write import FixtureCalendarStore, official_bytes
from tests.test_cpi_timeseries_web_host import setup
from tests.test_tdx_trading_calendar import YEAR

NOW = datetime(YEAR, 1, 11, 1, tzinfo=UTC)
HISTORICAL_ID = "00000000-0000-4000-8000-000000000708"


class CalendarFixture:
    def __init__(self, root, origin, *, read_only):
        self.online = True
        self.timer_verified = True
        self.capability = True
        self.store = FixtureCalendarStore()
        self.jobs = CalendarJobs(
            root / "calendar",
            self.store,
            get=official_bytes,
            capability_enabled=lambda: self.capability,
            clock=lambda: NOW,
        )
        self.binding = CalendarWriteBinding(
            origin, self.jobs, lambda: self.online, self.observe
        )
        self.jobs.submit(
            dict(request_id=HISTORICAL_ID, start=f"{YEAR}-01-04", end=f"{YEAR}-01-04")
        )
        assert self.jobs.run(HISTORICAL_ID)["state"] == "COMPLETE"
        host = root / "host"
        host.mkdir()
        options = (
            {
                "calendar_read_host": CalendarReadHost(
                    calendar_scope=lambda: nullcontext(self.store),
                    jobs=self.jobs,
                    strategy_reader=self.binding.strategy,
                    clock=self.binding.clock,
                )
            }
            if read_only
            else {"calendar_write_binding": self.binding}
        )
        with pytest.MonkeyPatch.context() as patch:
            self.app, _, connections, *_ = setup(
                host, patch, dev_origin=origin, **options
            )
        assert not connections

    def observe(self, journal):
        return CalendarTimerObservation(journal, "active", self.timer_verified)

    def control(self, req):
        operation = req["control"]
        if operation == "availability":
            self.online = req.get("online", True)
            self.timer_verified = req.get("timer_verified", True)
            self.capability = req.get("capability", True)
            return self.binding.strategy()
        if operation == "stored":
            return {"records": self.jobs.list()}
        job = self.jobs.read(req["id"])
        if operation == "phase":
            phase = req["phase"]
            if phase == "complete":
                job["state"] = "QUEUED"
                atomic(self.jobs.path(req["id"]), job)
                return self.jobs.run(req["id"])
            job["state"] = {
                "active": "RUNNING",
                "unknown": "UNKNOWN",
                "failed": "FAILED",
            }[phase]
            job["finished_at"] = NOW.isoformat() if phase == "failed" else None
        elif operation == "clone":
            job.update(
                request_id=req["target_id"],
                origin=req["origin"],
                strategy_id=STRATEGY,
            )
            if "created_at" in req:
                job["created_at"] = req["created_at"]
        else:
            raise ValueError("unsupported_calendar_fixture_control")
        atomic(self.jobs.path(job["request_id"]), job)
        return job
