"""Explicit ETF list collector, journal and resident execution loop."""

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, time
from fcntl import LOCK_EX, flock
from pathlib import Path
from threading import Event, Thread
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import (
    ContractError,
    digest,
    instant,
    require,
)
from market_data_foundation.historical.tdx_etf_list_publication import (
    KIND,
    OFFLINE_REPLAY,
    STRATEGY,
    business_projection,
    canonical_fund_reader,
    publish,
    published_value,
    validate_value,
)
from market_data_foundation.historical.tdx_p0_jobs import atomic
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.historical.tdx_workbench_read import (
    WorkbenchReadUnavailable,
    execution_facts,
    present_job,
    workbench_status,
)

SCHEDULE = "Asia/Shanghai trading day 09:00"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def periodic_slot(now, state):
    instant(now)
    local = now.astimezone(SHANGHAI)
    if state is not True:
        return None, "CLOSED" if state is False else "UNKNOWN"
    if local.time() < time(9):
        return None, "BEFORE_SLOT"
    return local.date().isoformat(), "TRADING_DAY"


@contextmanager
def locked(path):
    with path.open("a") as stream:
        flock(stream, LOCK_EX)
        yield


def canonical_id(identity):
    try:
        valid = isinstance(identity, str) and str(UUID(identity)) == identity
    except ValueError:
        valid = False
    require(valid, "tdx_live_request_identity")
    return identity


class EtfListWriter:
    def __init__(
        self,
        directory,
        *,
        namespace,
        ledger_scope,
        source,
        calendar,
        capability_enabled,
        enabled=False,
        retained_contract=None,
        journal=None,
        periodic_enabled=True,
        clock=lambda: datetime.now(UTC),
        shared_ownership=None,
    ):
        require(enabled is True, "tdx_etf_list_write_opt_in_required")
        from market_data_foundation.web.tdx_etf_shared_writer import (
            SharedEtfOwnership,
        )

        shared = (
            type(shared_ownership) is SharedEtfOwnership
            and shared_ownership.namespace == namespace
            and shared_ownership.scope == ledger_scope
            and journal is not None
            and journal.scope == ledger_scope
            and retained_contract is not None
            and shared_ownership.eligible()
        )
        require(
            (
                shared
                or re.fullmatch(
                    r"mdf_p3_canonical_kernel_r1_tdx_live_etf_[a-z0-9_]+", namespace
                )
            )
            and len(namespace) <= 63,
            "tdx_etf_list_isolated_schema_required",
        )
        require(
            callable(ledger_scope)
            and callable(capability_enabled)
            and all(
                callable(getattr(source, name, None))
                for name in ("scope", "for_scope", "collect")
            )
            and callable(getattr(calendar, "trading_calendar", None)),
            "tdx_etf_list_bindings_required",
        )
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.namespace, self.ledger_scope = namespace, ledger_scope
        self.source, self.calendar = source, calendar
        self.capability_enabled, self.clock = capability_enabled, clock
        self.retained_contract = retained_contract
        require(type(periodic_enabled) is bool, "tdx_live_periodic_opt_in")
        self.journal, self.periodic_enabled = journal, periodic_enabled
        self.worker = None
        self.periodic_error = None
        self.worker_error = None
        self.stopping = Event()
        manifest = self.directory / "binding.json"
        with locked(self.directory / "intent.lock"):
            if not manifest.exists():
                atomic(manifest, dict(namespace=namespace, kind=KIND))
            require(
                json.loads(manifest.read_bytes())
                == dict(namespace=namespace, kind=KIND),
                "tdx_etf_list_journal_binding_conflict",
            )

    def path(self, identity):
        return self.directory / (canonical_id(identity) + ".json")

    def _read(self, identity):
        if self.journal is not None:
            job = self.journal.read(identity)
        else:
            try:
                job = json.loads(self.path(identity).read_bytes())
            except FileNotFoundError:
                raise WorkbenchReadUnavailable("job_not_found", 404) from None
        require(
            job["kind"] == KIND and job["request_id"] == identity,
            "tdx_live_archive_invalid",
        )
        return job

    def _save(self, job):
        if self.journal is None:
            atomic(self.path(job["request_id"]), job)
        else:
            self.journal.save(job)

    def read(self, kind, identity):
        return present_job(self._read(str(UUID(identity))))

    def jobs(self, kind):
        jobs, errors = [], []
        identities = (
            self.journal.identities()
            if self.journal is not None
            else [path.stem for path in self.directory.glob("*.json")]
        )
        for identity in identities:
            if re.fullmatch(r"[0-9a-f-]{36}", identity):
                try:
                    job = self._read(identity)
                    instant(datetime.fromisoformat(job["created_at"]))
                    jobs.append(present_job(job))
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    WorkbenchReadUnavailable,
                ):
                    errors.append(
                        dict(
                            request_id=identity,
                            classification="tdx_live_archive_invalid",
                        )
                    )
        result = dict(
            jobs=sorted(
                jobs,
                key=lambda job: (job["created_at"], job["request_id"]),
                reverse=True,
            )
        )
        if errors:
            result["read_errors"] = errors
        return result

    def _has_unresolved(self):
        journal = self.jobs(KIND)
        return bool(journal.get("read_errors")) or any(
            job["state"] == "UNKNOWN" for job in journal["jobs"]
        )

    def online(self):
        return bool(
            self.worker
            and self.worker.is_alive()
            and not self.stopping.is_set()
            and not self.worker_error
        )

    def _enabled(self):
        return self.capability_enabled() is True

    def status(self, kind):
        online = self.online()
        enabled = self._enabled()
        blocked = self._has_unresolved()
        return dict(
            workbench_status(KIND),
            binding_status="BOUND",
            capability_enabled=enabled,
            worker_online=online,
            write_eligible=enabled and online and not blocked,
        )

    def _submit(self, identity, *, slot=None, clock_controlled=False):
        origin = "periodic" if slot else "manual"
        strategy = STRATEGY if slot else None
        intent = dict(mode="default")
        try:
            job = self._read(identity)
        except WorkbenchReadUnavailable as error:
            if error.status != 404:
                raise
        else:
            require(
                job.get("intent", dict(mode="default")) == intent
                and (
                    job.get("origin"),
                    job.get("strategy_id"),
                    job.get("scheduled_for"),
                )
                == (origin, strategy, slot),
                "tdx_live_request_intent_conflict",
            )
            return job
        require(self._enabled(), "tdx_live_capability_not_enabled")
        require(
            not self._has_unresolved(),
            "tdx_live_publication_unresolved",
        )
        scope = self.source.scope(KIND)
        require(isinstance(scope, dict) and bool(scope), "tdx_live_scope_unavailable")
        mode = scope.get("acquisition_mode", "live")
        require(mode in ("live", OFFLINE_REPLAY), "tdx_fund_acquisition_mode")
        now = self.clock()
        job = dict(
            kind=KIND,
            request_id=identity,
            intent=intent,
            state="QUEUED",
            origin=origin,
            strategy_id=strategy,
            scheduled_for=slot,
            clock_controlled=clock_controlled,
            acquisition_mode=mode,
            created_at=now.isoformat(),
            snapshot_day=now.astimezone(SHANGHAI).date().isoformat(),
            provider_requests=0,
            adopted_scope=scope,
        )
        self._save(job)
        return job

    def submit(self, identity):
        canonical_id(identity)
        with locked(self.directory / "intent.lock"):
            return present_job(self._submit(identity))

    def _policy(self):
        if self.journal is not None:
            policy = self.journal.policy()
            policy.setdefault("audit", [])
        else:
            try:
                policy = json.loads((self.directory / "strategy.json").read_bytes())
            except FileNotFoundError:
                return dict(enabled=False, audit=[])
        require(
            isinstance(policy, dict)
            and type(policy.get("enabled")) is bool
            and isinstance(policy.get("audit"), list),
            "tdx_live_archive_invalid",
        )
        return policy

    def set_strategy(self, enabled):
        require(type(enabled) is bool, "tdx_live_strategy_intent")
        with locked(self.directory / "intent.lock"):
            require(not enabled or self._enabled(), "tdx_live_capability_not_enabled")
            policy = self._policy()
            policy["enabled"] = enabled
            policy["audit"].append(
                dict(
                    kind=KIND,
                    action="strategy_intent",
                    enabled=enabled,
                    at=self.clock().isoformat(),
                )
            )
            if self.journal is None:
                atomic(self.directory / "strategy.json", policy)
            else:
                self.journal.save_policy(policy)
        return self.strategy(KIND)

    def strategy(self, kind):
        online = self.online()
        configured, capability = self._policy()["enabled"], self._enabled()
        records = self.jobs(KIND)["jobs"]
        observed = [
            datetime.fromisoformat(item["received_at"])
            for job in records
            if job["state"] == "COMPLETE" and not job.get("clock_controlled")
            for item in job.get("provenance", {}).get("requests", [])
        ]
        return dict(
            id=STRATEGY,
            exists=True,
            configured_enabled=configured,
            enabled=configured and capability and self.periodic_enabled,
            capability_enabled=capability,
            write_eligible=capability or configured,
            worker_online=online,
            schedule=SCHEDULE,
            periodic_error=self.periodic_error,
            latest_data_period=max(observed).astimezone(SHANGHAI).date().isoformat()
            if observed
            else None,
            latest_data_period_basis="已发布目录观测日；不代表历史成员生效日",
            **execution_facts(records, KIND),
        )

    def tick(self, now=None, *, clock_controlled=False):
        require(now is None or clock_controlled, "tdx_live_clock_opt_in")
        if not self.periodic_enabled:
            return None
        at = self.clock() if now is None else now
        instant(at)
        day = at.astimezone(SHANGHAI).date()
        with locked(self.directory / "intent.lock"):
            if not self._policy()["enabled"] or not self._enabled():
                return None
            state = self.calendar.trading_calendar(as_of=at, start=day, end=day).get(
                day
            )
            slot, _ = periodic_slot(at, state)
            if slot is None or self._has_unresolved():
                return None
            identity = str(uuid5(NAMESPACE_URL, f"mdf:{self.namespace}:{KIND}:{slot}"))
            return self._submit(identity, slot=slot, clock_controlled=clock_controlled)

    def fund_reader(self):
        return canonical_fund_reader(self.ledger_scope, self.clock)

    def _execute(self, job):
        identity = job["request_id"]
        artifact = self.directory / KIND / identity
        stage = artifact / "staged.json"
        previous_state = job["state"]
        from market_data_foundation.runtime.retained_artifacts import retained_stage

        staged_read = retained_stage(stage, resuming=previous_state != "QUEUED")
        mode = job.get("acquisition_mode", "live")
        job.setdefault("started_at", self.clock().isoformat())
        job["state"] = "RUNNING"
        self._save(job)
        publishing = previous_state != "QUEUED" and staged_read is not None
        requests = None
        try:
            with self.ledger_scope() as ledger:
                clock = getattr(ledger, "server_now", self.clock)
                if staged_read is not None:
                    value, provenance, requests = json.loads(staged_read.read_bytes())
                else:
                    require(
                        previous_state == "QUEUED"
                        or (
                            previous_state == "RUNNING"
                            and job["adopted_scope"].get("scope_mode") == "directory"
                        ),
                        "tdx_live_interrupted_before_stage",
                    )
                    artifact.mkdir(parents=True, exist_ok=True, mode=0o700)
                    source = self.source.for_scope(KIND, job["adopted_scope"])
                    value, provenance, requests = source.collect(KIND, artifact, ledger)
                    require(
                        type(requests) is int and requests >= 0,
                        "tdx_live_provider_requests",
                    )
                    provenance = dict(
                        provenance,
                        mode=mode,
                        artifact=str(artifact),
                        normalized_at=clock().isoformat(),
                        provider_requests=requests,
                        publication_request_id=identity,
                    )
                    for item in provenance["requests"]:
                        start = datetime.fromisoformat(item["requested_at"])
                        end = datetime.fromisoformat(item["received_at"])
                        instant(start)
                        instant(end)
                        require(
                            start
                            <= end
                            <= datetime.fromisoformat(provenance["normalized_at"]),
                            "tdx_live_receipt_time",
                        )
                    require(bool(provenance["requests"]), "tdx_live_receipts_missing")
                    atomic(stage, [value, provenance, requests])
                require(provenance.get("mode") == mode, "tdx_fund_acquisition_mode")
                if mode == OFFLINE_REPLAY:
                    require(
                        requests == 0
                        and bool(provenance.get("raw_responses"))
                        and bool(provenance.get("response_manifest_sha256")),
                        "tdx_fund_replay_evidence",
                    )
                token = f"{STRATEGY}-{identity}"
                own_publication = ledger.publication_by_occurrence(
                    token + "-occurrence"
                )
                release, previous = published_value(ledger, clock())
                validate_value(value, None if own_publication else previous)
                fingerprint = digest(encoded(business_projection(value)))
                unchanged = (
                    not own_publication
                    and previous is not None
                    and previous.get("fund_directory_schema")
                    == value["fund_directory_schema"]
                    and fingerprint == digest(encoded(business_projection(previous)))
                )
                if unchanged:
                    version = release["version"]
                    publisher = previous["provenance"].get("publication_request_id")
                    if not publisher and version.startswith(STRATEGY + "-"):
                        try:
                            publisher = canonical_id(
                                version.removeprefix(STRATEGY + "-")
                            )
                        except ContractError:
                            publisher = None
                else:
                    publishing = True
                    require(self._enabled(), "tdx_live_capability_not_enabled")
                    version = publish(
                        ledger,
                        clock,
                        value,
                        provenance,
                        identity,
                        requests,
                        retained_contract=self.retained_contract,
                    )
                    publisher = identity
                job.update(
                    state="COMPLETE",
                    classification=None,
                    publication_request_id=publisher,
                    rows=len(value["rows"]),
                    versions=[version],
                    unchanged=bool(unchanged),
                    new_versions=0 if unchanged else 1,
                    acquired_rows=len(value["rows"]),
                    business_fingerprint=fingerprint,
                    provider_requests=requests,
                    provider_requests_complete=provenance.get(
                        "provider_requests_complete", True
                    ),
                    provenance=dict(
                        requests=[
                            {k: item[k] for k in ("requested_at", "received_at")}
                            for item in provenance["requests"]
                        ],
                        sdk_commit=provenance["sdk_commit"],
                    ),
                )
        except Exception as error:
            classification = (
                error.args[0]
                if isinstance(error, ContractError)
                and error.args
                and error.args[0]
                in {
                    "tdx_live_capability_not_enabled",
                    "tdx_etf_list_operation_busy",
                    "tdx_etf_list_retained_contract_mismatch",
                    "tdx_live_interrupted_before_stage",
                    "tdx_live_provider_requests",
                    "tdx_live_receipt_time",
                    "tdx_live_receipts_missing",
                    "tdx_fund_acquisition_mode",
                    "tdx_fund_replay_evidence",
                    "tdx_fund_directory_schema",
                    "tdx_fund_member_budget",
                    "tdx_fund_member_identity",
                    "tdx_fund_source_report",
                    "tdx_fund_source_incomplete",
                    "tdx_fund_native_source_unavailable",
                    "tdx_fund_native_group_source_lost_requires_review",
                }
                else type(error).__name__
            )
            job.update(
                state="UNKNOWN" if publishing else "FAILED",
                classification=classification,
                provider_requests=requests
                if requests is not None
                else job["provider_requests"],
                provider_requests_complete=requests is not None,
            )
        job["finished_at"] = (
            None if job["state"] == "UNKNOWN" else self.clock().isoformat()
        )
        self._save(job)
        return job

    def run_next(self, *, recover_unknown=False):
        with locked(self.directory / "execution.lock"):
            if not self._enabled():
                return None
            journal = self.jobs(KIND)
            if journal.get("read_errors"):
                return None
            jobs = list(reversed(journal["jobs"]))
            unknown = next((job for job in jobs if job["state"] == "UNKNOWN"), None)
            if unknown:
                return self._execute(unknown) if recover_unknown else None
            pending = next(
                (job for job in jobs if job["state"] in {"RUNNING", "QUEUED"}), None
            )
            return self._execute(pending) if pending else None

    def start(self):
        require(self.worker is None, "tdx_live_worker_already_started")

        def work():
            recover = True
            last_minute = None
            while not self.stopping.is_set():
                try:
                    minute = self.clock().replace(second=0, microsecond=0)
                    if minute != last_minute:
                        try:
                            self.tick()
                        except Exception as error:
                            self.periodic_error = type(error).__name__
                        else:
                            self.periodic_error = None
                        last_minute = minute
                    job = self.run_next(recover_unknown=recover)
                except Exception as error:
                    self.worker_error = type(error).__name__
                    self.stopping.wait(1)
                    continue
                self.worker_error = None
                recover = False
                if job is None:
                    self.stopping.wait(0.25)

        self.worker = Thread(target=work, name="tdx-etf-list", daemon=True)
        self.worker.start()

    def close(self):
        self.stopping.set()
        if self.worker is not None:
            self.worker.join()
