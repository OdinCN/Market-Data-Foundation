"""Explicit local calendar read bindings; construction performs no IO.

Scopes may wrap the legacy lazy calendar input. Annual publications and trade
history are independent capabilities. No default DEV connection is selected.
"""

import json
import re
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from uuid import UUID

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.ashare_calendar import ASSET, STRATEGY


class CalendarReadUnavailable(Exception):
    def __init__(self, classification):
        self.classification = classification
        super().__init__(classification)


@dataclass(frozen=True)
class CalendarReadHost:
    calendar_scope: Callable | None = None
    history_scope: Callable | None = None
    jobs: object | None = None
    strategy_reader: Callable | None = None
    clock: Callable = lambda: datetime.now(UTC)

    def strategy(self):
        if self.strategy_reader is None:
            raise CalendarReadUnavailable("calendar_strategy_read_not_configured")
        try:
            value = self.strategy_reader()
            if (
                not isinstance(value, dict)
                or value.get("id") != STRATEGY
                or type(value.get("enabled")) is not bool
            ):
                raise ValueError
            # This lane grants no write capability, even when a separately
            # observed executor is online. Preserve its other observed facts.
            return dict(value, write_eligible=False)
        except Exception:
            raise CalendarReadUnavailable(
                "calendar_strategy_read_unavailable"
            ) from None


class ScopedTradeHistory:
    def __init__(self, scope):
        self.scope = scope

    def market_trade_counts(self, **query):
        # Only called for a nonempty output page by calendar_query.
        with self.scope() as store:
            return store.market_trade_counts(**query)


class CalendarJsonJobs:
    """Read the original UUID JSON receipts; never mkdir, lock, submit or resume."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def _directory(self):
        if not self.directory.is_dir():
            raise CalendarReadUnavailable("calendar_jobs_read_unavailable")

    def path(self, identity):
        try:
            valid = str(UUID(identity)) == identity
        except ValueError, TypeError, AttributeError:
            valid = False
        require(valid, "calendar_request_identity")
        return self.directory / (identity + ".json")

    def read(self, identity):
        path = self.path(identity)
        self._directory()
        try:
            if path.is_symlink():
                raise ValueError
            value = json.loads(path.read_bytes())
            if (
                not isinstance(value, dict)
                or value.get("request_id") != identity
                or value.get("asset") != ASSET
                or not isinstance(value.get("created_at"), str)
            ):
                raise ValueError
            return value
        except FileNotFoundError:
            raise CalendarReadUnavailable("job_not_found") from None
        except OSError, ValueError, TypeError:
            raise CalendarReadUnavailable("calendar_jobs_read_unavailable") from None

    def list(self):
        self._directory()
        try:
            paths = list(self.directory.glob("*.json"))
            records = [
                self.read(path.stem)
                for path in paths
                if re.fullmatch(
                    r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", path.stem
                )
            ]
            return sorted(
                records,
                key=lambda job: (job["created_at"], job["request_id"]),
                reverse=True,
            )
        except OSError:
            raise CalendarReadUnavailable("calendar_jobs_read_unavailable") from None


def calendar_pg_host(
    connector, *, history_connector=None, jobs_directory=None, strategy_reader=None
):
    """Reuse public PgStore with explicit connectors and read-only transactions.

    Annual reads bind mdf_tdx_daily.p0_trading_calendar. A host with a different
    installed days_at namespace must instead supply its matching calendar scope;
    annual evidence must never be silently taken from another namespace.
    """
    from market_data_foundation.storage.tdx_p0 import PgStore

    @contextmanager
    def calendar_scope():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            yield PgStore(connector=lambda: nullcontext(connection))

    return CalendarReadHost(
        calendar_scope=calendar_scope,
        # PgStore.market_trade_counts already owns a read-only transaction.
        history_scope=(lambda: nullcontext(PgStore(connector=history_connector)))
        if history_connector is not None
        else None,
        jobs=CalendarJsonJobs(jobs_directory) if jobs_directory is not None else None,
        strategy_reader=strategy_reader,
    )


def load_calendar_read_host(spec):
    """Load an explicitly named trusted host factory, never a default/private path."""
    require(
        isinstance(spec, str)
        and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", spec),
        "calendar_read_factory_invalid",
    )
    module, name = spec.split(":")
    host = getattr(import_module(module), name)()
    require(isinstance(host, CalendarReadHost), "calendar_read_host_required")
    return host
