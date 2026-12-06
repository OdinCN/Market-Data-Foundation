"""Explicit isolated bindings for the legacy calendar write contract."""

import fcntl
import json
import re
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.ashare_calendar import (
    ASSET,
    STRATEGY,
    publication_fact,
    published_calendar_facts,
)
from market_data_foundation.historical.tdx_p0_jobs import atomic
from market_data_foundation.web.ashare_calendar_read import (
    CalendarJsonJobs,
    CalendarReadUnavailable,
)
from market_data_foundation.web.pce_dev_host import FULL_WORKBENCH_READ_ORIGIN

TIMER = "mdf-tdx-live-calendar-isolated.timer"
PENDING = {"QUEUED", "RUNNING"}


@contextmanager
def _lock(path):
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class CalendarJobs(CalendarJsonJobs):
    """Journal and worker entry points over an explicitly supplied store and getter."""

    def __init__(self, directory, store, *, get, capability_enabled, clock=None):
        require(store is not None, "calendar_write_store_required")
        require(callable(get), "calendar_source_getter_required")
        require(callable(capability_enabled), "calendar_capability_check_required")
        super().__init__(Path(directory).resolve())
        self.store = store
        self.get = get
        self.capability_enabled = capability_enabled
        self.clock = clock if clock is not None else lambda: datetime.now(UTC)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def submit(self, command):
        require(
            isinstance(command, dict)
            and set(command) == {"request_id", "start", "end"},
            "calendar_request_fields",
        )
        identity = command["request_id"]
        path = self.path(identity)
        start, end = (
            date.fromisoformat(command["start"]),
            date.fromisoformat(command["end"]),
        )
        require(
            1990 <= start.year <= end.year <= 2100
            and start <= end
            and end.year - start.year <= 4,
            "calendar_refresh_range",
        )
        with _lock(path.with_suffix(".lock")):
            try:
                job = self.read(identity)
            except CalendarReadUnavailable as error:
                if error.classification != "job_not_found":
                    raise
            else:
                require(job["command"] == command, "calendar_request_intent_conflict")
                return job
            require(self.capability_enabled() is True, "calendar_capability_disabled")
            job = dict(
                request_id=identity,
                asset=ASSET,
                command=command,
                start=command["start"],
                end=command["end"],
                state="QUEUED",
                origin="manual",
                strategy_id=None,
                scheduled_for=None,
                created_at=self.clock().isoformat(),
                provider_requests=0,
                results=[],
            )
            atomic(path, job)
            return job

    def run(self, identity):
        from scripts.mdf_tdx_trading_calendar import prepare_calendar, publish_calendar

        path = self.path(identity)
        with _lock(self.directory / "refresh.lock"):
            job = self.read(identity)
            if job["state"] not in PENDING:
                return job
            if self.capability_enabled() is not True:
                return dict(job, paused_reason="calendar_capability_disabled")
            if job["state"] == "RUNNING":
                job["restart_count"] = job.get("restart_count", 0) + 1
            job.setdefault("started_at", self.clock().isoformat())
            job["state"] = "RUNNING"
            atomic(path, job)

            def get(url):
                require(
                    self.capability_enabled() is True, "calendar_capability_disabled"
                )
                job["provider_requests"] += 1
                atomic(path, job)
                return self.get(url)

            try:
                results = []
                for year in range(
                    date.fromisoformat(job["start"]).year,
                    date.fromisoformat(job["end"]).year + 1,
                ):
                    artifact = self.directory / identity / str(year)
                    artifact.mkdir(parents=True, exist_ok=True, mode=0o700)
                    holidays, result = prepare_calendar(
                        year, get=get, artifact=artifact
                    )
                    result = publish_calendar(self.store, holidays, result)
                    current = publication_fact(
                        self.store.trading_calendar_publication(
                            year, as_of=self.clock()
                        )
                    )
                    match result["state"]:
                        case "PUBLISHED":
                            outcome = "NEW_PUBLICATION"
                        case "RETAINED_HIGHER_AUTHORITY":
                            outcome = "FETCHED_LOWER_AUTHORITY_CACHE_RETAINED"
                        case "UNAVAILABLE":
                            outcome = (
                                "SOURCE_FAILED_CACHE_RETAINED"
                                if current
                                else "SOURCE_FAILED_NO_COVERAGE"
                            )
                        case _:
                            outcome = "FETCHED_UNCHANGED"
                    results.append(
                        dict(result, outcome=outcome, effective_publication=current)
                    )
                    job["results"] = results
                    atomic(path, job)
                covered = all(result["effective_publication"] for result in results)
                if not covered:
                    job["state"] = "FAILED"
                elif any(r["outcome"].startswith("SOURCE_FAILED") for r in results):
                    job["state"] = "PARTIAL"
                else:
                    job["state"] = "COMPLETE"
            except Exception as error:
                job.update(state="FAILED", classification=type(error).__name__)
            job["finished_at"] = self.clock().isoformat()
            atomic(path, job)
            return job

    def run_next(self):
        pending = next(
            (j for j in reversed(self.list()) if j["state"] in PENDING), None
        )
        if pending is not None:
            return self.run(pending["request_id"])
        return None


@dataclass(frozen=True)
class CalendarTimerObservation:
    """A timer observation with an explicit current verification for its journal."""

    journal: Path
    timer_state: str
    verified: bool = False
    timer_substate: str | None = None
    next_trigger: str | None = None
    last_trigger: str | None = None


@dataclass(frozen=True)
class CalendarWriteBinding:
    origin: str
    jobs: CalendarJobs
    worker_online: Callable[[], bool]
    # Called for each observation. Only a check of the current timer may return
    # verified=True. Retained sightings and intent files cannot authorize writes.
    observe_timer: Callable[[Path], CalendarTimerObservation | None]
    history_scope: Callable | None = None

    def __post_init__(self):
        require(isinstance(self.origin, str), "calendar_write_origin_invalid")
        origin = urlsplit(self.origin)
        require(
            origin.scheme in {"http", "https"}
            and self.origin == f"{origin.scheme}://{origin.netloc}"
            and re.fullmatch(r"[a-z0-9.\-:\[\]]+", origin.netloc)
            and origin.hostname
            and origin.port != 0
            and self.origin != FULL_WORKBENCH_READ_ORIGIN,
            "calendar_write_origin_invalid",
        )
        require(isinstance(self.jobs, CalendarJobs), "calendar_write_jobs_required")
        require(callable(self.worker_online), "calendar_worker_check_required")
        require(callable(self.observe_timer), "calendar_timer_check_required")

    @property
    def clock(self):
        return self.jobs.clock

    def calendar_scope(self):
        return nullcontext(self.jobs.store)

    def timer(self):
        try:
            observation = self.observe_timer(self.jobs.directory)
        except Exception:
            return None
        if (
            isinstance(observation, CalendarTimerObservation)
            and observation.verified is True
            and observation.journal == self.jobs.directory
            and isinstance(observation.timer_state, str)
            and observation.timer_state not in {"", "UNVERIFIED"}
        ):
            return observation
        return None

    def strategy(self, *, years=None):
        path = self.jobs.directory / "periodic" / "intent.json"
        try:
            try:
                configured = json.loads(path.read_bytes())["enabled"]
            except FileNotFoundError:
                configured = True
            require(type(configured) is bool, "calendar_strategy_intent")
            return self._strategy(configured, self.timer(), years=years)
        except Exception:
            raise CalendarReadUnavailable(
                "calendar_strategy_read_unavailable"
            ) from None

    def update_strategy(self, command):
        require(
            isinstance(command, dict) and set(command) == {"enabled"},
            "calendar_strategy_fields",
        )
        enabled = command["enabled"]
        require(type(enabled) is bool, "calendar_strategy_intent")
        observation = self.timer()
        require(observation is not None, "calendar_not_authorized")
        result = self._strategy(enabled, observation)
        require(result["write_eligible"], "calendar_not_authorized")
        target = self.jobs.directory / "periodic"
        target.mkdir(exist_ok=True, mode=0o700)
        with _lock(target / "intent.lock"):
            atomic(target / "intent.json", {"enabled": enabled})
            return result

    def _strategy(self, configured, observation, *, years=None):
        online = self.worker_online() is True
        capability = self.jobs.capability_enabled() is True
        records = self.jobs.list()
        periodic = next(
            (job for job in records if job.get("origin") == "periodic"), None
        )
        verified_periodic = next(
            (
                job
                for job in records
                if job.get("origin") == "periodic" and not job.get("clock_controlled")
            ),
            None,
        )
        successes = []
        for job in records:
            if job.get("state") != "COMPLETE" or job.get("clock_controlled"):
                continue
            try:
                at = datetime.fromisoformat(job.get("finished_at") or "")
            except TypeError, ValueError:
                continue
            if at.utcoffset() is not None:
                successes.append((at, job))
        success = max(successes, key=lambda item: item[0], default=(None, None))[1]
        if years is None:
            years = published_calendar_facts(self.jobs.store, as_of=self.clock())
        last = max(years, key=lambda year: year["year"], default=None)
        period = None
        if last:
            qualification = (
                "交易所已确认" if last["exchange_confirmed"] else "预排，待交易所确认"
            )
            period = f"{last['year']} 年度（{qualification}）"
        return dict(
            id=STRATEGY,
            enabled=configured and capability,
            configured_enabled=configured,
            capability_enabled=capability,
            worker_online=online,
            write_eligible=online and observation is not None,
            schedule="每日 08:00（北京时间）",
            source=TIMER,
            latest_execution=periodic,
            latest_any_execution=records[0] if records else None,
            latest_periodic_execution=_execution_brief(verified_periodic),
            last_successful_collection_at=success["finished_at"] if success else None,
            last_successful_execution=_execution_brief(success),
            collection_facts_status="verified",
            latest_data_period=period,
            latest_data_period_basis="已发布官方日历覆盖年度；不代表行情持有期",
            note=(
                "周期暂停仅跳过后续定时刷新。数据源中的官方采集能力停用时，"
                "手动与定时均停止取源，保留本地日历及原策略；重新启用后可恢复。"
            ),
            timer_state=observation.timer_state if observation else "UNVERIFIED",
            timer_substate=observation.timer_substate if observation else None,
            next_trigger=observation.next_trigger if observation else None,
            last_trigger=observation.last_trigger if observation else None,
        )


def _execution_brief(job):
    if job is None:
        return None
    return {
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
