"Resumable DEV all-A daily jobs. Commit receipts precede page checkpoints."

import fcntl
import json
import logging
import os
import re
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from queue import Empty, Queue
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_p0_roster import lifecycle
from market_data_foundation.historical.tdx_p0_source import (
    TdxError,
    classify,
    encoded,
    verify_wire,
)
from market_data_foundation.historical.tdx_roster import BINDING as ROSTER_BINDING
from market_data_foundation.historical.tdx_roster import (
    directory_trading_name,
    published,
    require_usable,
)
from market_data_foundation.historical.tdx_roster_verification import (
    REVISION,
    absence,
    directory_member,
    verify_steps,
)
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.integration.tdx_daily_ingest import native_bar
from market_data_foundation.runtime.retained_artifacts import RetainedArtifacts
from market_data_foundation.storage.tdx_daily_pg import PRIMARY_SOURCE, Batch

MARKETS = {0: "SZ", 1: "SH", 2: "BJ"}


def record_lock(stream, *, observe):
    """Query or mark byte zero of THIS executor file; never enumerate processes."""
    # Supported release is Linux amd64. Other ABIs do not establish absence.
    machine = os.uname()
    if (
        machine.sysname != "Linux"
        or machine.machine != "x86_64"
        or struct.calcsize("P") != 8
        or struct.calcsize("@hhqqi4x") != 32
    ):
        return None
    # Linux amd64 UAPI (fcntl.h). A bundled CPython may omit the names.
    # An unsupported kernel/filesystem still gives UNKNOWN, never free.
    operation = (
        getattr(fcntl, "F_OFD_GETLK", 36)
        if observe
        else getattr(fcntl, "F_OFD_SETLK", 37)
    )
    layout = struct.Struct("@hhqqi4x")
    request = layout.pack(fcntl.F_WRLCK, os.SEEK_SET, 0, 1, 0)
    try:
        answer = fcntl.fcntl(stream, operation, request)
    except OSError:
        return None
    return layout.unpack(answer)[0]


def refresh_after_publication(store, day=None):
    """A projection failure must not turn durable inputs into a failed job."""
    refresh = getattr(store, "refresh_derived_weeks", None)
    if refresh is not None:
        try:
            refresh(day)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Stock weekly projection pending retry (%s)", classify(error)
            )


def strategy_slot_id(day, action):
    return str(uuid5(NAMESPACE_URL, f"mdf-tdx-p0:{day}:{action}"))


def now():
    return datetime.now(UTC).isoformat()


def latest_day(at=None):
    local = (at or datetime.now(UTC)).astimezone(ZoneInfo("Asia/Shanghai"))
    return (
        local.date()
        if (local.hour, local.minute) >= (15, 5)
        else local.date() - timedelta(days=1)
    )


def atomic(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        stream.write(encoded(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate(command):
    require(
        type(command) is dict
        and set(command)
        <= {"request_id", "action", "start", "end", "markets", "instruments"},
        "tdx_job_shape",
    )
    request_id = str(UUID(command["request_id"]))
    require(request_id == command["request_id"], "tdx_request_id")
    action = command["action"]
    require(action in {"universe", "init", "update"}, "tdx_action")
    markets = command.get("markets", [0, 1, 2])
    require(
        type(markets) is list
        and bool(markets)
        and all(type(m) is int and m in MARKETS for m in markets)
        and len(markets) == len(set(markets)),
        "tdx_markets",
    )
    latest = (
        datetime.now(ZoneInfo("Asia/Shanghai")).date()
        if action == "universe"
        else latest_day()
    )
    end = date.fromisoformat(command.get("end", latest.isoformat()))
    start = date.fromisoformat(
        command.get(
            "start",
            (
                date(1990, 1, 1) if action == "init" else end - timedelta(days=14)
            ).isoformat(),
        )
    )
    require(date(1990, 1, 1) <= start <= end <= latest, "tdx_after_close_range")
    instruments = command.get("instruments")
    require(
        instruments is None
        or type(instruments) is list
        and 1 <= len(instruments) <= 10000
        and len(set(instruments)) == len(instruments)
        and all(
            type(s) is str and re.fullmatch(r"[012]:[0-9]{6}", s) for s in instruments
        ),
        "tdx_instruments",
    )
    return dict(
        request_id=request_id,
        action=action,
        start=start.isoformat(),
        end=end.isoformat(),
        markets=markets,
        instruments=instruments,
    )


def pending_row(pending):
    """Read exactly the bytes named by the saved receipt."""
    bound = RetainedArtifacts.from_env()
    path = (
        bound.file(pending["path"], sha256=pending["sha256"])
        if bound is not None
        else Path(pending["path"])
    )
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == pending["sha256"], "tdx_retained_digest")
    return json.loads(raw)


def batch_from_pending(pending):
    return batch_from_row(pending, pending_row(pending))


def batch_from_row(pending, row):
    sent, wire = verify_wire(row)
    r = row["request"]
    bars = tuple(
        native_bar(r["market"], r["code"], b)
        for b in row["source_projection"]["List"] or []
        if pending["start"] <= b["Time"][:10] <= pending["end"]
    )
    if not bars:
        return None
    received = datetime.fromisoformat(row["received_at"])
    proof = dict(
        request_index=0,
        received_at=row["received_at"],
        line_sha256=pending["sha256"],
        wire_sha256=sha256(wire).hexdigest(),
        request_sha256=sha256(sent).hexdigest(),
        projection_sha256=sha256(encoded(row["source_projection"])).hexdigest(),
    )
    return Batch(
        pending["batch_id"],
        PRIMARY_SOURCE,
        received,
        datetime.fromisoformat(pending["admitted_at"]),
        bars,
        {f"{r['market']}:{r['code']}": [proof]},
        True,
        True,
        min(b.trading_day for b in bars),
        max(b.trading_day for b in bars),
    )


def listed_window(command, evidence):
    listed = evidence.get("listing_date")
    delisted = evidence.get("delist_date")
    if not listed or not delisted or listed >= delisted:
        return None
    start = date.fromisoformat(max(command["start"], listed))
    end = min(
        date.fromisoformat(command["end"]),
        date.fromisoformat(delisted) - timedelta(days=1),
    )
    if start <= end:
        return start, end
    return None


class DailyJobs:
    def __init__(self, directory, store, source_factory, *, workers=4):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.store = store
        self.source_factory = source_factory
        require(type(workers) is int and 1 <= workers <= 8, "tdx_worker_budget")
        self.workers = workers
        self.save_lock = threading.RLock()
        self._summary_lock = threading.Lock()
        self._terminal_summaries = {}

    def path(self, identity):
        require(str(UUID(identity)) == identity, "tdx_request_id")
        return self.directory / (identity + ".json")

    @contextmanager
    def lock(self, identity):
        with self.path(identity).with_suffix(".lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise TdxError("job_running") from None
            # The existing flock remains the authoritative write protocol.
            # An optional OFD marker gives readers a passive per-inode probe.
            record_lock(stream, observe=False)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def read(self, identity, *, inspect_lock=True):
        path = self.path(identity)
        if not path.exists():
            raise TdxError("job_not_found")
        record = json.loads(path.read_bytes())
        record.pop("completed_step_count", None)
        if "step_refs" in record:
            directory = self.directory / identity
            base_path = directory / "base.json"
            refs = record.pop("step_refs")
            base = (
                json.loads(base_path.read_bytes())
                if base_path.exists()
                else [None] * len(refs)
            )
            record["steps"] = [
                json.loads((directory / (key + ".json")).read_bytes())
                if (directory / (key + ".json")).exists()
                else item
                for key, item in zip(refs, base)
            ]
        return self._with_recovery_state(identity, record) if inspect_lock else record

    def _with_recovery_state(self, identity, record):
        if record["state"] not in {"RUNNING", "QUEUED"}:
            return record
        lock = self.path(identity).with_suffix(".lock")
        try:
            with lock.open("rb") as stream:
                observation = record_lock(stream, observe=True)
        except FileNotFoundError:
            reason = "missing"
        except PermissionError:
            reason = "permission_denied"
        except OSError:
            reason = "unavailable"
        else:
            if observation == fcntl.F_WRLCK:
                return dict(record, lock_observation="exclusive_held")
            # F_OFD_GETLK cannot see old flock-only executors. A free or
            # unreadable observation is not permission to declare one dead.
            reason = (
                "existing_unverified"
                if observation == fcntl.F_UNLCK
                else "observation_unavailable"
            )
        return dict(
            record, lock_observation=reason, execution_state="UNKNOWN", recoverable=None
        )

    def list(self):
        return sorted(
            [
                self.read(p.stem)
                for p in self.directory.glob("*.json")
                if p.stem != "strategy"
            ],
            key=lambda j: j["created_at"],
            reverse=True,
        )

    def summaries(self, *, read_errors=None, action=None):
        # Concurrent workbench tabs often request the same legacy journals. Only
        # one reader rebuilds their terminal summaries per atomic header version.
        with self._summary_lock:
            rows = []
            for path in self.directory.glob("*.json"):
                if path.stem == "strategy":
                    continue
                try:
                    if action is not None:
                        header = json.loads(path.read_bytes())
                        if header.get("command", {}).get("action") != action:
                            continue
                    row = self._summary(path)
                    if read_errors is not None and (
                        row["request_id"] != path.stem
                        or row["command"]["action"]
                        not in {"universe", "init", "update"}
                        or not isinstance(row["command"]["end"], str)
                        or not isinstance(row["created_at"], str)
                    ):
                        raise TdxError("tdx_job_header_invalid")
                    rows.append(row)
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    AttributeError,
                    TdxError,
                ) as error:
                    if read_errors is None:
                        raise
                    read_errors.append(
                        dict(
                            request_id=path.stem,
                            classification="tdx_job_unreadable",
                            cause_classification=classify(error),
                        )
                    )
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def summary(self, identity):
        with self._summary_lock:
            return self._summary(self.path(identity))

    def detail_summary(self, identity):
        """Read task facts without opening shards or waiting for list rebuilds."""
        path = self.path(identity)
        if not path.exists():
            raise TdxError("job_not_found")
        record = json.loads(path.read_bytes())
        refs = record.pop("step_refs", None)
        steps = record.pop("steps", None)
        complete = record.pop("completed_step_count", None)
        if refs is not None:
            count = len(refs)
        elif isinstance(steps, list):
            count = len(steps)
            complete = sum(s["state"] == "COMPLETE" for s in steps)
        else:
            raise TdxError("tdx_job_steps_unavailable")
        return dict(
            self._with_recovery_state(identity, record),
            step_count=count,
            complete_steps=complete,
            steps_paging=True,
        )

    def step_page(self, identity, *, offset=0, limit=25, search=""):
        path = self.path(identity)
        if not path.exists():
            raise TdxError("job_not_found")
        record = json.loads(path.read_bytes())
        refs = record.get("step_refs")
        if refs is None:
            base = record.get("steps")
        else:
            base_path = self.directory / identity / "base.json"
            base = (
                json.loads(base_path.read_bytes())
                if base_path.exists()
                else [None] * len(refs)
            )
        if not isinstance(base, list) or (refs is not None and len(base) != len(refs)):
            raise TdxError("tdx_job_steps_unavailable")

        def read(index):
            value = base[index]
            if refs is not None:
                key = refs[index]
                require(
                    isinstance(key, str) and re.fullmatch(r"[012]-[0-9]{6}", key),
                    "tdx_job_step_reference_invalid",
                )
                shard = self.directory / identity / (key + ".json")
                if shard.exists():
                    value = json.loads(shard.read_bytes())
            if not isinstance(value, dict) or "state" not in value:
                raise TdxError("tdx_job_steps_unavailable")
            return value

        indexes = range(len(base))
        if search:
            needle = search.casefold()

            def matches(index):
                value = read(index)
                return (
                    needle
                    in " ".join(
                        str(value.get(k, ""))
                        for k in ("instrument", "classification", "state")
                    ).casefold()
                )

            indexes = [i for i in indexes if matches(i)]
        total = len(indexes)
        return dict(
            request_id=identity,
            steps=[read(i) for i in indexes[offset : offset + limit]],
            total=total,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < total else None,
        )

    def _summary(self, path):
        stat = path.stat()
        version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        cached = self._terminal_summaries.get(path.stem)
        if cached and cached[0] == version:
            return cached[1]
        record = json.loads(path.read_bytes())
        if "step_refs" in record and "completed_step_count" not in record:
            record = self.read(path.stem)
        if "step_refs" in record:
            count = len(record.pop("step_refs"))
            complete = record.pop("completed_step_count")
        else:
            steps = record.pop("steps")
            count = len(steps)
            complete = sum(step["state"] == "COMPLETE" for step in steps)
        row = self._with_recovery_state(path.stem, record)
        row.update(step_count=count, complete_steps=complete)
        if row["state"] in {"COMPLETE", "PARTIAL"}:
            self._terminal_summaries[path.stem] = (version, row)
        return row

    def save(self, record, step=None):
        with self.save_lock:
            self._save(record, step)

    def _save(self, record, step=None):
        record["updated_at"] = now()
        value = record
        if record["command"]["action"] != "universe" and record["steps"]:
            directory = self.directory / record["request_id"]
            directory.mkdir(exist_ok=True)
            if not (directory / "base.json").exists():
                atomic(directory / "base.json", record["steps"])
            selected = [step] if step else []
            for item in selected:
                atomic(directory / f"{item['market']}-{item['instrument']}.json", item)
            value = {k: v for k, v in record.items() if k != "steps"}
            value["completed_step_count"] = sum(
                item["state"] == "COMPLETE" for item in record["steps"]
            )
            value["step_refs"] = [
                f"{item['market']}-{item['instrument']}" for item in record["steps"]
            ]
        atomic(self.path(record["request_id"]), value)

    def submit(self, command, *, launch=True, origin=None, admission=None):
        command = validate(command)
        identity = command["request_id"]
        with self.lock(identity):
            if self.path(identity).exists():
                record = self.read(identity, inspect_lock=False)
                require(record["command"] == command, "tdx_request_identity_conflict")
                if admission is not None:
                    require(
                        record.get("admission") == admission,
                        "tdx_receipt_manifest_conflict",
                    )
                return record
            record = dict(
                request_id=identity,
                command=command,
                state="QUEUED",
                origin=origin,
                created_at=now(),
                updated_at=now(),
                steps=[],
                provider_requests=0,
                resume_count=0,
            )
            if admission is not None:
                record["admission"] = admission
            if origin == "periodic" and command["action"] == "update":
                day = command["end"]
                require(
                    identity == strategy_slot_id(day, "update"),
                    "tdx_periodic_daily_slot",
                )
                record["roster_binding"] = dict(
                    day=day,
                    request_id=strategy_slot_id(day, "universe"),
                    snapshot_id=None,
                    source_binding=ROSTER_BINDING.identity,
                )
                try:
                    self._bind_periodic_roster(record)
                except Exception as error:
                    record.update(
                        state="PARTIAL",
                        classification=classify(error),
                        finished_at=now(),
                    )
            self.save(record)
        if launch and record["state"] == "QUEUED":
            self.launch(identity)
        return record

    def _bind_periodic_roster(self, record):
        """Pin only the named slot's output; never discover via latest membership.

        Admission reads a header, not members or shards. An unresolved binding
        may later resolve only this same roster job; a pinned snapshot is immutable.
        """
        binding = record["roster_binding"]
        day = record["command"]["end"]
        require(
            isinstance(binding, dict)
            and binding.get("day") == day
            and binding.get("request_id") == strategy_slot_id(day, "universe")
            and binding.get("source_binding") == ROSTER_BINDING.identity
            and record.get("origin") == "periodic"
            and record["request_id"] == strategy_slot_id(day, "update"),
            "tdx_periodic_roster_binding_invalid",
        )
        try:
            roster = self.detail_summary(binding["request_id"])
        except TdxError as error:
            raise TdxError(
                "tdx_periodic_roster_job_missing"
                if error.classification == "job_not_found"
                else "tdx_periodic_roster_job_unreadable"
            ) from None
        except OSError, ValueError, KeyError, TypeError, AttributeError:
            raise TdxError("tdx_periodic_roster_job_unreadable") from None
        require(
            roster.get("request_id") == binding["request_id"]
            and roster.get("origin") == "periodic",
            "tdx_periodic_roster_origin",
        )
        command = roster.get("command", {})
        require(
            command.get("action") == "universe"
            and command.get("end") == day
            and sorted(command.get("markets", [])) == [0, 1, 2]
            and command.get("instruments") is None,
            "tdx_periodic_roster_scope",
        )
        require(
            roster.get("state") == "COMPLETE"
            and roster.get("step_count") == 3
            and roster.get("complete_steps") == 3,
            "tdx_periodic_roster_incomplete",
        )
        snapshot = roster.get("snapshot_id")
        require(
            isinstance(snapshot, str) and bool(snapshot),
            "tdx_periodic_roster_snapshot_missing",
        )
        require(
            binding.get("snapshot_id") in (None, snapshot)
            and record.get("snapshot_id") in (None, snapshot),
            "tdx_periodic_roster_snapshot_changed",
        )
        binding["snapshot_id"] = snapshot
        record["snapshot_id"] = snapshot
        return roster

    def _daily_roster(self, record):
        command = record["command"]
        binding = record.get("roster_binding")
        previous = record.get("roster") or {}
        # Older writers saved the *rejected* manual candidate before checking
        # usability. It is not a selected scope. All other retained snapshot
        # identities are facts, including zero-shard and unknown-origin jobs.
        rejected_manual = (
            record.get("origin") == "manual"
            and not record["steps"]
            and record.get("roster_selected") is not True
            and (
                previous.get("state") in {"MISSING", "INCOMPLETE"}
                or previous.get("state") == "STALE"
                and not previous.get("same_day_directory")
            )
        )
        pinned = bool(
            binding is not None
            or record["steps"]
            or record.get("origin") == "periodic"
            or record.get("snapshot_id") is not None
            and not rejected_manual
            or record.get("origin") != "manual"
            and record["request_id"]
            in {
                strategy_slot_id(command["end"], "update"),
                strategy_slot_id(command["end"], "review"),
            }
        )
        roster_job = None
        if binding is not None:
            roster_job = self._bind_periodic_roster(record)
        snapshot_id = record.get("snapshot_id") if pinned else None
        if pinned:
            require(bool(snapshot_id), "tdx_job_roster_binding_missing")
            if record.get("origin") == "manual":
                # Adopt a retained legacy selection before a failed recheck
                # can replace its usable facts with today's rejection facts.
                record["roster_selected"] = True
        try:
            universe, status = published(
                self.store, date.fromisoformat(command["end"]), snapshot_id=snapshot_id
            )
        except Exception:
            if binding is not None:
                raise TdxError("tdx_bound_roster_unreadable") from None
            raise
        if snapshot_id:
            require(universe is not None, "tdx_bound_roster_missing")
            require(
                universe.get("snapshot_id") == snapshot_id,
                "tdx_bound_roster_snapshot_mismatch",
            )
        if binding is not None:
            producer = universe.get("details", {}).get("producer")
            if producer is not None:
                require(
                    producer
                    == dict(
                        request_id=binding["request_id"],
                        origin="periodic",
                        day=binding["day"],
                        source_binding=binding["source_binding"],
                    ),
                    "tdx_bound_roster_producer_mismatch",
                )
            # Old publications may lack producer. The named job's actual
            # execution window must still contain its publication clocks;
            # catch-up uses that real window, never the target day's 09:00.
            try:
                clocks = [
                    value
                    if isinstance(value, datetime)
                    else datetime.fromisoformat(value)
                    for value in (
                        roster_job.get("started_at"),
                        universe.get("observed_at"),
                        universe.get("available_at"),
                        roster_job.get("finished_at"),
                    )
                ]
                valid_clocks = all(c.utcoffset() is not None for c in clocks) and all(
                    a <= b for a, b in zip(clocks, clocks[1:])
                )
            except ValueError, TypeError:
                valid_clocks = False
            require(valid_clocks, "tdx_bound_roster_publication_mismatch")
        record["roster"] = status
        if not record["steps"] or binding is not None:
            # Retain the inspected publication even on rejection for old readers;
            # only the successful usability check marks an acquired scope.
            record["snapshot_id"] = (universe or {}).get("snapshot_id")
            require_usable(universe, status)
            record["roster_selected"] = True
        require(universe is not None, "tdx_universe_required")
        return universe, status

    def launch(self, identity):
        threading.Thread(
            target=self.run,
            args=(identity,),
            daemon=True,
            name="mdf-tdx-daily-" + identity[:8],
        ).start()

    def resume(self, identity, *, launch=True):
        with self.lock(identity):
            record = self.read(identity, inspect_lock=False)
            if record["state"] == "COMPLETE":
                return record
            resets = []
            for step in record["steps"]:
                pending = step.get("pending")
                retained = pending_row(pending) if pending is not None else None
                if step.get("classification") not in {
                    "tdx_repeated_page",
                    "tdx_page_no_progress",
                    "tdx_moving_page_boundary",
                }:
                    continue
                if (
                    retained is not None
                    and step["classification"] == "tdx_page_no_progress"
                ):
                    rows = retained["source_projection"]["List"] or []
                    if (
                        len(rows) == 1
                        and rows[0]["Time"][:10] == step["previous_oldest"]
                    ):
                        continue
                # A migrated pending receipt is not permission to recollect a page.
                require(
                    pending is None or RetainedArtifacts.from_env() is None,
                    "tdx_pending_recollection_not_admitted",
                )
                resets.append(step)
            record["resume_count"] += 1
            if record.get("finished_at"):
                record["last_attempt_finished_at"] = record["finished_at"]
            record["finished_at"] = None
            record["resumed_at"] = now()
            for step in resets:
                step.update(
                    offset=0, previous_oldest=None, previous_page=None, pending=None
                )
                step["recovery_restarts"] = step.get("recovery_restarts", 0) + 1
                self.save(record, step)
            record["state"] = "QUEUED"
            record.pop("classification", None)
            self.save(record)
        if launch:
            self.launch(identity)
        return record

    def run(self, identity):
        try:
            with self.lock(identity):
                record = self.read(identity, inspect_lock=False)
                if record["state"] == "COMPLETE":
                    return record
                for step in record["steps"]:
                    if step.get("pending") is not None:
                        pending_row(step["pending"])
                record["state"] = "RUNNING"
                record["started_at"] = record.get("started_at") or now()
                self.save(record)
                source = None
                try:
                    roster = None
                    exchange = None
                    if record["command"]["action"] != "universe":
                        roster = self._daily_roster(record)
                        # Durable even if interrupted before creating the first shard.
                        self.save(record)
                    if record["command"]["action"] == "init":
                        exchange = load_exchange_status(datetime.now(UTC))
                    source = self.source_factory(identity)
                    original_request = source.request

                    def counted_request(*args, **kwargs):
                        before = source.requests
                        try:
                            return original_request(*args, **kwargs)
                        finally:
                            with self.save_lock:
                                record["provider_requests"] += source.requests - before

                    source.request = counted_request
                    if record["command"]["action"] == "universe":
                        self._universe(record, source)
                    else:
                        self._daily(record, source, *roster, exchange)
                except Exception as error:
                    record["state"] = "PARTIAL"
                    record["classification"] = classify(error)
                finally:
                    if source is not None:
                        source.close()
                    record["finished_at"] = now()
                    self.save(record)
            action = record["command"]["action"]
            if action == "update" and record.get("origin") == "periodic":
                refresh_after_publication(
                    self.store, date.fromisoformat(record["command"]["end"])
                )
            elif action == "universe" and record["state"] == "COMPLETE":
                refresh_after_publication(self.store)
            return record
        except TdxError as error:
            if error.classification != "job_running":
                raise

    def _universe(self, record, source):
        command = record["command"]
        if not record["steps"]:
            record["steps"] = [
                dict(
                    market=m,
                    state="PENDING",
                    offset=0,
                    includes_star_cdr=m == 1,
                    members=[],
                    evidence=[],
                    duplicates=[],
                    count=None,
                )
                for m in command["markets"]
            ]
            self.save(record)
        for step in record["steps"]:
            if step["state"] == "COMPLETE":
                continue
            try:
                m = step["market"]
                if m < 2 and step["count"] is None:
                    outcome = source.request("GetCount", m)
                    step["count"] = outcome["row"]["source_projection"]["Count"]
                    step["evidence"].append({k: outcome[k] for k in ("path", "sha256")})
                    self.save(record)
                while True:
                    outcome = source.request(
                        "GetBJDirectory" if m == 2 else "GetCode",
                        m,
                        start=step["offset"],
                        count=0 if m == 2 else 1000,
                    )
                    data = outcome["row"]["source_projection"]
                    rows = data["List"] or []
                    require(data["Count"] == len(rows), "tdx_directory_count")
                    evidence = {k: outcome[k] for k in ("path", "sha256")}
                    step["evidence"].append(evidence)
                    seen = {v["instrument"] for v in step["members"]}
                    new_members = []
                    for v in rows:
                        if not directory_member(step, v["Code"]):
                            continue
                        require(v["Code"] not in seen, "tdx_directory_duplicate")
                        seen.add(v["Code"])
                        new_members.append(
                            dict(
                                market=m,
                                instrument=v["Code"],
                                name=v["Name"],
                                evidence=evidence,
                            )
                        )
                    step["members"].extend(new_members)
                    step["offset"] += len(rows)
                    self.save(record)
                    if m == 2 or len(rows) < 1000:
                        break
                    require(step["offset"] <= 65535, "tdx_directory_offset_exhausted")
                require(
                    m == 2 or step["offset"] == step["count"],
                    "tdx_directory_total_drift",
                )
                step["state"] = "COMPLETE"
                step.pop("classification", None)
            except Exception as error:
                step["state"] = "FAILED"
                step["classification"] = classify(error)
            self.save(record)
        members = [member for step in record["steps"] for member in step["members"]]
        complete = all(s["state"] == "COMPLETE" for s in record["steps"]) and set(
            command["markets"]
        ) == {0, 1, 2}
        observed = now()
        received_through = datetime.fromisoformat(observed)
        receipts, scopes = (
            verify_steps(record, cutoff=received_through) if complete else ({}, {})
        )
        for member in members:
            proof = receipts.get((member["market"], member["instrument"]))
            if proof:
                member["evidence"] = dict(
                    member["evidence"], directory_verification=proof
                )
        snapshot = dict(
            snapshot_id=uuid4().hex,
            observed_at=observed,
            available_at=now(),
            members=members,
            details=dict(
                markets=[
                    {k: v for k, v in step.items() if k != "members"}
                    for step in record["steps"]
                ],
                historical_membership="UNKNOWN_CURRENT_ROSTER_SURVIVOR_BIAS",
                official_reconciliation="NOT_VERIFIED",
                listing_delisting_intervals="UNKNOWN",
                code_reuse="UNKNOWN",
                suspension_status="NOT_BOUND",
            ),
        )
        previous = self.store.universe()
        if (
            previous
            and previous.get("details", {}).get("roster_kind") == "exchange_lifecycle"
            and all(s["state"] == "COMPLETE" for s in record["steps"])
            and set(command["markets"]) == {0, 1, 2}
        ):
            # A provider directory cannot promote unlisted candidates into the
            # formal exchange census. Retain them as reconciliation evidence.
            merged = {
                (m["market"], m["instrument"]): deepcopy(m) for m in previous["members"]
            }
            candidates = [
                m for m in members if (m["market"], m["instrument"]) not in merged
            ]
            directory_day = received_through.astimezone(
                ZoneInfo("Asia/Shanghai")
            ).date()
            for key, known in merged.items():
                evidence = known["evidence"]
                exchange_name = evidence.pop("exchange_name", known["name"])
                known["name"] = exchange_name
                proof = receipts.get(key)
                scope = scopes[known["market"]]
                if directory_member(scope, known["instrument"]):
                    evidence["directory_verification"] = proof or absence(
                        scope, known["instrument"]
                    )
                else:
                    # A resumed pre-CDR job never checked this security.
                    evidence.pop("directory_verification", None)
                if proof and proof["name"] != exchange_name:
                    evidence["directory_name"] = proof["name"]
                    evidence["directory_name_observed_at"] = proof["observed_at"]
                else:
                    evidence.pop("directory_name", None)
                    evidence.pop("directory_name_observed_at", None)
                trading_name = directory_trading_name(known, proof, directory_day)
                if trading_name != exchange_name:
                    evidence["exchange_name"] = exchange_name
                    known["name"] = trading_name
            snapshot["members"] = list(merged.values())
            snapshot["details"] = dict(
                previous["details"],
                directory_snapshot=snapshot["details"],
                directory_refreshed_at=observed,
                directory_trading_names=True,
                directory_only_candidates=candidates,
            )
        if complete:
            snapshot["details"]["directory_verification"] = dict(
                revision=REVISION, markets=list(scopes.values())
            )
            known = {(m["market"], m["instrument"]) for m in snapshot["members"]}
            previous_members = [
                *(previous or {}).get("members", []),
                *(previous or {})
                .get("details", {})
                .get("directory_only_candidates", []),
                *(previous or {})
                .get("details", {})
                .get("directory_missing_candidates", []),
            ]
            snapshot["details"]["directory_missing_candidates"] = list(
                {
                    (m["market"], m["instrument"]): dict(
                        m,
                        evidence=dict(
                            m.get("evidence", {}),
                            directory_verification=absence(
                                scopes[m["market"]], m["instrument"]
                            ),
                        ),
                    )
                    for m in previous_members
                    if (m["market"], m["instrument"]) not in receipts
                    and (m["market"], m["instrument"]) not in known
                    and directory_member(scopes[m["market"]], m["instrument"])
                }.values()
            )
            record.pop("directory_failures", None)
        else:
            record["classification"] = "tdx_roster_refresh_incomplete"
            record["directory_failures"] = [
                dict(market=s["market"], classification=s.get("classification"))
                for s in record["steps"]
                if s["state"] != "COMPLETE"
            ]
        snapshot["details"]["producer"] = dict(
            request_id=record["request_id"],
            origin=record.get("origin"),
            day=command["end"],
            source_binding=ROSTER_BINDING.identity,
        )
        self.store.save_universe(snapshot)
        record["snapshot_id"] = snapshot["snapshot_id"]
        record["state"] = (
            "COMPLETE"
            if all(s["state"] == "COMPLETE" for s in record["steps"])
            and set(command["markets"]) == {0, 1, 2}
            else "PARTIAL"
        )

    def _daily(self, record, source, universe, roster_status, exchange):
        command = record["command"]
        dated = {(m["market"], m["instrument"]): m for m in universe["members"]}
        exchange_lifecycle = {}
        if exchange is not None and exchange.has_delistings:
            for key, member in dated.items():
                retained = member.get("evidence", {})
                evidence = exchange.lifecycle(key, retained)
                if evidence != retained:
                    exchange_lifecycle[key] = evidence
        resuming = bool(record["steps"])
        if not resuming:
            candidates = (
                universe["details"].get("directory_only_candidates", [])
                if roster_status.get("same_day_directory")
                else []
            )
            members = [
                m
                for m in [*universe["members"], *candidates]
                if m["market"] in command["markets"]
                and lifecycle(m, date.fromisoformat(command["end"])) != "NOT_YET_LISTED"
                and (
                    not m.get("evidence", {}).get("delist_date")
                    or m["evidence"]["delist_date"] > command["start"]
                    or (m["market"], m["instrument"]) in exchange_lifecycle
                )
                and (
                    command["instruments"] is None
                    or f"{m['market']}:{m['instrument']}" in command["instruments"]
                )
            ]
            require(bool(members), "tdx_universe_selection_empty")
            if command["instruments"]:
                require(
                    {f"{m['market']}:{m['instrument']}" for m in members}
                    == set(command["instruments"]),
                    "tdx_instrument_not_in_roster",
                )
            record["snapshot_id"] = universe["snapshot_id"]
            record["steps"] = [
                dict(
                    market=m["market"],
                    instrument=m["instrument"],
                    name=m["name"],
                    state="PENDING",
                    offset=0,
                    pages=0,
                    rows=0,
                    first=None,
                    last=None,
                    previous_oldest=None,
                    previous_page=None,
                    pending=None,
                    counts=dict(new=0, unchanged=0, changed=0, blocked=0, replays=0),
                )
                for m in members
            ]
            self.save(record)
        windows = {}
        calendars = {}
        # Reconcile resumed shards while retaining committed and pending receipts.
        for step in record["steps"]:
            key = step["market"], step["instrument"]
            if step["state"] == "COMPLETE" or key not in dated:
                continue
            evidence = exchange_lifecycle.get(key, dated[key].get("evidence", {}))
            if (
                (resuming or key in exchange_lifecycle)
                and step.get("pending") is None
                and (
                    (evidence.get("listing_date") or "") > command["end"]
                    or evidence.get("delist_date")
                    and evidence["delist_date"] <= command["start"]
                )
            ):
                step.update(
                    state="COMPLETE",
                    boundary="EXCLUDED_BY_EXCHANGE_LIFECYCLE",
                    scope_snapshot_id=universe["snapshot_id"],
                )
                step.pop("classification", None)
                self.save(record, step)
            elif command["action"] == "init" and evidence.get("delist_date"):
                # No trustworthy start for this retired symbol. Never count
                # the end of the feed as proof of historical coverage.
                windows[key] = listed_window(command, evidence) or ()

        bounded = [window for window in windows.values() if window]
        if bounded:
            cutoff = datetime.now(UTC)
            unified = self.store.trading_calendar(
                as_of=cutoff,
                start=min(start for start, _ in bounded),
                end=max(end for _, end in bounded),
            )
            calendars = {m: {} for m in command["markets"]}
            for entry in universe["details"].get("calendar", []):
                if (
                    entry["market"] in calendars
                    and datetime.fromisoformat(entry["available_at"]) <= cutoff
                ):
                    calendars[entry["market"]][date.fromisoformat(entry["day"])] = (
                        entry["is_open"]
                    )
            for calendar in calendars.values():
                calendar.update(unified)

        pending = Queue()
        from itertools import zip_longest

        by_market = [
            [
                step
                for step in record["steps"]
                if step["market"] == market and step["state"] != "COMPLETE"
            ]
            for market in MARKETS
        ]
        for group in zip_longest(*by_market):
            for step in group:
                if step is not None:
                    pending.put(step)
        stopped = threading.Event()

        def worker(index):
            current = (
                source if index == 0 else self.source_factory(record["request_id"])
            )
            if index:
                original = current.request

                def counted(*args, **kwargs):
                    before = current.requests
                    try:
                        return original(*args, **kwargs)
                    finally:
                        with self.save_lock:
                            record["provider_requests"] += current.requests - before

                current.request = counted
            failures = 0
            try:
                while not stopped.is_set():
                    try:
                        step = pending.get_nowait()
                    except Empty:
                        break
                    key = (step["market"], step["instrument"])
                    success = self._collect_step(
                        record,
                        current,
                        step,
                        windows.get(key),
                        calendars.get(key[0]),
                        exchange,
                    )
                    failures = 0 if success else failures + 1
                    if failures >= 3:
                        record["classification"] = (
                            "source_circuit_open_resume_incomplete"
                        )
                        stopped.set()
            finally:
                close_writer = getattr(self.store, "close_writer", None)
                if close_writer:
                    close_writer()
                if index:
                    current.close()

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            list(pool.map(worker, range(min(self.workers, pending.qsize()))))
        record["state"] = (
            "COMPLETE"
            if all(s["state"] == "COMPLETE" for s in record["steps"])
            else "PARTIAL"
        )

    def _history_coverage(self, step, window, calendar, exchange):
        if not window:
            return "tdx_history_lifecycle_insufficient", {}
        start, end = window
        cutoff = datetime.now(UTC)
        bars, suspensions = self.store.daily_history_coverage(
            market=step["market"],
            instrument=step["instrument"],
            start=start,
            end=end,
            as_of=cutoff,
        )
        if exchange is not None:
            key = step["market"], step["instrument"]
            suspensions = [*suspensions, *exchange.suspensions(key, start, end)]
        suspended_ranges = [
            (date.fromisoformat(event["start"]), date.fromisoformat(event["end"]))
            for event in suspensions
            if event.get("available_at")
            and datetime.fromisoformat(event["available_at"]) <= cutoff
        ]
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        expected = {day for day in days if calendar.get(day) is True}
        unknown = {day for day in days if day.weekday() < 5 and day not in calendar}
        suspended = {
            day
            for day in (expected | unknown) - bars
            if any(first <= day <= last for first, last in suspended_ranges)
        }
        missing = sorted(expected - bars - suspended)
        unverified = unknown - bars - suspended
        classification = (
            "tdx_history_coverage_missing"
            if missing
            else "tdx_history_calendar_insufficient"
            if unverified
            else None
        )
        return classification, dict(
            start=start.isoformat(),
            end=end.isoformat(),
            expected_sessions=len(expected),
            published_sessions=len(expected & bars),
            suspended_sessions=len(expected & suspended),
            missing_sessions=len(missing),
            first_missing=missing[0].isoformat() if missing else None,
            last_missing=missing[-1].isoformat() if missing else None,
            unverified_calendar_days=len(unverified),
        )

    def _collect_step(self, record, source, step, history_window, calendar, exchange):
        command = record["command"]
        if step["state"] == "PARTIAL" and step.get("history_coverage"):
            # A terminal page may have omitted dates anywhere in the window.
            step.update(offset=0, previous_oldest=None, previous_page=None)
            step.pop("history_coverage")
            step.pop("boundary", None)
        step["state"] = "RUNNING"
        self.save(record, step)
        try:
            while True:
                if step["pending"] is None:
                    require(step["offset"] <= 65535, "tdx_offset_exhausted")
                    outcome = source.request(
                        "GetKline",
                        step["market"],
                        step["instrument"],
                        step["offset"],
                        getattr(
                            source,
                            "page_size",
                            800 if command["action"] == "init" else 32,
                        ),
                    )
                    step["pending"] = dict(
                        path=outcome["path"],
                        sha256=outcome["sha256"],
                        admitted_at=now(),
                        batch_id="p0-" + outcome["row"]["request"]["id"],
                        start=history_window[0].isoformat()
                        if history_window
                        else command["start"],
                        end=history_window[1].isoformat()
                        if history_window
                        else command["end"],
                    )
                    if outcome.get("retained"):
                        record["retained_responses"] = (
                            record.get("retained_responses", 0) + 1
                        )
                    # Persist immutable write identity BEFORE commit.
                    self.save(record, step)
                pending = step["pending"]
                raw = pending_row(pending)
                batch = batch_from_row(pending, raw)
                data = raw["source_projection"]
                rows = data["List"] or []
                days = [r["Time"][:10] for r in rows]
                page_digest = sha256(
                    encoded([(d, r["Open"], r["Close"]) for d, r in zip(days, rows)])
                ).hexdigest()
                require(
                    not days or page_digest != step["previous_page"],
                    "tdx_repeated_page",
                )
                require(
                    not days
                    or step["previous_oldest"] is None
                    or days[0] < step["previous_oldest"]
                    or len(rows) == 1
                    and days[0] == step["previous_oldest"],
                    "tdx_page_no_progress",
                )
                require(
                    not days
                    or step["previous_oldest"] is None
                    or step["previous_oldest"] in days,
                    "tdx_moving_page_boundary",
                )
                boundary = None
                if len(rows) < raw["request"]["count"]:
                    boundary = (
                        "SOURCE_EMPTY_NO_HISTORY_AVAILABLE"
                        if not step["rows"] and batch is None
                        else "SOURCE_EXHAUSTED_LISTING_UNKNOWN"
                    )
                elif days[0] <= command["start"]:
                    boundary = "REQUESTED_WINDOW_REACHED"
                # Keep the retained page pending until both the write and any
                # terminal coverage read have succeeded.
                result = self.store.write(batch) if batch else None
                assessment = (
                    self._history_coverage(step, history_window, calendar, exchange)
                    if boundary and history_window is not None
                    else None
                )
                if batch:
                    for k in ("new", "unchanged", "changed", "blocked"):
                        step["counts"][k] += getattr(result, k)
                    step["counts"]["replays"] += int(result.replay)
                    step["rows"] += len(batch.bars)
                    first, last = (
                        batch.day_start.isoformat(),
                        batch.day_end.isoformat(),
                    )
                    step["first"] = min(step["first"] or first, first)
                    step["last"] = max(step["last"] or last, last)
                step["pages"] += 1
                step["previous_page"] = page_digest
                step["previous_oldest"] = min(days) if days else step["previous_oldest"]
                step["pending"] = None
                step.pop("classification", None)
                if boundary:
                    step["state"] = "COMPLETE"
                    step["boundary"] = boundary
                    if assessment:
                        classification, evidence = assessment
                        step["history_coverage"] = dict(
                            evidence, source_boundary=boundary
                        )
                        if classification:
                            step.update(state="PARTIAL", classification=classification)
                        else:
                            step["boundary"] = "HISTORY_COVERED"
                    self.save(record, step)
                    break
                step["offset"] += raw["request"]["count"] - 1
                self.save(record, step)
            return True
        except Exception as error:
            step["state"] = "FAILED"
            step["classification"] = classify(error)
            source.close()
            self.save(record, step)
            return False


def coverage(store, day, *, as_of=None, job=None):
    cutoff = as_of or datetime.now(UTC)
    snapshot = store.universe(as_of=cutoff, day=day)
    data = store.query(start=day, end=day, as_of=cutoff, limit=10000)
    rows = {(r["market"], r["instrument"]): r for r in data["rows"]}
    cutoff = data["as_of"]
    unified_open = (
        store.trading_calendar(as_of=cutoff, start=day, end=day).get(day)
        if hasattr(store, "trading_calendar")
        else None
    )
    failures = {
        (s["market"], s.get("instrument")): s
        for s in (job or {}).get("steps", [])
        if s["state"] == "FAILED"
        and job["command"]["start"] <= day.isoformat() <= job["command"]["end"]
        and datetime.fromisoformat(job["updated_at"]) <= cutoff
    }
    result = []
    missing = []
    for market, name in MARKETS.items():
        members = [
            m for m in (snapshot or {}).get("members", []) if m["market"] == market
        ]
        market_steps = [
            s
            for s in (snapshot or {}).get("details", {}).get("markets", [])
            if s["market"] == market
        ]
        roster_known = bool(market_steps and market_steps[0]["state"] == "COMPLETE")
        enumeration = market_steps[0] if market_steps else {}
        enumeration_known = bool(
            enumeration.get("enumeration_from")
            and enumeration["enumeration_from"]
            <= day.isoformat()
            <= enumeration["enumeration_through"]
        )
        counts = dict(
            valid_bars=0,
            zero_volume_bars=0,
            failed=0,
            unknown=0,
            pre_listing=0,
            post_delisting=0,
            market_closed=0,
            confirmed_suspended=0,
            suspended_with_bars=0,
            active_count=0,
            lifecycle_unknown=0,
        )
        details = (snapshot or {}).get("details", {})
        refresh = details.get("exchange_refresh", {})
        refreshed_day = refresh.get("day") == day.isoformat()
        pending = refreshed_day and market in refresh.get("pending_markets", [])
        calendar = next(
            (
                c
                for c in details.get("calendar", [])
                if c["market"] == market
                and c["day"] == day.isoformat()
                and datetime.fromisoformat(c["available_at"]) <= cutoff
            ),
            None,
        )
        if unified_open is not None:
            calendar = {"is_open": unified_open}
        for member in members:
            key = (market, member["instrument"])
            state = lifecycle(member, day)
            if state in {"NOT_YET_LISTED", "DELISTED_OR_TERMINATED"}:
                counts[
                    "pre_listing" if state == "NOT_YET_LISTED" else "post_delisting"
                ] += 1
                continue
            counts["active_count" if state == "ACTIVE" else "lifecycle_unknown"] += 1
            if calendar and not calendar["is_open"]:
                counts["market_closed"] += 1
                continue
            suspended = next(
                (
                    s
                    for s in details.get("suspensions", [])
                    if (s["market"], s["instrument"]) == key
                    and s["start"] <= day.isoformat() <= s["end"]
                    and datetime.fromisoformat(s["available_at"]) <= cutoff
                ),
                None,
            )
            if state == "ACTIVE" and suspended:
                counts["confirmed_suspended"] += 1
                counts["suspended_with_bars"] += int(key in rows)
            elif key in rows:
                counts["valid_bars"] += 1
                counts["zero_volume_bars"] += int(rows[key]["volume"] == 0)
            else:
                classification = (
                    failures[key]["classification"]
                    if key in failures
                    else "NO_BAR_STATUS_UNKNOWN"
                )
                counts["failed" if key in failures else "unknown"] += 1
                missing.append(
                    dict(
                        market=market,
                        instrument=member["instrument"],
                        name=member["name"],
                        classification=classification,
                        recover_start=day,
                        recover_end=day,
                    )
                )
        if refreshed_day and counts["zero_volume_bars"]:
            pending = True
        result.append(
            dict(
                market=market,
                exchange=name,
                roster_count=len(members) if roster_known else None,
                observed_roster_count=len(members),
                effective_count=counts["active_count"] + counts["lifecycle_unknown"],
                enumeration_known=enumeration_known,
                expected_trading_count=(
                    0
                    if calendar and not calendar["is_open"]
                    else counts["active_count"] - counts["confirmed_suspended"]
                    if calendar and not pending and not counts["lifecycle_unknown"]
                    else None
                ),
                **({"exchange_evidence_pending": True} if pending else {}),
                calendar_state="OPEN"
                if calendar and calendar["is_open"]
                else "CLOSED"
                if calendar
                else "UNKNOWN",
                complete=bool(
                    roster_known
                    and enumeration_known
                    and not pending
                    and calendar
                    and not counts["unknown"]
                    and not counts["failed"]
                    and not counts["lifecycle_unknown"]
                ),
                **counts,
            )
        )
    applicable = [r for r in result if r["calendar_state"] != "CLOSED"]
    return dict(
        day=day,
        as_of=data["as_of"],
        snapshot_id=(snapshot or {}).get("snapshot_id"),
        markets=result,
        missing=missing,
        applicable=bool(applicable),
        complete=bool(applicable) and all(r["complete"] for r in applicable),
        denominator_semantics=(
            (snapshot or {})
            .get("details", {})
            .get(
                "historical_membership",
                "current source roster; historical listing/delisting and "
                "official reconciliation unknown",
            )
        ),
        price_basis="native_projection",
        suspension_semantics="zero volume or empty response never proves suspension",
        provider_requests=0,
    )
