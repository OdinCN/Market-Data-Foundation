"""Publish stock Type5 weeks from one explicitly retained source capture."""

import json
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from psycopg.pq import TransactionStatus

from market_data_foundation.canonical.kernel import CanonicalKernel
from market_data_foundation.canonical.model import (
    AcquisitionOccurrence,
    DataRun,
    DatasetVersion,
    Decision,
    EvidenceMaterial,
    EvidenceRequirement,
    FiniteScope,
    Grade,
    Key,
    Kind,
    OutputMapping,
    Publication,
    PublicationRequest,
    RunKind,
    Scope,
    Transform,
    digest,
    require,
)
from market_data_foundation.canonical.postgres import PostgresLedger
from market_data_foundation.canonical.rules import STOCK_NATIVE_WEEKLY
from market_data_foundation.historical.daily_bars import (
    RAW_DAILY_BARS,
    TDX_R1_DAILY_BINDING,
    TDX_R1_DAILY_SOURCE,
)
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    decode_stock_weekly_capture,
    encode_stock_weekly,
    postgres_receipt_time,
)
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.storage.tdx_stock_weekly_projection import prepare_publish

DEFINITION = replace(
    RAW_DAILY_BARS,
    identity=STOCK_NATIVE_WEEKLY.identity,
    revision=STOCK_NATIVE_WEEKLY.revision,
    domain_contract="Native TDX Type5; calendar week; actual receipt/publication",
    purpose="沪深北 A 股原生周 K",
    key_semantics="family + exchange + instrument + week_start",
    temporal_semantics="Native week; source day, receipt and publication separate",
    unit_semantics="SDK OHLC/amount thousandths; volume lots; native price basis",
    completeness_semantics="Directory denominator; explicit missing quotes",
)
SOURCE = replace(
    TDX_R1_DAILY_SOURCE,
    identity="mdf.source.tdx.stock-weekly",
    contract_revision="r1",
    product="injoyai/tdx Go SDK",
    operation="stock-weekly",
    build_revision="2a9000681f5a9896ea98e4de8bc4904f1dce78ba",
    projection_revision="native-type5-r1",
    variant="native-weekly-v100",
    acquisition_mode="live",
    temporal_contract="Native week date is a projection; actual receipt is separate",
    freshness_contract="Actual receipt; closed and partial native weeks distinguished",
    completeness_contract=(
        "bounded frozen current directory; native weeks and explicit gaps"
    ),
    pagination_contract="Bounded native offset/count and independent overlapping pages",
)
MAPPING = "stock-weekly"
BINDING = replace(
    TDX_R1_DAILY_BINDING,
    identity="mdf.binding.tdx.stock-weekly",
    revision="r1",
    source=SOURCE.key,
    compatibility_policy="pinned Go v1.0.0; native Type5 and exact decoder kind",
    limitations=(
        "no provider fallback",
        "current directory is not historical membership",
        "native page price context requires qualification",
        "source event time unknown",
        "weekly and daily quantity projections may differ",
    ),
    mappings=(
        OutputMapping(
            MAPPING,
            DEFINITION.key,
            "r1",
            "calendar-week-r1",
            Scope(),
            EvidenceRequirement(frozenset({Grade.NORMALIZED})),
        ),
    ),
)
SHANGHAI = ZoneInfo("Asia/Shanghai")
_FIELDS = ("Open", "High", "Low", "Close", "Volume", "Amount")


def _receipt(path):
    from market_data_foundation.runtime.retained_artifacts import RetainedArtifacts

    bound = RetainedArtifacts.from_env()
    checkpoint_path = path.with_name("complete.json")
    if bound is not None:
        checkpoint_path = bound.file(checkpoint_path)
    checkpoint = json.loads(checkpoint_path.read_bytes())
    if bound is not None:
        path = bound.file(path, sha256=checkpoint["raw_sha256"])
    original = path.read_bytes()
    require(
        path.name == "capture.jsonl" and digest(original) == checkpoint["raw_sha256"],
        "stock_weekly_archive_digest",
    )
    captures = [
        row
        for row in map(json.loads, original.splitlines())
        if row.get("operation") == "GetKline"
    ]
    require(len(captures) == 1, "stock_weekly_archive_capture_count")
    capture = captures[0]
    market, code = capture["market"], capture["code"]
    start, count = capture["start"], capture["count"]
    require(
        type(market) is int
        and market in (0, 1, 2)
        and isinstance(code, str)
        and re.fullmatch(r"(sz|sh|bj)[0-9]{6}", code)
        and a_share(market, code[2:])
        and type(start) is int
        and 0 <= start <= 65535
        and type(count) is int
        and 1 <= count <= 800
        and path.parent.name == f"{code}-{start}-main"
        and checkpoint["mode"] == "stock-week-scope"
        and checkpoint["arguments"] == [str(start), str(count), code],
        "stock_weekly_checkpoint_identity",
    )
    native = decode_stock_weekly_capture(capture, market, code[2:], start, count)
    return capture, native, checkpoint["raw_sha256"]


def _rows(capture, native, sessions):
    weeks = defaultdict(list)
    for day in sessions:
        weeks[day - timedelta(days=day.weekday())].append(day)

    rows = {}
    sha = digest(encode_stock_weekly(capture))
    received_at = postgres_receipt_time(capture["received_at"])
    code = capture["code"]
    for item in native:
        value = item["value"]
        source_day = date.fromisoformat(value["Time"][:10])
        week = source_day - timedelta(days=source_day.weekday())
        if week not in weeks:
            continue
        days = weeks[week]
        require(source_day in days and week not in rows, "stock_weekly_source_session")
        end = days[-1]
        closed = source_day == end and received_at >= datetime.combine(
            end, time(15, 5), SHANGHAI
        )
        rows[week] = dict(
            security_id="stock:" + code,
            market=capture["market"],
            instrument=code[2:],
            trading_day=end.isoformat(),
            week_start=week.isoformat(),
            week_end=end.isoformat(),
            source_trading_day=source_day.isoformat(),
            expected_sessions=[d.isoformat() for d in days],
            is_final=closed,
            is_complete=closed,
            bar_state="closed" if closed else "unclosed_or_partial",
            received_at=capture["received_at"],
            source_event_time=None,
            source_request_offset=capture["start"],
            source_count=capture["count"],
            raw_sha256=sha,
            sdk="go-v1.0.0",
            price_qualification="UNVERIFIED",
            daily_reconciliation="NOT_PERFORMED",
            **{k.lower(): value[k] for k in _FIELDS},
        )
    return [rows[week] for week in sorted(rows)]


def publish_stock_weekly(
    ledger: PostgresLedger,
    *,
    identity: str,
    capture_path: Path,
    sessions: tuple[date, ...],
    usable_at: datetime | None = None,
) -> Publication:
    """Replay one checkpointed capture; sessions are the complete selected weeks."""
    conn = ledger.connection
    require(
        conn.info.transaction_status == TransactionStatus.IDLE,
        "publication_connection_not_idle",
    )
    require(
        re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", identity),
        "stock_weekly_publication_identity",
    )
    require(
        sessions
        and all(type(day) is date for day in sessions)
        and tuple(sorted(set(sessions))) == sessions,
        "stock_weekly_sessions",
    )
    path = capture_path.resolve(strict=True)
    capture, native, archive_sha = _receipt(path)
    rows = _rows(capture, native, sessions)
    content = encode_stock_weekly(
        dict(
            rows=rows,
            native_contract="mdf.binding.tdx.stock-weekly@r1",
            provenance=dict(
                capture=str(path),
                raw_sha256=archive_sha,
                expected_sessions=[day.isoformat() for day in sessions],
                provider_requests=0,
            ),
        )
    )
    version_id = "tdx-live-stock-weekly-" + identity
    content_digest = digest(content)
    version_key = Key(Kind.VERSION, version_id)
    root = str(path.parent.parent)
    material_key = Key(Kind.MATERIAL, version_id + "-material")
    kernel = CanonicalKernel(ledger, ledger.server_now)
    with conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s),hashtext(%s))",
            (ledger.schema + ".stock_weekly_stage", version_id),
        )
        existing = ledger.get(version_key)
        if existing is None:
            prepare_publish(ledger)
            received = postgres_receipt_time(capture["received_at"])
            now = ledger.server_now()
            require(received <= now, "stock_weekly_receipt_after_freeze")
            transform = Transform("mdf.tdx.stock-weekly.normalize", "r1", ())
            run = DataRun(
                version_id + "-run",
                RunKind.REPROCESS,
                Scope(),
                now,
                now,
                "success",
                binding=BINDING.key,
                transform=transform,
                trigger="retained_replay",
                budget=0,
            )
            acquisition = AcquisitionOccurrence(
                version_id + "-acquisition",
                run.key,
                identity,
                SOURCE.key,
                BINDING.key,
                MAPPING,
                Scope(),
                (("code", capture["code"]), ("period", "5")),
                postgres_receipt_time(capture["requested_at"]),
                received,
                None,
                None,
                "historical_query",
                "bounded_observed",
                "actual_live_receipt",
                "success",
                external_receipt=root,
                provider_data_attempts=capture["request_wire_writes"],
            )
            material = EvidenceMaterial(
                material_key.identity,
                Grade.NORMALIZED,
                content_digest,
                Scope(),
                acquired_from=acquisition.key,
                controlled_ref=root,
            )
            for record in (SOURCE, DEFINITION, BINDING, run, acquisition, material):
                kernel.add(record)
            kernel.persist_version(
                DatasetVersion(
                    version_id,
                    DEFINITION.key,
                    FiniteScope(
                        tuple(r["security_id"] + ":" + r["trading_day"] for r in rows)
                    ),
                    Scope(),
                    now,
                    run.key,
                    content_digest,
                    binding=BINDING.key,
                    mapping=MAPPING,
                    acquisitions=(acquisition.key,),
                    materials=(material.key,),
                    transform=transform,
                    completeness="bounded_observed",
                ),
                content,
            )
        else:
            require(
                isinstance(existing, DatasetVersion)
                and existing.definition == DEFINITION.key
                and existing.materials == (material_key,)
                and existing.content_digest == content_digest
                and ledger.get_content(version_key) == content,
                "stock_weekly_staged_version_conflict",
            )
    return kernel.publish(
        PublicationRequest(
            version_id + "-publication",
            version_id + "-occurrence",
            version_key,
            "tdx-stock-weekly-replay-r1",
            Decision.PUBLISH,
            Scope(),
            (material_key,),
            frozenset({Grade.NORMALIZED}),
            "retained stock Type5 replay",
            required_completeness="bounded_observed",
            usable_at=usable_at,
        )
    )
