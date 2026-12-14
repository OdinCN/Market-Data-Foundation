"""Admit explicitly authorized stock days from a retained official TDX ZIP."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from stat import S_ISREG
from typing import ClassVar
from zoneinfo import ZoneInfo

from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_stock_daily_reconcile import replay_values
from market_data_foundation.historical.tdx_stock_exchange_status import (
    load_exchange_status,
)
from market_data_foundation.historical.tdx_stock_history_archive import (
    DAY,
    MARKETS,
    OFFICIAL_URL,
    RawDay,
    StockWindow,
    iter_stock_days,
)
from market_data_foundation.storage import tdx_kline_visibility
from market_data_foundation.storage.tdx_daily_pg import (
    ARCHIVE_PRIORITY,
    ARCHIVE_SOURCE,
    COPY,
    MAX_ROWS,
    TOKEN,
    Bar,
    Counts,
    aware,
    digest,
    sql_file,
)
from market_data_foundation.storage.tdx_p0 import (
    P0_COMMIT_FAMILY,
    P0_SCHEMA,
    PgStore,
    publication_evidence_key,
    require_daily_write_ready,
)

FORMAT = "mdf.tdx.stock-archive-admission.v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")
_SHA256 = re.compile(r"[a-f0-9]{64}")


def _sha256(value):
    return type(value) is str and _SHA256.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class ArchiveAcquisition:
    """Trusted caller attests the actual download time and pins its receipt."""

    sha256: str
    acquired_at: datetime
    receipt_sha256: str
    url: str = OFFICIAL_URL

    def evidence(self):
        require(
            self.url == OFFICIAL_URL
            and _sha256(self.sha256)
            and _sha256(self.receipt_sha256),
            "archive_official_acquisition_required",
        )
        aware(self.acquired_at)
        return dict(
            url=self.url,
            sha256=self.sha256,
            acquired_at=self.acquired_at.astimezone(UTC).isoformat(),
            receipt_sha256=self.receipt_sha256,
        )


@dataclass(frozen=True, slots=True)
class AuthorizedDay:
    day: date
    exchange_open: bool
    suspended: bool


@dataclass(frozen=True, slots=True)
class StockAuthorization:
    """One exchange identity and its exact approved days from retained evidence."""

    market: int
    code: str
    exchange: str
    listed_on: date
    delisted_on: date
    days: tuple[AuthorizedDay, ...]
    lifecycle_sha256: str
    calendar_sha256: str
    suspension_sha256: str

    def validate(self, acquired_at):
        require(
            type(self.market) is int
            and self.market in MARKETS
            and self.exchange == MARKETS[self.market].upper(),
            "archive_exchange_mismatch",
        )
        require(
            type(self.listed_on) is date
            and type(self.delisted_on) is date
            and self.listed_on < self.delisted_on,
            "archive_lifecycle_required",
        )
        require(
            all(
                _sha256(value)
                for value in (
                    self.lifecycle_sha256,
                    self.calendar_sha256,
                    self.suspension_sha256,
                )
            ),
            "archive_exchange_evidence_required",
        )
        require(
            type(self.days) is tuple and 1 <= len(self.days) <= 800,
            "archive_day_budget",
        )
        for item in self.days:
            require(
                type(item) is AuthorizedDay and type(item.day) is date,
                "archive_authorized_day_required",
            )
            require(
                self.listed_on <= item.day < self.delisted_on,
                "archive_day_outside_lifecycle",
            )
            require(item.exchange_open is True, "archive_exchange_closed_or_unknown")
            require(item.suspended is False, "archive_suspension_conflict_or_unknown")
            require(
                item.day <= acquired_at.astimezone(SHANGHAI).date(),
                "archive_day_after_acquisition",
            )
        days = sorted(item.day for item in self.days)
        require(len(set(days)) == len(days), "archive_duplicate_authorized_day")
        StockWindow(self.market, self.code, days[0], days[-1])
        return days

    def evidence(self, days):
        # Validation requires an open exchange and known non-suspension for each key.
        return dict(
            market=self.market,
            code=self.code,
            exchange=self.exchange,
            listed_on=self.listed_on.isoformat(),
            delisted_on=self.delisted_on.isoformat(),
            days=[day.isoformat() for day in days],
            exchange_open=True,
            suspended=False,
            lifecycle_sha256=self.lifecycle_sha256,
            calendar_sha256=self.calendar_sha256,
            suspension_sha256=self.suspension_sha256,
        )


@dataclass(frozen=True, slots=True)
class ArchiveBatch:
    batch_id: str
    acquisition: ArchiveAcquisition
    authorization_sha256: str
    stocks: tuple[StockAuthorization, ...]
    source: ClassVar[str] = ARCHIVE_SOURCE


def _raw_evidence(row: RawDay, bar: Bar):
    return dict(
        member=row.member,
        offset=row.offset,
        byte_length=DAY.size,
        date_raw=row.date_raw,
        prices_fen=[row.open_cents, row.high_cents, row.low_cents, row.close_cents],
        volume_shares=row.volume_shares,
        amount_bits=row.amount_bits,
        reserved_bits=row.reserved_bits,
        value_digest=bar.value_digest,
    )


def _file_stamp(path):
    info = path.stat()
    require(S_ISREG(info.st_mode), "archive_regular_file_required")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _prepare(path, batch):
    require(type(batch) is ArchiveBatch, "archive_batch_required")
    require(
        type(batch.batch_id) is str
        and TOKEN.fullmatch(batch.batch_id) is not None
        and batch.batch_id.startswith("archive-"),
        "batch_id_invalid",
    )
    require(
        type(batch.acquisition) is ArchiveAcquisition
        and _sha256(batch.authorization_sha256),
        "archive_batch_evidence_required",
    )
    archive = batch.acquisition.evidence()
    require(
        type(batch.stocks) is tuple and 1 <= len(batch.stocks) <= 64,
        "archive_scope_budget",
    )
    requested, evidence, windows = {}, {}, []
    for stock in batch.stocks:
        require(type(stock) is StockAuthorization, "archive_stock_required")
        days = stock.validate(batch.acquisition.acquired_at)
        key = stock.market, stock.code
        require(key not in requested, "archive_duplicate_stock")
        requested[key] = set(days)
        evidence[f"{stock.market}:{stock.code}"] = [
            dict(
                format=FORMAT,
                archive=archive,
                authorization_sha256=batch.authorization_sha256,
                stock=stock.evidence(days),
                rows={},
            )
        ]
        windows.append(StockWindow(*key, days[0], days[-1]))
    require(sum(map(len, requested.values())) <= MAX_ROWS, "batch_budget")
    path = Path(path)
    stamp = _file_stamp(path)
    bars = {}
    for row in iter_stock_days(
        path, expected_sha256=archive["sha256"], windows=windows
    ):
        key = row.market, row.code
        if row.trading_day not in requested[key]:
            continue
        values = replay_values(row)
        require(values is not None, "archive_authorized_day_invalid")
        bar = Bar(*key, row.trading_day, values)
        require(bar.key not in bars, "archive_duplicate_row")
        bars[bar.key] = bar
        evidence[f"{row.market}:{row.code}"][0]["rows"][row.trading_day.isoformat()] = (
            _raw_evidence(row, bar)
        )
    require(stamp == _file_stamp(path), "archive_changed_during_replay")
    require(
        len(bars) == sum(map(len, requested.values())), "archive_authorized_day_missing"
    )
    fingerprint = digest(
        dict(source=batch.source, batch_id=batch.batch_id, evidence=evidence)
    )
    return tuple(bars[k] for k in sorted(bars)), evidence, fingerprint


# Classify against physical facts, including SDK rows awaiting publication.
# The global lock is shared with both SDK lock modes. An unexpected concurrent
# writer bypassing that lock causes a uniqueness failure and rolls back the batch.
_CLASSIFY = """
CREATE TEMP TABLE tdx_daily_delta ON COMMIT DROP AS
SELECT s.*,
       CASE WHEN c.market IS NULL THEN 'NEW'
            WHEN v.available_at IS NULL OR v.available_at > %(admitted)s THEN 'PENDING'
            ELSE 'BLOCKED' END AS disposition
FROM pg_temp.tdx_daily_stage s
LEFT JOIN mdf_tdx_daily.bars_daily_current c
USING (market,instrument,period,trading_day,basis)
LEFT JOIN mdf_tdx_daily.p0_visible_batch_publications v
  ON (v.source,v.batch_id)=(c.value_source,c.batch_id)
"""
_INSERT = """
INSERT INTO mdf_tdx_daily.bars_daily_current
(market,instrument,period,trading_day,basis,open,high,low,close,volume,amount,
 units,value_digest,value_source,source_priority,source_observed_at,
 value_changed_at,batch_id)
SELECT market,instrument,period,trading_day,basis,open,high,low,close,volume,amount,
       units,value_digest,%(source)s,%(priority)s,received_at,%(admitted)s,%(batch)s
FROM pg_temp.tdx_daily_delta WHERE disposition='NEW'
"""
_REPLAY = """
SELECT market,instrument,batch_digest,source_priority,new_count,unchanged_count,
       changed_count,blocked_count
FROM mdf_tdx_daily.source_refresh_batches
WHERE (source,batch_id)=(%(source)s,%(batch)s)
"""
_PUBLICATION_KEY = """
SELECT commit_evidence_key FROM mdf_tdx_daily.p0_batch_publications
WHERE (source,batch_id)=(%(source)s,%(batch)s)
"""
_PUBLISH = """
INSERT INTO mdf_tdx_daily.p0_batch_publications
    (source,batch_id,available_at,commit_evidence_key)
VALUES (%(source)s,%(batch)s,statement_timestamp(),%(key)s)
"""
_RETAINED_HALT = """
SELECT 1 FROM mdf_tdx_daily.p0_universes u
CROSS JOIN LATERAL jsonb_array_elements(CASE
    WHEN jsonb_typeof(u.details->'suspensions')='array'
    THEN u.details->'suspensions' ELSE '[]'::jsonb END) AS event
JOIN pg_temp.tdx_daily_stage s
  ON event->>'market'=s.market::text AND event->>'instrument'=s.instrument
 AND s.trading_day BETWEEN (event->>'start')::date AND (event->>'end')::date
WHERE u.available_at <= %(admitted)s LIMIT 1
"""


def _check_members(reader, batch, cutoff):
    """Require the published listing episode and retained exchange status."""
    roster = reader.universe(as_of=cutoff)
    status = load_exchange_status(cutoff)
    require(roster and status is not None, "archive_membership_evidence_missing")
    members = {(m["market"], m["instrument"]): m["evidence"] for m in roster["members"]}
    for stock in batch.stocks:
        key = stock.market, stock.code
        proof = members.get(key, {})
        listing, end = stock.listed_on.isoformat(), stock.delisted_on.isoformat()
        require(
            proof.get("listing_date") == listing
            and proof.get("delist_date") == end
            and proof.get("sha256") == stock.lifecycle_sha256
            and status.sha256 == stock.suspension_sha256
            and status.lifecycle(key, {"listing_date": listing}).get("delist_date")
            == end,
            "archive_listing_episode_mismatch",
        )
        require(
            not any(status.suspensions(key, item.day, item.day) for item in stock.days),
            "archive_retained_suspension_conflict",
        )


# An incomplete SDK publication must never become a permanent skip receipt.
# A missing weekly trigger must roll back the entire daily publication.
_TRACKED = """
WITH expected AS (
    SELECT DISTINCT trading_day-(extract(isodow FROM trading_day)::integer-1)
        AS week_start
    FROM pg_temp.tdx_daily_delta WHERE disposition='NEW'
), actual AS (
    SELECT week_start,evidence_key FROM mdf_tdx_daily.stock_weekly_daily_changes
    WHERE (source,batch_id)=(%(source)s,%(batch)s)
)
SELECT NOT EXISTS (
    SELECT 1 FROM expected e FULL JOIN actual a USING (week_start)
    WHERE e.week_start IS NULL OR a.evidence_key IS DISTINCT FROM %(key)s
)
"""


def _apply(conn, batch, bars, evidence, fingerprint, *, store):
    groups = defaultdict(int)
    for bar in bars:
        groups[bar.market, bar.instrument] += 1
    params = dict(
        source=batch.source,
        batch=batch.batch_id,
        priority=ARCHIVE_PRIORITY,
        digest=fingerprint,
        evidence=Jsonb(evidence),
    )
    received = batch.acquisition.acquired_at
    key = publication_evidence_key(batch)
    params["key"] = key
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        cur.execute("SET LOCAL lock_timeout = '5s'")
        cur.execute("SET LOCAL statement_timeout = '30s'")
        cur.execute("SELECT pg_advisory_xact_lock(721603, 1)")
        require_daily_write_ready(conn)
        cur.execute(_REPLAY, params)
        previous = cur.fetchall()
        cur.execute(_PUBLICATION_KEY, params)
        publication = cur.fetchone()
        if previous:
            require(
                len(previous) == len(groups)
                and all(
                    (md, code) in groups
                    and (prior, rank) == (fingerprint, ARCHIVE_PRIORITY)
                    and unchanged == changed == 0
                    and new + blocked == groups[md, code]
                    for (
                        md,
                        code,
                        prior,
                        rank,
                        new,
                        unchanged,
                        changed,
                        blocked,
                    ) in previous
                ),
                "batch_identity_reuse",
            )
            new = sum(row[4] for row in previous)
            require(
                publication == ((key,) if new else None),
                "archive_publication_identity_mismatch",
            )
            return Counts(new=new, blocked=len(bars) - new, replay=True)

        require(publication is None, "archive_publication_identity_mismatch")
        cur.execute(
            "SELECT 1 FROM mdf_tdx_daily.p0_batch_publications WHERE batch_id=%s",
            (batch.batch_id,),
        )
        require(cur.fetchone() is None, "batch_identity_reuse")
        cur.execute("SELECT clock_timestamp()")
        params["admitted"] = cur.fetchone()[0]
        require(received <= params["admitted"], "archive_acquisition_after_admission")
        days = {bar.trading_day for bar in bars}
        reader = store.on_connection(conn)
        _check_members(reader, batch, params["admitted"])
        calendar = reader.trading_calendar(
            as_of=params["admitted"], start=min(days), end=max(days)
        )
        require(
            all(calendar.get(day) is True for day in days),
            "archive_retained_calendar_conflict",
        )
        cur.execute(sql_file("002_stage.sql"))
        scope_indices = {scope: index for index, scope in enumerate(sorted(groups))}
        with cur.copy(COPY) as copy:
            for bar in bars:
                copy.write_row(
                    (
                        *bar.copy_row(),
                        scope_indices[bar.market, bar.instrument],
                        received,
                    )
                )
        cur.execute("ANALYZE pg_temp.tdx_daily_stage")
        cur.execute(_RETAINED_HALT, params)
        require(cur.fetchone() is None, "archive_retained_suspension_conflict")
        cur.execute(_CLASSIFY, params)
        cur.execute(
            "SELECT 1 FROM pg_temp.tdx_daily_delta WHERE disposition='PENDING' LIMIT 1"
        )
        require(cur.fetchone() is None, "archive_existing_publication_pending")
        cur.execute(_INSERT, params)
        new = cur.rowcount
        cur.execute(sql_file("005_refresh.sql"), params)
        require(cur.rowcount == len(groups), "archive_atomic_write_count_mismatch")
        if new:
            cur.execute(_PUBLISH, params)
            cur.execute(_TRACKED, params)
            require(cur.fetchone()[0], "archive_weekly_tracking_incomplete")
            tdx_kline_visibility.register(conn, P0_SCHEMA, P0_COMMIT_FAMILY, key)
        return Counts(new=new, blocked=len(bars) - new)


def write_archive_batch(
    conn, path: Path, batch: ArchiveBatch, *, store: PgStore
) -> Counts:
    """Add only missing native stock bars; acquire no provider or DB connection.

    Pass the application store with its bound trading calendar. Membership and
    sessions are read on the same connection as the write.
    Supply an idle autocommit connection, an immutable retained ZIP
    and independently reviewed acquisition/authorization evidence. Its claims
    and digests are bound to exact dates and verified ZIP bytes. Facts, receipt,
    daily publication and change tracking commit together. If the result is
    uncertain, retry the same batch and evidence on a fresh connection.
    """
    require(
        conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE,
        "tdx_p0_publication_requires_idle_connection",
    )
    result = _apply(conn, batch, *_prepare(path, batch), store=store)
    if result.new:
        require(
            tdx_kline_visibility.seal(
                conn, P0_SCHEMA, P0_COMMIT_FAMILY, publication_evidence_key(batch)
            )
            is not None,
            "tdx_p0_commit_evidence_missing",
        )
    return result


def archive_original(*, row, evidence, source, batch_id, value_digest, role):
    """Describe a retained ZIP record without disclosing its local file path."""
    proof = evidence[0] if isinstance(evidence, list) and len(evidence) == 1 else {}
    proof = proof if isinstance(proof, dict) else {}
    archive = proof.get("archive", {})
    stock = proof.get("stock", {})
    day = row["trading_day"].isoformat()
    raw = proof.get("rows", {}).get(day, {})
    bound = (
        source == ARCHIVE_SOURCE
        and proof.get("format") == FORMAT
        and archive.get("url") == OFFICIAL_URL
        and _sha256(archive.get("sha256"))
        and _sha256(archive.get("receipt_sha256"))
        and _sha256(proof.get("authorization_sha256"))
        and stock.get("market") == row["market"]
        and stock.get("code") == row["instrument"]
        and day in stock.get("days", ())
        and _sha256(value_digest)
        and raw.get("value_digest") == value_digest
    )
    return dict(
        backend="local",
        locator=None,
        sha256=archive.get("sha256"),
        role=role,
        representation="tdx_official_day_zip",
        record_binding="matched" if bound else "archive_record_evidence_missing",
        selector=dict(
            source=source,
            batch_id=batch_id,
            archive=archive,
            authorization_sha256=proof.get("authorization_sha256"),
            stock=stock,
            trading_day=day,
            raw=raw,
        ),
    )


def verify_archive_row(path: Path, original: dict) -> None:
    """Check an explicitly supplied original ZIP and its byte-level row binding."""
    require(
        original["representation"] == "tdx_official_day_zip"
        and original["record_binding"] == "matched",
        "archive_record_evidence_missing",
    )
    selector = original["selector"]
    day = date.fromisoformat(selector["trading_day"])
    stock = selector["stock"]
    window = StockWindow(stock["market"], stock["code"], day, day)
    path = Path(path)
    stamp = _file_stamp(path)
    records = [
        row
        for row in iter_stock_days(
            path, expected_sha256=original["sha256"], windows=[window]
        )
        if row.trading_day == day
    ]
    require(stamp == _file_stamp(path), "archive_changed_during_replay")
    require(len(records) == 1, "archive_record_missing_or_ambiguous")
    (row,) = records
    values = replay_values(row)
    require(
        values is not None
        and _raw_evidence(row, Bar(row.market, row.code, day, values))
        == selector["raw"],
        "archive_original_row_mismatch",
    )
