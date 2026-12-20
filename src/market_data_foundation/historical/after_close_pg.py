"""Read the existing local publications in one caller-owned database snapshot."""

from contextlib import contextmanager
from datetime import datetime, time
from zoneinfo import ZoneInfo

from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.after_close_delivery import digest, wire
from market_data_foundation.historical.index_kline import IndexKline
from market_data_foundation.historical.index_kline_store import Store
from market_data_foundation.historical.index_relational_reader import (
    IndexRelationalUnavailable,
)
from market_data_foundation.historical.lineage_market_index import _public_schema
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.storage.tdx_p0 import (
    PgStore,
    member_scope,
    visible_versions,
)

ZONE = ZoneInfo("Asia/Shanghai")
BENCHMARK = "index:0:399006"


@contextmanager
def snapshot(conn):
    """Do not commit, downgrade or change an existing caller transaction."""
    if conn.info.transaction_status == TransactionStatus.IDLE:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield
    else:
        require(
            conn.info.transaction_status == TransactionStatus.INTRANS,
            "after_close_connection_not_ready",
        )
        level, readonly = conn.execute(
            "SELECT current_setting('transaction_isolation'),"
            "current_setting('transaction_read_only')"
        ).fetchone()
        require(
            level in {"repeatable read", "serializable"} and readonly == "on",
            "after_close_read_only_snapshot_required",
        )
        yield


class Reader:
    def __init__(self, conn, as_of, index_schema):
        self.conn, self.as_of = conn, as_of
        head, db, startup, mvcc, can_identify = conn.execute(
            """SELECT statement_timestamp(), (SELECT oid FROM pg_database
            WHERE datname=current_database()), pg_postmaster_start_time(),
            pg_current_snapshot()::text,
            has_function_privilege('pg_control_system()','EXECUTE')"""
        ).fetchone()
        require(as_of <= head, "after_close_future_cutoff")
        # Never guess source continuity from the user-supplied schema or cutoff.
        # If the cluster identity is not readable, just revalidate the dependency
        # dates. The business result doesn't depend on privileges to inspect it.
        self.source_snapshot = None
        if can_identify:
            system_id = conn.execute(
                "SELECT system_identifier FROM pg_control_system()"
            ).fetchone()[0]
            self.source_snapshot = digest(wire([system_id, db, startup, mvcc]))
        else:
            # Even a minimally privileged reader can reuse within the same
            # transaction on this live backend; don't claim cross-session reuse.
            pid, started, tx = conn.execute(
                "SELECT pg_backend_pid(), backend_start, transaction_timestamp() "
                "FROM pg_stat_activity WHERE pid=pg_backend_pid()"
            ).fetchone()
            self.source_snapshot = digest(
                wire(["session", db, startup, pid, started, tx, mvcc])
            )
        self.status_binding = self._status_version()
        self.stocks = PgStore().on_connection(conn)
        self._venue_days = {}
        self.index, self.selection = None, None
        self.catalog_issue = None
        try:
            schema = _public_schema(conn, index_schema)
            self.index = IndexKline(conn, Store(schema), head)
            self.selection = self.index.selection("1d", None, as_of, None, None)
            require(self.selection.cutoff == as_of, "after_close_index_cutoff_mixed")
        except IndexRelationalUnavailable as exc:
            self.catalog_issue = exc.classification
        except ContractError as exc:
            if str(exc) != "index_lineage_public_binding_required":
                raise
            self.catalog_issue = str(exc)

    def _status_version(self):
        status = load_exchange_status(self.as_of)
        return status.sha256 if status is not None else None

    def check_binding(self):
        require(
            self.status_binding == self._status_version(), "after_close_status_changed"
        )

    def calendar(self, start, end):
        return self.stocks.trading_calendar(as_of=self.as_of, start=start, end=end)

    def venue_days(self, days):
        # Reuse the eligibility reader’s day-specific calendar selection. Only
        # check the dates actually traversed, not all dates in a study window.
        from market_data_foundation.historical.tdx_research_eligibility import (
            _day_calendar,
        )

        with self.conn.cursor(row_factory=dict_row) as cur:
            for day in sorted(days - self._venue_days.keys()):
                roster = self.stocks.universe(
                    day=day, as_of=self.as_of, with_members=False
                )
                self._venue_days[day] = _day_calendar(cur, roster, day, self.as_of)
        return {d: self._venue_days[d] for d in days}

    def benchmark(self, day):
        header = dict(
            security_id=BENCHMARK,
            instrument="399006",
            market=0,
            close=None,
            unit="index point",
            catalog_version=self.selection.snapshot if self.selection else None,
            coverage_version=self.selection.coverage if self.selection else None,
        )
        if self.catalog_issue:
            return dict(header, state=self.catalog_issue)
        routes = [r for r in self.selection.routes if r["security_id"] == BENCHMARK]
        if len({r["official_id"] for r in routes}) != 1:
            return dict(header, state="IDENTITY_UNVERIFIED")
        owner = routes[0]["official_id"]
        args = dict(
            self.selection.read_filters(),
            period="1d",
            exact_sid=True,
            latest=False,
            start=day,
            end=day,
            offset=0,
            limit=1,
        )
        args.update(official_ids=[owner], security_ids=[BENCHMARK])
        page = self.index.store.read(self.conn, args)
        require(page.total == len(page.rows) <= 1, "after_close_benchmark_key")
        header["official_id"] = owner
        if not page.rows:
            return dict(header, state="NO_VISIBLE_CLOSE")
        r = page.rows[0]
        require(
            r["official_id"] == owner
            and r["security_id"] == BENCHMARK
            and r["source_date"] == r["slot"] == day
            and r["available_at"] <= self.as_of
            and r["source_available_at"] <= self.as_of,
            "after_close_benchmark_mixed",
        )
        verified_at = r["identity_verified_at"]
        if not self.selection.official_catalog and (
            not r["identity_snapshot"] or not verified_at or verified_at > self.as_of
        ):
            return dict(header, state="IDENTITY_UNVERIFIED")
        for key in (
            "source_version",
            "release_id",
            "source_run",
            "units",
            "available_at",
            "source_available_at",
            "observed_at",
            "identity_snapshot",
            "identity_verified_at",
            "evidence_sha256",
        ):
            header[key] = r[key]
        if verified_at and verified_at > self.as_of:
            # The admitted directory suffices; do not disclose a later identity
            # attestation that was not visible at this request cutoff.
            header["identity_snapshot"] = header["identity_verified_at"] = None
        require(
            not r["observed_at"] or r["observed_at"] <= self.as_of,
            "after_close_future_observation",
        )
        if r["units"] != "TDX_STANDARD_INDEX_POINTS_LOTS_CNY":
            return dict(header, state="UNVERIFIED_UNITS")
        if (
            r["is_complete"] is False
            or not r["observed_at"]
            or r["observed_at"] < datetime.combine(day, time(15), ZONE)
        ):
            return dict(header, state="UNCONFIRMED_CLOSE")
        return dict(header, state="AVAILABLE", close=format(r["close"], "f"))

    def segment(self, day):
        from market_data_foundation.historical.tdx_research_eligibility import day_facts

        with self.conn.cursor(row_factory=dict_row) as cur:
            observed = cur.execute(
                visible_versions("trading_day=%(day)s AND " + member_scope(False))
                + " SELECT * FROM versions ORDER BY market,instrument",
                dict(day=day, snapshot=None, cutoff=self.as_of),
            ).fetchall()
        prices = {}
        for bar in observed:
            received = bar["received_at"]
            require(
                bar["trading_day"] == day
                and bar["available_at"] <= self.as_of
                and (not received or received <= self.as_of),
                "after_close_future_observation",
            )
            if not received or received < datetime.combine(day, time(15), ZONE):
                bar["close_unverified_reason"] = "NO_AFTER_CLOSE_OBSERVATION"
            key = (bar["market"], bar["instrument"])
            require(key not in prices, "after_close_duplicate_stock")
            prices[key] = {
                field: bar[field]
                for field in ("source", "batch_id", "available_at", "received_at")
            }
        facts = day_facts(self.conn, day=day, as_of=self.as_of, observations=observed)
        header = {k: v for k, v in facts.items() if k not in {"rows", "as_of"}}
        rows = {}
        for row in facts["rows"]:
            key = row["market"], row["instrument"]
            sid = f"{key[0]}:{key[1]}"
            require(sid not in rows, "after_close_duplicate_stock")
            rows[sid] = dict(row, price_publication=prices.get(key))
        require(
            all(f"{m}:{code}" in rows for m, code in prices),
            "after_close_observed_identity_dropped",
        )
        return wire(
            dict(
                header=dict(qualification=header, benchmark=self.benchmark(day)),
                rows=rows,
            )
        )
