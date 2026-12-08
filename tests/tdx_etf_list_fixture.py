"""Seven synthetic normalized members and explicit offline workbench bindings."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from market_data_foundation.canonical.repository import InMemoryLedger
from market_data_foundation.historical.tdx_etf_list_publication import FUND_SCHEMA
from market_data_foundation.historical.tdx_p0_jobs import atomic
from market_data_foundation.web.tdx_etf_list_api import BASE
from market_data_foundation.web.tdx_etf_list_write import KIND, STRATEGY, EtfListWriter
from tests.test_cpi_timeseries_web_host import setup

ORIGIN = "http://127.0.0.1:28865"
NAMESPACE = "mdf_p3_canonical_kernel_r1_tdx_live_etf_fixture"
NOW = datetime(2026, 12, 4, 1, tzinfo=UTC)
SCOPE = {
    "scope_mode": "directory",
    "coverage": "synthetic SH/SZ native and official fixture",
}
MEMBERS = [
    (1, "519990", "ETF"),
    (0, "159990", "ETF"),
    (0, "169990", "LOF"),
    (1, "509990", "封闭式基金"),
    (1, "589990", "ETF"),
    (1, "159990", "LOF"),
    (0, "189990", "不动产基金（REITs）"),
]


class Source:
    def __init__(self):
        self.scopes = self.acquisitions = 0
        self.revision = ""
        self.available = True

    def scope(self, kind):
        assert kind == KIND
        self.scopes += 1
        return deepcopy(SCOPE)

    def for_scope(self, kind, scope):
        assert kind == KIND and scope == SCOPE
        return self

    def collect(self, kind, artifact, ledger):
        assert kind == KIND and Path(artifact).is_dir()
        self.acquisitions += 1
        now = NOW.isoformat()
        rows = [
            dict(
                market=market,
                instrument=code,
                security_id=f"fund:{'SH' if market else 'SZ'}:{code}",
                name="样本基金" + code + self.revision,
                category=fund_type,
                fund_type=fund_type,
                access_scope="listed",
                category_source="https://fixture.invalid/funds",
                category_sha256=str(self.acquisitions) * 64,
                category_observed_at=now,
            )
            for market, code, fund_type in MEMBERS
        ]
        return (
            dict(
                fund_directory_schema=FUND_SCHEMA,
                rows=rows,
                options={},
                classification_sources=dict(
                    exchange=dict(http_attempts=0, complete=True),
                    tdx=dict(http_attempts=0, groups={}),
                ),
            ),
            dict(
                sdk_commit="2a9000681f5a9896ea98e4de8bc4904f1dce78ba",
                driver_sha256="b" * 64,
                peer="fixture.invalid:7709",
                requests=[dict(requested_at=now, received_at=now)],
            ),
            0,
        )


class Calendar:
    state = None

    def trading_calendar(self, *, as_of, start, end):
        return {} if self.state is None else {start: self.state}


class Fixture:
    def __init__(self, root, *, ledger=None):
        self.root = root
        self.ledger = InMemoryLedger() if ledger is None else ledger
        self.source = Source()
        self.calendar = Calendar()
        self.online = True
        self.writer = self.rebuild()
        self.apps = 0

    def rebuild(self, *, ledger_scope=None, clock=lambda: NOW, observe=True):
        writer = EtfListWriter(
            self.root / "etf-list",
            namespace=NAMESPACE,
            ledger_scope=ledger_scope or (lambda: nullcontext(self.ledger)),
            source=self.source,
            calendar=self.calendar,
            capability_enabled=lambda: self.source.available,
            clock=clock,
            enabled=True,
        )
        if observe:
            # The matrix drives the independent executor at explicit points.
            writer.online = lambda: self.online
        return writer

    def app(self, *, read_only=False, ui=None, ordinary=False, origin=ORIGIN):
        options = (
            dict(fund_roster_read_session=self.writer.fund_reader)
            if read_only
            else dict(tdx_etf_list_writer=self.writer)
        )
        if not ordinary:
            options.update(tdx_etf_list_isolated=True, dev_origin=origin)
        host = self.root / f"host-{self.apps}"
        self.apps += 1
        host.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            app, _, connections, *_ = setup(host, patch, ui_directory=ui, **options)
        assert not connections
        return app

    def control(self, req):
        operation = req["control"]
        if operation == "capability":
            self.source.available = req["available"]
            return {"available": self.source.available}
        if operation == "stored":
            return {"records": self.writer.jobs(KIND)["jobs"]}
        identity = req["id"]
        job = self.writer.read(KIND, identity)
        if operation == "phase":
            phase = req["phase"]
            if phase == "complete":
                staged = (
                    self.writer.directory / KIND / identity / "staged.json"
                ).exists()
                if not staged:
                    # The matrix held the run, so return the job to execution.
                    job["state"] = "QUEUED"
                    atomic(self.writer.path(identity), job)
                return self.writer.run_next(recover_unknown=True)
            job["state"] = {
                "active": "RUNNING",
                "unknown": "UNKNOWN",
                "failed": "FAILED",
            }[phase]
        elif operation == "clone":
            job.update(
                request_id=req["target_id"],
                origin=req["origin"],
                strategy_id=STRATEGY if req["origin"] == "periodic" else None,
                created_at=req.get("created_at", job["created_at"]),
            )
        else:
            raise ValueError("unsupported_etf_fixture_control")
        atomic(self.writer.path(job["request_id"]), job)
        return job


JOBS = BASE + "/jobs"
STRATEGY_PATH = BASE + "/strategy"
