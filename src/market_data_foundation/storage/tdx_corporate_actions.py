"""Retained GetGbbq responses and commit-bound reads."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.historical.tdx_p0_source import encoded, verify_wire
from market_data_foundation.runtime.release_resources import release_root
from market_data_foundation.runtime.tdx_watchlist import V100_DRIVER_SDK_RELEASE
from market_data_foundation.storage import tdx_kline_visibility

EVIDENCE_FAMILY = "tdx-getgbbq"
_SDK_VERSION = "v0.0.87"
_SDK_COMMIT = "51c1ed51020fa43727300339dd92cbecf06a7d2e"
# The original v0.0.87 ledger identifies historical samples, not the universe.
_LEDGER_SHA256 = "d0ef9a2b0a57f75e0c9ea29d5f002acf36487b738576f8d0d6d94d354b0f542c"
_V100_VERSION, _V100_COMMIT = (
    V100_DRIVER_SDK_RELEASE.split()[1].split("+", 1)[0].split("@")
)
MARKETS = ("sz", "sh", "bj")
_NUMBERS = ("C1", "C2", "C3", "C4")
_NATIVE_FIELDS = {"Code", "Time", "Category", *_NUMBERS}
_SQL = (
    release_root()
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
    evidence: bytes

    @property
    def version_id(self):
        if self.sdk_version == _SDK_VERSION:
            return f"tdx-gbbq-v0087-{self.raw_sha256}"
        identity = encoded([self.security_id, self.raw_sha256, self.ledger_sha256])
        return "tdx-gbbq-v100-" + hashlib.sha256(identity).hexdigest()

    @property
    def event_count(self):
        return json.loads(self.raw_payload)["Count"]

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
        security_id == f"stock:{source_code}"
        and source_code[:2] in MARKETS
        and a_share(MARKETS.index(source_code[:2]), source_code[2:]),
        "tdx_gbbq_wrong_market_or_code",
    )
    document = json.loads(raw_payload, parse_float=Decimal)
    require(isinstance(document, dict), "tdx_gbbq_bad_response")
    events = document.get("List")
    require(
        type(document.get("Count")) is int
        and isinstance(events, list)
        and document["Count"] == len(events),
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
            and all(
                type(event[key]) is int
                or (isinstance(event[key], Decimal) and event[key].is_finite())
                for key in _NUMBERS
            ),
            "tdx_gbbq_bad_native_value",
        )
    return document["Count"]


def load_retained(source_directory, symbol):
    """Verify old decoded SDK bytes against their original batch ledger."""
    source_code = symbol.removeprefix("stock:")
    require(
        source_code[:2] in MARKETS
        and a_share(MARKETS.index(source_code[:2]), source_code[2:]),
        "tdx_gbbq_wrong_market_or_code",
    )
    directory = Path(source_directory)
    evidence = (directory / "ledger.json").read_bytes()
    original = (directory / f"gbbq_{source_code}.json").read_bytes()
    return _legacy_snapshot(symbol, source_code, original, evidence)


def _legacy_snapshot(symbol, source_code, original, evidence):
    ledger_sha256 = hashlib.sha256(evidence).hexdigest()
    require(ledger_sha256 == _LEDGER_SHA256, "tdx_gbbq_ledger_digest_mismatch")
    ledger = json.loads(evidence)
    require(
        ledger.get("version") == _SDK_VERSION and ledger.get("commit") == _SDK_COMMIT,
        "tdx_gbbq_wrong_sdk",
    )
    observed_from = ledger["started"]
    observed_through = ledger["completed"]
    require(
        _instant(observed_from) <= _instant(observed_through), "tdx_gbbq_clock_order"
    )
    cases = [
        case for case in ledger["cases"] if case.get("name") == f"gbbq_{source_code}"
    ]
    require(len(cases) == 1, "tdx_gbbq_case_not_identified")
    digest = hashlib.sha256(original).hexdigest()
    payload = original.decode("utf-8")
    count = _validate_payload(payload, symbol, source_code)
    case = cases[0]
    require(
        case.get("status") == "OK"
        and case.get("bytes") == len(original)
        and case.get("sha256") == digest
        and case.get("rows") == count,
        "tdx_gbbq_case_evidence_mismatch",
    )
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
        evidence,
    )


def source_snapshot(outcome, market, instrument):
    """Admit a single v1 response bound to its requested market and code."""
    evidence = encoded(outcome["row"])
    require(
        hashlib.sha256(evidence).hexdigest() == outcome["sha256"],
        "tdx_gbbq_response_digest_mismatch",
    )
    return _source_snapshot(market, instrument, evidence)


def _source_snapshot(market, instrument, evidence):
    require(
        type(market) is int
        and 0 <= market < len(MARKETS)
        and a_share(market, instrument),
        "tdx_gbbq_wrong_market_or_code",
    )
    row = json.loads(evidence)
    request = row["request"]
    require(
        row.get("classification") == "retained_raw"
        and row.get("sdk_release") == V100_DRIVER_SDK_RELEASE
        and request.get("operation") == "GetGbbq"
        and request.get("market") == market
        and request.get("code") == instrument
        and request.get("start") == request.get("count") == 0,
        "tdx_gbbq_response_binding",
    )
    verify_wire(row)
    source_code = MARKETS[market] + instrument
    symbol = f"stock:{source_code}"
    payload = row["source_projection_json"]
    _validate_payload(payload, symbol, source_code)
    require(
        json.loads(payload) == row["source_projection"], "tdx_gbbq_projection_drift"
    )
    observed_from, observed_through = row["requested_at"], row["received_at"]
    require(
        _instant(observed_from) <= _instant(observed_through) <= datetime.now(UTC),
        "tdx_gbbq_clock_order",
    )
    return RetainedSnapshot(
        symbol,
        source_code,
        hashlib.sha256(payload.encode()).hexdigest(),
        payload,
        _V100_VERSION,
        _V100_COMMIT,
        hashlib.sha256(evidence).hexdigest(),
        observed_from,
        observed_through,
        evidence,
    )


def publish_retained(connection, schema, snapshot):
    """Publish immutable retained bytes and keep the first durable COMMIT proof."""
    require(
        connection.info.transaction_status == TransactionStatus.IDLE,
        "tdx_gbbq_requires_idle_publication",
    )
    if snapshot.sdk_version == _SDK_VERSION:
        proved = _legacy_snapshot(
            snapshot.security_id,
            snapshot.source_code,
            snapshot.raw_payload.encode(),
            snapshot.evidence,
        )
    else:
        proved = _source_snapshot(
            MARKETS.index(snapshot.source_code[:2]),
            snapshot.source_code[2:],
            snapshot.evidence,
        )
    require(proved == snapshot, "tdx_gbbq_snapshot_evidence_mismatch")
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
                           greatest(snapshot.logical_registered_at,proof.at)
                               AS visible_at
                    FROM request
                    JOIN {s}.tdx_corporate_action_snapshots snapshot
                      ON snapshot.security_id=request.security_id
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
                    'coverage', CASE
                        WHEN selected.version_id IS NULL THEN 'not_retained'
                        WHEN selected.sdk_version <> 'v1.0.0' THEN 'retained_sample'
                        WHEN selected.raw_payload::json->>'Count' = '0'
                            THEN 'source_no_events'
                        ELSE 'source_events'
                    END,
                    'provider_requests', 0,
                    'visible_at', selected.visible_at,
                    'committed_at', selected.committed_at,
                    'source', CASE WHEN selected.version_id IS NOT NULL
                        THEN json_build_object(
                            'operation', 'GetGbbq',
                            'form', CASE WHEN selected.sdk_version='v1.0.0'
                                         THEN 'retained_wire_projection'
                                         ELSE 'retained_decoded_response' END,
                            'sdk_version', selected.sdk_version,
                            'sdk_commit', selected.sdk_commit,
                            'raw_sha256', selected.raw_sha256,
                            'ledger_sha256', selected.ledger_sha256,
                            'file', CASE WHEN selected.sdk_version <> 'v1.0.0'
                                         THEN 'gbbq_' || selected.source_code || '.json'
                                         END,
                            'observed_from', selected.observed_from,
                            'observed_through', selected.observed_through,
                            'observation_scope', CASE WHEN selected.sdk_version='v1.0.0'
                                                      THEN 'request_window'
                                                      ELSE 'batch_window' END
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
