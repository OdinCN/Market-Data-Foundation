"""Pinned stock job journals, read without opening a store, executor or lock."""

import json
import re
from uuid import UUID

from market_data_foundation.historical.tdx_p0_source import TdxError
from market_data_foundation.release.archive_read import check, relative


class ArchiveStockJobs:
    def __init__(self, files, directory):
        self.files = files
        self.directory = relative(directory)

    def path(self, identity):
        check(str(UUID(identity)) == identity)
        return self.directory / (identity + ".json")

    def read(self, identity):
        path = self.path(identity)
        if str(path) not in self.files.bound.members:
            raise TdxError("job_not_found")
        job = json.loads(self.files.bytes(str(path)))
        check(job["request_id"] == job["command"]["request_id"] == identity)
        check(job["command"]["action"] in ("init", "update", "universe"))
        refs = job.pop("step_refs", None)
        completed = job.pop("completed_step_count", None)
        if refs is not None:
            check(isinstance(refs, list) and len(refs) <= 10000)
            check(
                all(type(v) is str and re.fullmatch(r"[012]-[0-9]{6}", v) for v in refs)
            )
            check(len(set(refs)) == len(refs))
            directory = self.directory / identity
            base_key = str(directory / "base.json")
            base = (
                json.loads(self.files.bytes(base_key))
                if base_key in self.files.bound.members
                else [None] * len(refs)
            )
            check(type(base) is list and len(base) == len(refs))
            steps = []
            for key, fallback in zip(refs, base, strict=True):
                member = str(directory / (key + ".json"))
                value = (
                    json.loads(self.files.bytes(member))
                    if member in self.files.bound.members
                    else fallback
                )
                check(isinstance(value, dict) and "state" in value)
                check(key == f"{value['market']}-{value['instrument']}")
                steps.append(value)
            job["steps"] = steps
        check(type(job["steps"]) is list)
        if completed is not None:
            check(
                type(completed) is int
                and completed
                == sum(step["state"] == "COMPLETE" for step in job["steps"])
            )
        if job["state"] in ("RUNNING", "QUEUED"):
            # A frozen archive does not observe its original executor lock.
            job.update(
                lock_observation="archive_not_observed",
                execution_state="UNKNOWN",
                recoverable=None,
            )
        return job

    def detail_summary(self, identity):
        job = self.read(identity)
        steps = job.pop("steps")
        return dict(
            job,
            step_count=len(steps),
            steps_paging=True,
            complete_steps=sum(s["state"] == "COMPLETE" for s in steps),
        )

    def step_page(self, identity, *, offset, limit, search):
        rows = self.read(identity)["steps"]
        if search:
            fields = ("instrument", "classification", "state")
            rows = [
                row
                for row in rows
                if search.casefold()
                in " ".join(str(row.get(k, "")) for k in fields).casefold()
            ]
        return dict(
            request_id=identity,
            steps=rows[offset : offset + limit],
            total=len(rows),
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < len(rows) else None,
        )
