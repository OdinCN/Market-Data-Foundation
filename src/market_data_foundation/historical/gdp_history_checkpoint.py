"""Private step sidecars for a single scheduled GDP history batch."""

import base64
import json
from datetime import datetime, timedelta
from uuid import UUID

from market_data_foundation.historical.cpi_release_schedule import _write_atomic
from market_data_foundation.historical.cpi_timeseries_store import canonical, digest
from market_data_foundation.historical.gdp_contract import (
    GDP_BINDING,
    GDP_SOURCE,
    GdpSourceError,
    shift_quarter,
)
from market_data_foundation.historical.gdp_source import GdpSourceBatch, parse_response
from market_data_foundation.historical.gdp_store import GdpStorageError, validate_batch
from market_data_foundation.historical.pce_timeseries_source import (
    ENDPOINT,
    MAX_RESPONSE_BYTES,
)

MAX_AGE = timedelta(hours=48)
MAX_SIDECAR_BYTES = 2 * MAX_RESPONSE_BYTES


def history_identity(job, scope):
    return {
        "version": 1,
        "binding": [GDP_BINDING.identity, GDP_BINDING.revision],
        "source": [GDP_SOURCE.identity, GDP_SOURCE.projection_revision, ENDPOINT],
        "range": [job["start"], job["end"]],
        "schedule": scope,
    }


class GdpHistoryCheckpoint:
    """Called inside the GDP job execution lock, after a durable running receipt."""

    def __init__(self, journal, job, scope):
        self.journal, self.job = journal, job
        self.scope = history_identity(job, scope)
        self.release_boundary = scope["release_boundary"]
        self._paths = set()

    def _step(self, request, start, end, series):
        identity = {
            "scope": self.scope,
            "guarded_range": [start, end],
            "series": list(series),
            "request": request,
        }
        name = digest(canonical(identity).encode())
        path = self.journal.directory / f".gdp-history-{name}.checkpoint"
        self._paths.add(path)
        return path, identity

    @staticmethod
    def _complete(batch):
        request = batch.request
        quarter = request["start_quarter"]
        expected = set()
        while quarter <= request["end_quarter"]:
            expected.update((series, quarter) for series in request["seriesid"])
            if quarter == request["end_quarter"]:
                break
            quarter = shift_quarter(quarter, 1)
        return {(p.series_id, p.quarter) for p in batch.points} == expected

    def check_boundary(self, now):
        if self.release_boundary and now >= datetime.fromisoformat(
            self.release_boundary
        ):
            raise GdpSourceError("gdp_timeseries_source_checkpoint_release_boundary")

    def load(self, request, start, end, series, *, now, key):
        self.check_boundary(now)
        path, identity = self._step(request, start, end, series)
        try:
            with path.open("rb") as stream:
                content = stream.read(MAX_SIDECAR_BYTES + 1)
            checksum, payload = content.split(b"\n", 1)
            if len(content) > MAX_SIDECAR_BYTES or checksum != digest(payload).encode():
                return None
            data = json.loads(payload)
            if data["identity"] != identity:
                return None
            observed = datetime.fromisoformat(data["observed_at"])
            release = datetime.fromisoformat(self.scope["schedule"]["release_at"])
            if not (release <= observed <= now and now - observed < MAX_AGE):
                return None
            origin = data["job_id"]
            if str(UUID(origin)) != origin or origin == self.job["job_id"]:
                return None
            try:
                prior = self.journal.read(origin)
            except Exception:
                raise OSError from None
            if prior is None or any(
                prior.get(field) != value
                for field, value in {
                    "job_id": origin,
                    "origin": "schedule",
                    "stage": "history",
                    "action": "update",
                    "start": self.job["start"],
                    "end": self.job["end"],
                    "history_scope_sha256": self.job["history_scope_sha256"],
                }.items()
            ):
                return None
            result = prior["result"] or {}
            if prior["state"] != "failed" and not (
                prior["state"] == "complete"
                and result.get("completion") == "source_coverage_partial"
                and result.get("readback", {}).get("verified") is True
            ):
                return None
            if not (
                datetime.fromisoformat(prior["started_at"])
                <= observed
                <= datetime.fromisoformat(prior["finished_at"])
                <= datetime.fromisoformat(self.job["started_at"])
            ):
                return None
            raw = base64.b64decode(data["projection"], validate=True)
            retained = json.loads(raw)
            points = parse_response(
                canonical({"BEAAPI": {"Results": retained["Results"]}}).encode(),
                tuple(request["seriesid"]),
                request["start_quarter"],
                request["end_quarter"],
                table=request["TableName"],
                forbidden_secret=key,
            )
            batch = GdpSourceBatch(
                points, raw, request, observed, data["attempts"], reused=True
            )
            validate_batch(batch)
            return batch if self._complete(batch) else None
        except (
            FileNotFoundError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            GdpSourceError,
            GdpStorageError,
        ):
            return None
        except OSError:
            raise GdpSourceError("gdp_history_checkpoint_read_failed") from None

    def save(self, batch, start, end, series):
        if not self._complete(batch):
            return
        try:
            validate_batch(batch)
        except GdpStorageError:
            raise GdpSourceError("gdp_timeseries_source_checkpoint_invalid") from None
        path, identity = self._step(batch.request, start, end, series)
        payload = canonical(
            {
                "identity": identity,
                "job_id": self.job["job_id"],
                "observed_at": batch.observed_at.isoformat(),
                "attempts": batch.attempts,
                "projection": base64.b64encode(batch.raw).decode("ascii"),
            }
        ).encode()
        try:
            _write_atomic(path, digest(payload).encode() + b"\n" + payload)
        except OSError:
            raise GdpSourceError("gdp_history_checkpoint_write_unknown") from None

    def retire(self):
        # The verified completion receipt is already durable. An orphaned
        # sidecar remains ineligible and can be archived with its job.
        for path in self._paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
