"""Retained GetGbbq responses and commit-bound reads for the offline pilot."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row

from market_data_foundation.canonical.model import require
from market_data_foundation.storage import tdx_kline_visibility

EVIDENCE_FAMILY = "tdx-getgbbq"
_SDK_VERSION = "v0.0.87"
_SDK_COMMIT = "51c1ed51020fa43727300339dd92cbecf06a7d2e"
# Only these retained v0.0.87 results are admitted by the offline adapter.
_LEDGER_SHA256 = "d0ef9a2b0a57f75e0c9ea29d5f002acf36487b738576f8d0d6d94d354b0f542c"
_OBSERVATION_WINDOW = (
    "2026-10-11T08:24:47.733257963Z",
    "2026-10-11T08:25:01.261132248Z",
)
_SAMPLES = {
    "stock:sh600519": (
        45,
        "e79eb727d6162a3761f1bfe014c8427ccb960539a2e31afb3049bc9aa2d0e648",
    ),
    "stock:sz000001": (
        81,
        "39e7b89501f6f510a46ec2b2f38de29229cd3804b07a2b274bff615181fb2b09",
    ),
}
_NUMBERS = ("C1", "C2", "C3", "C4")
_NATIVE_FIELDS = {"Code", "Time", "Category", *_NUMBERS}
_SQL = (
    Path(__file__).resolve().parents[3]
    / "db"
    / "tdx_corporate_actions"
    / "001_retained_replay.sql"
)


@dataclass(frozen=True)
class RetainedSnapshot:
    security_id: str
    source_code: str
    raw_sha256: str
    raw_payload: str
    sdk_version: str
    sdk_commit: str
    ledger_sha256: str
    observed_from: str
    observed_through: str

    @property
    def version_id(self):
        return f"tdx-gbbq-v0087-{self.raw_sha256}"

    def _record(self):
        return (
            self.security_id,
            self.source_code,
            self.raw_sha256,
            self.raw_payload,
            self.sdk_version,
            self.sdk_commit,
            self.ledger_sha256,
            self.observed_from,
            self.observed_through,
        )


def install(connection, schema):
    """Install only inside the caller's dedicated replay schema."""
    with connection.transaction():
        tdx_kline_visibility.install(connection, schema)
        connection.execute(
            _SQL.read_text().replace(
                "__SCHEMA__", sql.Identifier(schema).as_string(connection)
            )
        )


def _instant(value):
    require(isinstance(value, str), "tdx_gbbq_bad_timestamp")
    instant = datetime.fromisoformat(value)
    require(instant.utcoffset() is not None, "tdx_gbbq_bad_timestamp")
    return instant


def _validate_payload(raw_payload, security_id, source_code):
    require(
        security_id in _SAMPLES and security_id == f"stock:{source_code}",
        "tdx_gbbq_unsupported_retained_symbol",
    )
    document = json.loads(raw_payload, parse_float=Decimal)
    require(isinstance(document, dict), "tdx_gbbq_bad_response")
    events = document.get("List")
    require(
        type(document.get("Count")) is int
        and isinstance(events, list)
        and document["Count"] == len(events) == _SAMPLES[security_id][0],
        "tdx_gbbq_bad_event_count",
    )
    for event in events:
        require(
            isinstance(event, dict) and event.keys() == _NATIVE_FIELDS,
            "tdx_gbbq_bad_native_fields",
        )
        require(event["Code"] == source_code, "tdx_gbbq_wrong_market_or_code")
        _instant(event["Time"])
        require(
            type(event["Category"]) is int
            and all(type(event[key]) in {Decimal, int} for key in _NUMBERS),
            "tdx_gbbq_bad_native_value",
        )


def load_retained(source_directory, symbol):
    """Verify old decoded SDK bytes against their original batch ledger."""
    require(symbol in _SAMPLES, "tdx_gbbq_unsupported_retained_symbol")
    source_code = symbol.removeprefix("stock:")
    case_name = f"gbbq_{source_code}"
    directory = Path(source_directory)
    ledger_bytes = (directory / "ledger.json").read_bytes()
    ledger_sha256 = hashlib.sha256(ledger_bytes).hexdigest()
    require(ledger_sha256 == _LEDGER_SHA256, "tdx_gbbq_ledger_digest_mismatch")
    ledger = json.loads(ledger_bytes)
    require(
        ledger.get("version") == _SDK_VERSION and ledger.get("commit") == _SDK_COMMIT,
        "tdx_gbbq_wrong_sdk",
    )
    observed_from = ledger["started"]
    observed_through = ledger["completed"]
    require(
        (observed_from, observed_through) == _OBSERVATION_WINDOW,
        "tdx_gbbq_observation_window_mismatch",
    )
    cases = [case for case in ledger["cases"] if case.get("name") == case_name]
    require(len(cases) == 1, "tdx_gbbq_case_not_identified")
    original = (directory / f"{case_name}.json").read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    case = cases[0]
    require(
        case.get("status") == "OK"
        and case.get("bytes") == len(original)
        and case.get("sha256") == digest == _SAMPLES[symbol][1]
        and case.get("rows") == _SAMPLES[symbol][0],
        "tdx_gbbq_case_evidence_mismatch",
    )
    payload = original.decode("utf-8")
    _validate_payload(payload, symbol, source_code)
    return RetainedSnapshot(
        symbol,
        source_code,
        digest,
        payload,
        _SDK_VERSION,
        _SDK_COMMIT,
        ledger_sha256,
        observed_from,
        observed_through,
    )


def publish_retained(connection, schema, snapshot):
    """Publish immutable retained bytes and keep the first durable COMMIT proof."""
    require(
        connection.info.transaction_status == TransactionStatus.IDLE,
        "tdx_gbbq_requires_idle_publication",
    )
    _validate_payload(snapshot.raw_payload, snapshot.security_id, snapshot.source_code)
    require(
        snapshot.sdk_version == _SDK_VERSION
        and snapshot.sdk_commit == _SDK_COMMIT
        and snapshot.ledger_sha256 == _LEDGER_SHA256
        and hashlib.sha256(snapshot.raw_payload.encode()).hexdigest()
        == snapshot.raw_sha256
        == _SAMPLES[snapshot.security_id][1]
        and (snapshot.observed_from, snapshot.observed_through) == _OBSERVATION_WINDOW,
        "tdx_gbbq_snapshot_evidence_mismatch",
    )
    table = sql.Identifier(schema, "tdx_corporate_action_snapshots")
    columns = sql.SQL(
        "security_id,source_code,raw_sha256,raw_payload,sdk_version,sdk_commit,"
        "ledger_sha256,observed_from,observed_through"
    )
    record = snapshot._record()
    with connection.transaction(), connection.cursor(row_factory=tuple_row) as cursor:
        inserted = cursor.execute(
            sql.SQL("""
                INSERT INTO {table} (version_id,{columns})
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (version_id) DO NOTHING
                RETURNING version_id
            """).format(table=table, columns=columns),
            (snapshot.version_id, *record),
        ).fetchone()
        if inserted:
            require(
                cursor.execute("SHOW track_commit_timestamp").fetchone() == ("on",),
                "tdx_gbbq_commit_tracking_unavailable",
            )
            tdx_kline_visibility.register(
                connection, schema, EVIDENCE_FAMILY, snapshot.version_id
            )
        else:
            original = cursor.execute(
                sql.SQL("SELECT {columns} FROM {table} WHERE version_id=%s").format(
                    table=table, columns=columns
                ),
                (snapshot.version_id,),
            ).fetchone()
            require(original == record, "tdx_gbbq_version_evidence_conflict")
    witness = tdx_kline_visibility.seal(
        connection, schema, EVIDENCE_FAMILY, snapshot.version_id
    )
    require(witness is not None, "tdx_gbbq_commit_evidence_missing")
    return snapshot.version_id


def query_retained(connection, schema, security_id, cutoff, version=None):
    """Build JSON in PostgreSQL so original numeric literals avoid float coercion."""
    require(cutoff.utcoffset() is not None, "tdx_gbbq_bad_cutoff")
    with connection.cursor(row_factory=tuple_row) as cursor:
        row = cursor.execute(
            sql.SQL("""
                WITH request AS (
                    SELECT %s::text AS security_id, %s::timestamptz AS cutoff,
                           %s::text AS pinned, %s::text AS evidence_family
                ),
                proved AS (
                    SELECT snapshot.*, proof.at AS committed_at,
                           evidence.independently_observed_at AS commit_observed_at,
                           greatest(snapshot.logical_registered_at,proof.at)
                               AS visible_at
                    FROM request
                    JOIN {s}.tdx_corporate_action_snapshots snapshot
                      ON snapshot.security_id=request.security_id
                    JOIN {s}.kline_commit_evidence evidence
                      ON evidence.family=request.evidence_family
                     AND evidence.version_id=snapshot.version_id
                    CROSS JOIN LATERAL (
                        SELECT {s}.kline_visible_at(
                            request.evidence_family,snapshot.version_id,NULL
                        ) AS at
                    ) proof
                    WHERE proof.at IS NOT NULL
                      AND (request.pinned IS NULL OR snapshot.version_id=request.pinned)
                ),
                selected AS (
                    SELECT proved.* FROM proved, request
                    WHERE proved.visible_at <= request.cutoff
                    ORDER BY proved.visible_at DESC, proved.version_id LIMIT 1
                )
                SELECT json_build_object(
                    'security_id', request.security_id,
                    'as_of', request.cutoff,
                    'version', selected.version_id,
                    'coverage', CASE WHEN selected.version_id IS NULL
                                     THEN 'not_retained' ELSE 'retained_sample' END,
                    'provider_requests', 0,
                    'visible_at', selected.visible_at,
                    'committed_at', selected.committed_at,
                    'commit_observed_at', selected.commit_observed_at,
                    'source', CASE WHEN selected.version_id IS NOT NULL
                        THEN json_build_object(
                            'operation', 'GetGbbq',
                            'form', 'retained_decoded_response',
                            'sdk_version', selected.sdk_version,
                            'sdk_commit', selected.sdk_commit,
                            'raw_sha256', selected.raw_sha256,
                            'ledger_sha256', selected.ledger_sha256,
                            'file', 'gbbq_' || selected.source_code || '.json',
                            'observed_from', selected.observed_from,
                            'observed_through', selected.observed_through,
                            'observation_scope', 'batch_window'
                        ) END,
                    'rows', coalesce((
                        SELECT json_agg(json_build_object(
                            'event_date', left(event->>'Time',10),
                            'Code', event->'Code',
                            'Time', event->'Time',
                            'Category', event->'Category',
                            'C1', event->'C1',
                            'C2', event->'C2',
                            'C3', event->'C3',
                            'C4', event->'C4',
                            'category_status', CASE WHEN event->>'Category'='1'
                                               THEN 'native_category_1'
                                               ELSE 'uninterpreted' END,
                            'first_announced_at', NULL,
                            'units', NULL
                        ) ORDER BY ord)
                        FROM json_array_elements(selected.raw_payload::json->'List')
                        WITH ORDINALITY AS item(event,ord)
                    ), '[]'::json)
                )::text
                FROM request LEFT JOIN selected ON true
            """).format(s=sql.Identifier(schema)),
            (security_id, cutoff, version, EVIDENCE_FAMILY),
        ).fetchone()
    return row[0]
