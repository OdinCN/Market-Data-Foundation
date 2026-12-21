"""Wire sealed, local archive facts into the existing GET-only host."""

import json
import os
from contextlib import contextmanager
from pathlib import Path

from market_data_foundation.release.archive_jobs import ArchiveStockJobs
from market_data_foundation.release.archive_read import (
    ArchiveDatabase,
    ArchiveFiles,
    check,
    relative,
)
from market_data_foundation.web.tdx_workbench_reads import (
    execution_read_session,
    workbench_read_session,
)


class ArchiveBindings:
    def __init__(self, profile, state):
        check(os.geteuid() != 0)
        check(profile.is_file() and profile.resolve() == profile)
        check(state.is_dir() and not state.is_symlink() and state.resolve() == state)
        spec = json.loads(profile.read_bytes())
        db = ArchiveDatabase(spec, state)
        self.files = ArchiveFiles(state)
        self.spec = spec
        self.jobs = ArchiveStockJobs(self.files, spec["jobs"])
        with db.connect():
            pass
        self.execution = execution_read_session(db.schema, connector=db.connect)
        self._workbench = workbench_read_session(db.schema, connector=db.connect)
        for key in ("index_daily", "official_series"):
            if spec[key] is not None:
                relative(spec[key])
                self.material(key)
        if spec.get("workbench_state") is not None:
            self.state_facts()
        ids = []
        for name in self.files.bound.members:
            path = Path(name)
            if path.parent == self.jobs.directory and path.suffix == ".json":
                self.jobs.read(path.stem)
                ids.append(path.stem)
        check(bool(ids))

    def material(self, key):
        # The private release implements these two original business readers.
        # An incomplete installed edition must not select an alternative source.
        from market_data_foundation.web.release_archive import read_material

        return read_material(self.files, key, self.spec[key])

    def state_facts(self):
        from market_data_foundation.web.release_archive import state_facts

        return state_facts(self.files, self.spec["workbench_state"])

    @contextmanager
    def workbench(self):
        with self._workbench() as reader:
            previous = reader.status

            def status(kind):
                result = previous(kind)
                labels = {"index-daily": "index_daily", "index-list": "official_series"}
                key = labels.get(kind)
                if key and self.spec[key] is not None:
                    result["archive_material"] = self.material(key)
                has_state = self.spec.get("workbench_state") is not None
                if kind == "index-list" and has_state:
                    result["archive_state"] = self.state_facts()
                return result

            # A fresh, request-scoped archived reader; job methods remain untouched.
            reader.status = status
            yield reader
