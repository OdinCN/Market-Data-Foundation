"""Explicit isolated bindings for the legacy calendar write contract."""

import fcntl
import json
import re
import shlex
import subprocess
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.ashare_calendar import (
    ASSET,
    STRATEGY,
    publication_fact,
    published_calendar_facts,
)
from market_data_foundation.historical.tdx_p0_jobs import atomic
from market_data_foundation.historical.tdx_trading_calendar import (
    SHANGHAI,
    scheduled_years,
)
from market_data_foundation.storage.tdx_p0 import P0_SCHEMA, PgStore
from market_data_foundation.web.ashare_calendar_read import (
    CalendarJsonJobs,
    CalendarReadUnavailable,
)
from market_data_foundation.web.package_store import Snapshot
from market_data_foundation.web.pce_dev_host import FULL_WORKBENCH_READ_ORIGIN

TIMER = "mdf-tdx-live-calendar-isolated.timer"
PENDING = {"QUEUED", "RUNNING"}
ADOPTED_WRITE_LISTENER = ("127.0.0.1", 18840)
ADOPTED_WRITE_ORIGIN = "http://{}:{}".format(*ADOPTED_WRITE_LISTENER)


@contextmanager
def _lock(path):
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _read_periodic_intent(directory):
    try:
        enabled = json.loads((directory / "periodic" / "intent.json").read_bytes())[
            "enabled"
        ]
        require(type(enabled) is bool, "calendar_strategy_intent")
    except FileNotFoundError:
        return True
    except OSError, KeyError, TypeError, ValueError:
        raise CalendarReadUnavailable("calendar_strategy_read_unavailable") from None
    return enabled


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
        return self._submit(command)

    def _submit(self, command, *, slot=None):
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
                if slot is not None:
                    require(
                        job.get("origin") == "periodic"
                        and job.get("strategy_id") == STRATEGY
                        and job.get("scheduled_for") == slot,
                        "calendar_request_intent_conflict",
                    )
                return job
            require(self.capability_enabled() is True, "calendar_capability_disabled")
            job = dict(
                request_id=identity,
                asset=ASSET,
                command=command,
                start=command["start"],
                end=command["end"],
                state="QUEUED",
                origin="periodic" if slot is not None else "manual",
                strategy_id=STRATEGY if slot is not None else None,
                scheduled_for=slot,
                created_at=self.clock().isoformat(),
                provider_requests=0,
                results=[],
            )
            atomic(path, job)
            return job

    def run_periodic(self):
        """Run or recover the official refresh for the current Shanghai date."""
        if self.capability_enabled() is not True or not _read_periodic_intent(
            self.directory
        ):
            return {"state": "PAUSED", "provider_requests": 0}
        now = self.clock()
        instant(now)
        slot = now.astimezone(SHANGHAI).date().isoformat()
        years = scheduled_years(now)
        identity = str(uuid5(NAMESPACE_URL, "mdf-calendar-official:" + slot))
        self._submit(
            dict(
                request_id=identity, start=f"{years[0]}-01-01", end=f"{years[-1]}-12-31"
            ),
            slot=slot,
        )
        return self.run(identity)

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
    timer_unit: str | None = None


_TIMER_PROPERTIES = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "Unit",
    "TimersCalendar",
    "NextElapseUSecRealtime",
    "LastTriggerUSec",
)
_SERVICE_PROPERTIES = (
    "Id",
    "LoadState",
    "Environment",
    "EnvironmentFiles",
    "UnsetEnvironment",
)
_TIMER_STATES = {
    "dead": "inactive",
    "waiting": "active",
    "running": "active",
    "elapsed": "active",
    "failed": "failed",
    "cleaning": "maintenance",
}
_DAILY_SCHEDULE = "*-*-* 08:00:00 Asia/Shanghai"
_CALENDAR_ENTRY = re.compile(
    r"\s*\{\s*OnCalendar=([^;{}]+?)\s*;\s*next_elapse=[^{}]+\}\s*"
)
_JOURNAL_ENV = "MDF_CALENDAR_JOURNAL"


def _valid_unit(name, suffix):
    if not isinstance(name, str) or len(name) > 255 or not name.endswith(suffix):
        return False
    stem = name.removesuffix(suffix)
    base, marker, instance = stem.partition("@")
    return bool(
        base
        and (not marker or instance)
        and re.fullmatch(r"(?:[A-Za-z0-9:_.@-]|\\x[0-9a-fA-F]{2})+", stem)
    )


def _unit_properties(unit, properties):
    output = subprocess.run(
        [
            "systemctl",
            "show",
            "--no-pager",
            "--all",
            "--property=" + ",".join(properties),
            "--",
            unit,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=2,
        env={"LC_ALL": "C", "TZ": "Asia/Shanghai"},
    ).stdout
    facts = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in properties:
            raise ValueError("calendar_timer_properties")
        if key in facts:
            # systemctl prints a separate property line for each calendar entry.
            if key != "TimersCalendar":
                raise ValueError("calendar_timer_properties")
            facts[key] += " " + value
        else:
            facts[key] = value
    # systemctl omits the EnvironmentFiles array when it has no entries.
    if set(properties) - facts.keys() - {"EnvironmentFiles"}:
        raise ValueError("calendar_timer_properties")
    return facts


def _includes_daily_schedule(value):
    entries = list(_CALENDAR_ENTRY.finditer(value))
    return "".join(entry[0] for entry in entries) == value and any(
        entry[1] == _DAILY_SCHEDULE for entry in entries
    )


def _timer_time(value):
    if value in {"", "n/a"}:
        return None
    weekday, day, time, zone = value.split()
    stamp = datetime.strptime(f"{day} {time}", "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=SHANGHAI
    )
    if (
        weekday != ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[stamp.weekday()]
        or zone != stamp.tzname()
    ):
        raise ValueError("calendar_timer_timestamp")
    return stamp.isoformat()


class SystemdCalendarTimerObserver:
    """Verify an explicitly bound system timer and service on each journal lookup."""

    def __init__(self, *, timer_unit: str, service_unit: str, journal: Path | str):
        require(_valid_unit(timer_unit, ".timer"), "calendar_timer_unit_invalid")
        require(_valid_unit(service_unit, ".service"), "calendar_service_unit_invalid")
        journal = Path(journal)
        require(journal.is_absolute(), "calendar_timer_journal_invalid")
        self.timer_unit = timer_unit
        self.service_unit = service_unit
        self.journal = journal.resolve()

    def __call__(self, journal: Path) -> CalendarTimerObservation | None:
        if journal != self.journal:
            return None
        try:
            timer = _unit_properties(self.timer_unit, _TIMER_PROPERTIES)
            state, substate = timer["ActiveState"], timer["SubState"]
            if (
                timer["Id"] != self.timer_unit
                or timer["LoadState"] != "loaded"
                or _TIMER_STATES.get(substate) != state
                or timer["Unit"] != self.service_unit
                or not _includes_daily_schedule(timer["TimersCalendar"])
            ):
                return None
            service = _unit_properties(self.service_unit, _SERVICE_PROPERTIES)
            assignment = f"{_JOURNAL_ENV}={self.journal}"
            if (
                service["Id"] != self.service_unit
                or service["LoadState"] != "loaded"
                # EnvironmentFile may override Environment at process start.
                or service.get("EnvironmentFiles")
                or {_JOURNAL_ENV, assignment}.intersection(
                    shlex.split(service["UnsetEnvironment"])
                )
            ):
                return None
            assignments = [
                item
                for item in shlex.split(service["Environment"])
                if item.partition("=")[0] == _JOURNAL_ENV
            ]
            if assignments != [assignment]:
                return None
            return CalendarTimerObservation(
                journal=journal,
                timer_state=state,
                verified=True,
                timer_substate=substate,
                next_trigger=_timer_time(timer["NextElapseUSecRealtime"]),
                last_trigger=_timer_time(timer["LastTriggerUSec"]),
                timer_unit=self.timer_unit,
            )
        except OSError, ValueError, subprocess.SubprocessError:
            return None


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
        try:
            configured = _read_periodic_intent(self.jobs.directory)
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
            source=(observation.timer_unit or TIMER) if observation else TIMER,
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


def bind_adopted_calendar_writer(
    state_file: Path, *, connector, get, worker_online, timer_unit, service_unit
) -> CalendarWriteBinding:
    """Compose the legacy-adopted calendar with its explicit write services."""
    require(
        state_file.is_absolute() and state_file.name == "state.json",
        "calendar_adopted_state_path",
    )
    state = state_file.resolve(strict=True)
    journal = state.parent / "calendar-jobs"
    require(journal.resolve(strict=True) == journal, "calendar_adopted_journal_path")
    require((journal / "refresh.lock").is_file(), "calendar_adopted_journal_missing")
    schema = json.loads(state.read_bytes())["calendar_schema"]
    require(
        isinstance(schema, str) and schema != P0_SCHEMA,
        "tdx_live_calendar_namespace",
    )

    def capability_enabled():
        try:
            locator = json.loads((journal / "configuration.json").read_bytes())
            root = Path(locator["package_store_directory"])
            if not root.is_absolute():
                return False
            config = (root / "tdx-workbench-capabilities-v2.json").read_bytes()
            snapshot = Snapshot.model_validate_json(config)
            record = snapshot.record(locator["environment_id"], "tdx")
            return bool(
                record
                and not record.credential_refs
                and "trading_calendar" in record.enabled_capability_ids
            )
        except OSError, ValueError, KeyError, TypeError:
            return False

    store = PgStore(connector, calendar_schema=schema)
    timer = SystemdCalendarTimerObserver(
        timer_unit=timer_unit, service_unit=service_unit, journal=journal
    )
    jobs = CalendarJobs(journal, store, get=get, capability_enabled=capability_enabled)
    return CalendarWriteBinding(ADOPTED_WRITE_ORIGIN, jobs, worker_online, timer)
