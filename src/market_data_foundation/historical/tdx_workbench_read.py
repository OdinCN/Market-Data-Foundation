"""Read existing live-workbench journals without constructing an executor.

Bindings are host-supplied read facts and pure local planners. A journal alone
does not prove that a capability, worker, calendar or planner is currently bound.
"""

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import sql

from market_data_foundation.canonical.model import require
from market_data_foundation.canonical.postgres import validate_schema

NATURAL_KINDS = frozenset(
    f"{family}-{period}"
    for family in ("index", "etf", "sector")
    for period in ("list", "daily")
)
WEEKLY_KINDS = frozenset(
    f"{family}-weekly" for family in ("stock", "index", "etf", "sector")
)
KINDS = NATURAL_KINDS | WEEKLY_KINDS
TITLES = {
    "index-list": "指数列表",
    "sector-list": "TDX 板块列表",
    "etf-list": "沪深场内基金列表",
}
COVERAGE = (
    "bounded explicit identities/pages; "
    "completed sessions only; native units; no full-market claim"
)


class WorkbenchReadUnavailable(RuntimeError):
    def __init__(self, classification, status=503):
        self.classification, self.status = classification, status
        super().__init__(classification)


@dataclass(frozen=True)
class WorkbenchReadBinding:
    """Explicit current facts; never accept an acquisition source as a planner.

    plan(start, end) must use local retained inputs only. The host is responsible
    for refreshing worker/calendar facts; absent evidence remains unknown.
    """

    capability_enabled: bool
    plan: Callable[[str, str], dict] | None = None
    worker_online: bool | None = None
    calendar: Mapping | None = None
    adopted_scope: Mapping | None = None
    history_limits: Mapping | None = None
    next_scheduled_at: str | None = None

    def __post_init__(self):
        require(type(self.capability_enabled) is bool, "tdx_live_binding")
        require(
            self.worker_online is None or type(self.worker_online) is bool,
            "tdx_live_binding",
        )
        require(self.plan is None or callable(self.plan), "tdx_live_binding")


def workbench_status(kind, binding=None):
    status = dict(
        write_eligible=False,
        acquisition_mode="live",
        calendar=deepcopy(binding.calendar) if binding else None,
        coverage=COVERAGE,
        history_limits=deepcopy(binding.history_limits) if binding else None,
        adopted_scope=deepcopy(binding.adopted_scope) if binding else None,
    )
    if kind not in KINDS:
        return dict(status, capability_enabled=False)
    return dict(
        status,
        **({"title": TITLES[kind]} if kind in TITLES else {}),
        capability_enabled=binding.capability_enabled if binding else None,
        worker_online=binding.worker_online if binding else None,
        binding_status="BOUND" if binding else "NOT_ASSEMBLED",
    )


def present_job(value):
    title = TITLES.get(value.get("kind"))
    return dict(value, asset_title=title) if title else dict(value)


def execution_facts(records, kind):
    """Only archived execution facts; no liveness or future scheduling inference."""

    def at(value):
        if value:
            parsed = datetime.fromisoformat(value)
            require(parsed.utcoffset() is not None, "tdx_live_archive_invalid")
            return parsed
        return datetime.min.replace(tzinfo=UTC)

    def brief(job):
        return (
            {
                key: job.get(key)
                for key in (
                    "request_id",
                    "state",
                    "origin",
                    "strategy_id",
                    "scheduled_for",
                    "created_at",
                    "finished_at",
                    "classification",
                    "clock_controlled",
                )
            }
            if job
            else None
        )

    records = sorted(records, key=lambda j: at(j.get("created_at")), reverse=True)
    periodic = [
        j
        for j in records
        if j.get("origin") == "periodic"
        and j.get("strategy_id") == "tdx-live-" + kind
        and not j.get("clock_controlled")
    ]
    successful = [
        j
        for j in records
        if j.get("state") == "COMPLETE"
        and j.get("finished_at")
        and not j.get("clock_controlled")
    ]
    success = max(successful, key=lambda j: at(j["finished_at"]), default=None)
    return dict(
        latest_execution=brief(records[0]) if records else None,
        latest_periodic_execution=brief(periodic[0]) if periodic else None,
        last_successful_execution=brief(success),
        last_successful_collection_at=success["finished_at"] if success else None,
        collection_facts_status="verified",
    )


class ArchivedWorkbench:
    def __init__(self, connection, schema, *, bindings=None):
        self.connection, self.schema = connection, validate_schema(schema)
        self.bindings = dict(bindings or {})
        require(
            all(
                kind in KINDS and isinstance(binding, WorkbenchReadBinding)
                for kind, binding in self.bindings.items()
            ),
            "tdx_live_binding",
        )

    def table(self, name):
        return sql.Identifier(self.schema, name)

    @staticmethod
    def validate(kind):
        require(kind in KINDS, "tdx_live_kind")

    @staticmethod
    def job(value, kind, identity):
        require(
            isinstance(value, dict)
            and value.get("kind") == kind
            and value.get("request_id") == str(identity),
            "tdx_live_archive_invalid",
        )
        return present_job(deepcopy(value))

    def jobs(self, kind):
        self.validate(kind)
        rows = self.connection.execute(
            sql.SQL(
                "SELECT request_id,job FROM {} WHERE kind=%s "
                "ORDER BY job->>'created_at' DESC,request_id"
            ).format(self.table("live_jobs")),
            (kind,),
        ).fetchall()
        return dict(jobs=[self.job(value, kind, identity) for identity, value in rows])

    def read(self, kind, identity):
        self.validate(kind)
        identity = UUID(identity)
        row = self.connection.execute(
            sql.SQL("SELECT job FROM {} WHERE kind=%s AND request_id=%s").format(
                self.table("live_jobs")
            ),
            (kind, identity),
        ).fetchone()
        if row is None:
            raise WorkbenchReadUnavailable("job_not_found", 404)
        return self.job(row[0], kind, identity)

    def status(self, kind):
        self.validate(kind)
        return workbench_status(kind, self.bindings.get(kind))

    def plan(self, kind, start, end):
        self.validate(kind)
        require(date.fromisoformat(start) <= date.fromisoformat(end), "tdx_live_range")
        binding = self.bindings.get(kind)
        if binding is None or binding.plan is None:
            raise WorkbenchReadUnavailable("tdx_live_plan_not_assembled")
        return binding.plan(start, end)

    def strategy(self, kind):
        self.validate(kind)
        require(kind not in WEEKLY_KINDS, "tdx_weekly_no_natural_strategy")
        row = self.connection.execute(
            sql.SQL("SELECT payload FROM {} WHERE kind=%s").format(
                self.table("live_strategies")
            ),
            (kind,),
        ).fetchone()
        if row is None:
            raise WorkbenchReadUnavailable("tdx_live_strategy_not_found", 404)
        value, binding = row[0], self.bindings.get(kind)
        require(
            isinstance(value, dict) and type(value.get("enabled")) is bool,
            "tdx_live_archive_invalid",
        )
        records = self.jobs(kind)["jobs"]
        if kind.endswith("daily"):
            head = self.connection.execute(
                sql.SQL("SELECT result FROM {} WHERE kind=%s").format(
                    self.table("live_heads")
                ),
                (kind,),
            ).fetchone()
            latest_period = head[0].get("end") if head else None
        else:
            observed = [
                datetime.fromisoformat(request["received_at"])
                for job in records
                if job.get("state") == "COMPLETE" and not job.get("clock_controlled")
                for request in job.get("provenance", {}).get("requests", [])
                if request.get("received_at")
            ]
            require(
                all(at.utcoffset() is not None for at in observed),
                "tdx_live_archive_invalid",
            )
            latest_period = (
                max(observed).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
                if observed
                else None
            )
        return dict(
            deepcopy(value),
            enabled=value["enabled"] and binding.capability_enabled
            if binding
            else None,
            configured_enabled=value["enabled"],
            capability_enabled=binding.capability_enabled if binding else None,
            write_eligible=False,
            id="tdx-live-" + kind,
            exists=True,
            worker_online=binding.worker_online if binding else None,
            schedule="Asia/Shanghai trading day "
            + ("15:35" if kind.endswith("daily") else "09:00"),
            **execution_facts(records, kind),
            next_scheduled_at=binding.next_scheduled_at if binding else None,
            latest_data_period=latest_period,
            latest_data_period_basis=(
                "已发布日线最大交易日；有限范围，不代表全市场完整"
                if kind.endswith("daily")
                else "已发布目录观测日；不代表历史成员生效日"
            ),
        )
