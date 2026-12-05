"""Offline public-reader and native Type5 contracts; all data is synthetic."""

import copy
import json
import os
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from market_data_foundation.canonical.codec import dumps
from market_data_foundation.canonical.model import (
    ContractError,
    Decision,
    Key,
    Kind,
    Publication,
    PublicationRequest,
    Scope,
    digest,
)
from market_data_foundation.historical import lineage_market_board_weekly as lineage
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    postgres_receipt_time,
)
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli

CODE, ID = "889991", "tdx:board:sh:889991"
STATISTICS = "tdx:board:sh:889990"
JOB = "11111111-2222-3333-4444-555555555555"
OTHER_JOB = "11111111-2222-3333-4444-666666666666"
VERSION = "tdx-live-sector-weekly-" + JOB
NEWER = "tdx-live-sector-weekly-" + OTHER_JOB
WEEK = date(2043, 5, 4)
WEEK -= timedelta(days=WEEK.weekday())
DAY = WEEK + timedelta(days=4)
AVAILABLE = datetime.combine(DAY + timedelta(days=2), time(8, 2, 3, 123456), UTC)
RECEIVED_RAW = f"{DAY + timedelta(days=2)}T07:59:01.123456789Z"
TICK = timedelta(microseconds=1)
SCHEMA = "mdf_p3_canonical_kernel_r1_board_weekly_fixture"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("weekly lineage must not use external I/O")

    for name in ("connect", "garage_reader"):
        monkeypatch.setattr(cli, name, forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)


def delta(value):
    absolute = abs(value)
    result = bytearray([(absolute & 63) | (64 if value < 0 else 0)])
    absolute >>= 6
    while absolute:
        result[-1] |= 128
        result.append(absolute & 127)
        absolute >>= 7
    return bytes(result)


def receipt(*, compressed=True, setup=True):
    sent = request_wire(
        SimpleNamespace(operation="GetIndex", market=1, code=CODE, start=0, count=91), 0
    )
    sent = sent[:20] + struct.pack("<H", 5) + sent[22:]
    body, rows, records, previous = bytearray(struct.pack("<H", 91)), [], [], 0
    for i in range(91):
        day = DAY - timedelta(weeks=90 - i)
        opening = 100000 + i
        record = (
            struct.pack("<I", int(day.strftime("%Y%m%d")))
            + delta(opening - previous)
            + delta(10)
            + delta(20)
            + delta(-5)
            + struct.pack("<ffHH", 321, 456, 12, 7)
        )
        records.append(record)
        body.extend(record)
        rows.append(
            dict(
                Time=f"{day}T15:00:00+08:00",
                Open=opening,
                Close=opening + 10,
                High=opening + 20,
                Low=opening - 5,
                Volume=32100,
                Amount=456000,
                Last=previous,
                UpCount=12,
                DownCount=7,
            )
        )
        previous = opening + 10
    payload = zlib.compress(body) if compressed else body
    header = bytearray(16)
    header[:4], header[5:9], header[10:12] = (
        bytes.fromhex("b1cb7400"),
        sent[1:5],
        sent[10:12],
    )
    struct.pack_into("<HH", header, 12, len(payload), len(body))
    response = bytes(header) + payload
    if setup:
        response = (
            bytes.fromhex("b1cb7400") + bytes(6) + b"\x0d\0" + bytes(4) + response
        )
    return dict(
        success=True,
        peer="synthetic-peer:7709",
        operation="GetIndex",
        market=1,
        code="sh" + CODE,
        period=5,
        start=0,
        count=91,
        request_wire_writes=1,
        requested_at=RECEIVED_RAW.replace("01.123456789", "00.123456789"),
        received_at=RECEIVED_RAW,
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=dict(Count=91, List=rows),
    ), records


def publication(version, at, decision="publish", *, usable=None, effective=None):
    return dict(
        identity=version + "-" + decision,
        version_identity=version,
        decision=decision,
        decision_at=at,
        usable_at=usable or at,
        effective_at=effective,
    )


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def execute(self, statement, params=None):
        query = statement if isinstance(statement, str) else statement.as_string()
        conn = self.conn
        conn.queries.append((query, params))
        if 'FROM "mdf_sector".members_at' in query and "WITH RECURSIVE" not in query:
            if "WHERE sector_id=" in query:
                rows = [dict(present=1)] if params["sector_id"] == STATISTICS else []
            else:
                rows = [dict(version_id="synthetic-directory")]
        elif 'SELECT version_identity FROM "mdf_sector".weekly_at' in query:
            if conn.selection_error:
                raise conn.selection_error
            candidates = [
                v
                for v, at in conn.times.items()
                if at <= params["cutoff"] and params["fixed"] in (None, v)
            ]
            candidates.sort(key=lambda v: (conn.times[v], v), reverse=True)
            rows = [dict(version_identity=v) for v in candidates[:1]]
        elif "WITH RECURSIVE" in query:
            assert '"mdf_sector".weekly_at' in query
            assert "weekly_bar" not in query
            assert params["period"] == "1w" and params["day"] is None
            assert params["start"] == params["end"] and params["limit"] == 2
            if conn.public_error and conn.public_error_version in (
                None,
                params["version"],
            ):
                raise conn.public_error
            row = conn.rows.get(params["version"])
            items = (
                [copy.deepcopy(row)]
                if row
                and row["sector_id"] == params["sector_id"]
                and row["week_start"]
                == params["start"] - timedelta(days=params["start"].weekday())
                else []
            )
            conn.business_read = True
            rows = [dict(total=len(items), rows=items)]
        else:
            assert conn.business_read and conn.depth >= 2
            if conn.metadata_error:
                raise conn.metadata_error
            if "pg_catalog.pg_proc" in query:
                assert params == (lineage._SIGNATURE,)
                rows = conn.bindings
            elif "CROSS JOIN LATERAL" in query:
                if conn.visible_error:
                    raise conn.visible_error
                assert "a.decision IN ('publish','restore')" in query
                candidates = [
                    v
                    for v, at in conn.times.items()
                    if at <= params["cutoff"]
                    and conn.state(v, params["cutoff"])
                    and conn.state(v, params["cutoff"])["decision"]
                    in {"publish", "restore"}
                ]
                candidates.sort(key=lambda v: (conn.times[v], v), reverse=True)
                rows = [dict(version_identity=v) for v in candidates[:1]]
            elif "SELECT 1 FROM" in query:
                rows = [dict(present=1)] if conn.decisions[params["version"]] else []
            elif ".publications" in query:
                assert "decision_at<=%(cutoff)s" in query
                assert "effective_at" in query and "usable_at" in query
                state = conn.state(params["version"], params["cutoff"])
                rows = [state] if state else []
            elif "SELECT p.publication_id" in query:
                rows = [
                    dict(
                        publication_id=d["identity"],
                        decision_at=d["decision_at"],
                        usable_at=d["usable_at"],
                    )
                    for d in conn.decisions[params["version"]]
                    if d["decision"] == "publish"
                    and d["usable_at"] == params["available"]
                ][:1]
            elif "SELECT b.*" in query:
                assert params["ordinal"] == conn.rows[params["version"]]["ordinal"]
                rows = [copy.deepcopy(conn.details[params["version"]])]
            elif "SELECT b.version_identity,b.ordinal" in query:
                for condition in (
                    "b.market=1",
                    "b.instrument=%(code)s",
                    "b.source_native_day=%(source_day)s",
                    "b.extra::jsonb=%(extra)s::jsonb",
                    "p.usable_at=%(first)s",
                    "b.is_final IS NOT DISTINCT FROM %(is_final)s",
                    "b.categories=%(categories)s",
                ):
                    assert condition in query
                assert (
                    params["code"] == CODE
                    and params["source_day"]
                    == conn.details[VERSION]["source_native_day"]
                )
                rows = copy.deepcopy(conn.sources)
            else:
                raise AssertionError(query)
        self.rows = rows
        return self

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Fixture:
    """Run the actual public Python adapter with synthetic SQL result contracts.

    This does not emulate PostgreSQL execution or claim an installed SQL check.
    """

    def __init__(self, root, **options):
        self.capture, self.records = receipt(**options)
        self.path = (
            root / "jobs" / "sector-weekly" / JOB / f"sh{CODE}-0-main" / "capture.jsonl"
        )
        self.path.parent.mkdir(parents=True)
        self.times = {VERSION: AVAILABLE, NEWER: AVAILABLE + timedelta(days=1)}
        self.decisions = {v: [publication(v, at)] for v, at in self.times.items()}
        self.queries, self.depth, self.rollbacks, self.business_read = [], 0, 0, False
        self.bindings = [dict(prosrc=f'SELECT b.* FROM "{SCHEMA}".weekly_facts_at() b')]
        self.metadata_error = self.selection_error = self.public_error = None
        self.visible_error = self.public_error_version = None
        self.extra = dict(
            raw_sha256="",
            received_at=RECEIVED_RAW,
            source_request_offset=0,
            source_count=91,
            observed_at=f"{DAY}T03:30:00Z",
            observation_day=str(DAY),
            phase="morning",
            bar_state="closed",
            is_complete=True,
            source_event_time=None,
            source="synthetic published observation",
        )
        row = dict(
            version_identity=VERSION,
            ordinal=50,
            sector_id=ID,
            quote_code="sh" + CODE,
            categories=["industry"],
            trading_day=DAY,
            week_start=WEEK,
            week_end=DAY,
            source_native_day=DAY,
            received_at=postgres_receipt_time(RECEIVED_RAW),
            received_at_raw=RECEIVED_RAW,
            is_final=True,
            snapshot_available_at=AVAILABLE,
            first_available_at=AVAILABLE,
            raw_sha256="",
            content_digest="1" * 64,
            native_price_unit="0.001 index point",
            native_volume_unit="lot",
            native_amount_unit="0.001 CNY",
            **{
                k + "_native": self.capture["source_projection"]["List"][90][k.title()]
                for k in lineage.VALUES
            },
        )
        self.rows = {
            VERSION: row,
            NEWER: dict(
                row,
                version_identity=NEWER,
                ordinal=70,
                snapshot_available_at=self.times[NEWER],
                content_digest="2" * 64,
            ),
        }
        self.provenance = dict(
            artifact=str(self.path.parent.parent),
            peer=self.capture["peer"],
            driver_sha256="3" * 64,
            requests=[],
        )
        self.details = {
            v: dict(
                row,
                family="sector",
                market=1,
                instrument=CODE,
                **{k: row[k + "_native"] for k in lineage.VALUES},
                extra=copy.deepcopy(self.extra),
                stored_content_digest=row["content_digest"],
                provenance=self.provenance,
            )
            for v, row in self.rows.items()
        }
        self.sources = [
            dict(
                version_identity=VERSION,
                ordinal=50,
                publication_id=VERSION + "-publish",
                usable_at=AVAILABLE,
                content_digest="1" * 64,
                stored_content_digest="1" * 64,
                provenance=self.provenance,
                originals={},
            )
        ]
        self.write()

    def write(self, *, sync=True, duplicates=False, raw=None):
        if sync:
            sha = digest(lineage._encoded(self.capture))
            for row in self.rows.values():
                row["raw_sha256"] = sha
                row["received_at_raw"] = self.capture["received_at"]
                row["received_at"] = postgres_receipt_time(self.capture["received_at"])
            for detail in self.details.values():
                detail["received_at"] = postgres_receipt_time(
                    self.capture["received_at"]
                )
                detail["extra"].update(
                    raw_sha256=sha, received_at=self.capture["received_at"]
                )
            self.provenance["requests"] = [
                {k: self.capture[k] for k in lineage.REQUEST_FIELDS}
            ]
        chunk = json.dumps(self.capture, ensure_ascii=False).encode()
        if raw is None:
            raw = b'{"operation":"connect","success":true}\r\n' + chunk + b"\r\n"
            if duplicates:
                raw += chunk + b"\n"
        self.path.write_bytes(raw)
        self.path.with_name("complete.json").write_text(
            json.dumps(
                dict(
                    mode="board-week-scope",
                    arguments=["0", "91", "sh" + CODE],
                    driver=self.provenance["driver_sha256"],
                    raw_sha256=digest(raw),
                )
            )
        )

    def state(self, version, cutoff):
        rows = [
            copy.deepcopy(d)
            for d in self.decisions[version]
            if d["decision_at"] <= cutoff
            and d["usable_at"] <= cutoff
            and (d["effective_at"] is None or d["effective_at"] <= cutoff)
        ]
        row = (
            max(rows, key=lambda d: (d["decision_at"], d["identity"])) if rows else None
        )
        if row:
            request = PublicationRequest(
                identity=row.get("payload_identity", row["identity"]),
                occurrence="synthetic",
                version=Key(Kind.VERSION, row.get("payload_version", version)),
                rule_revision="synthetic-r1",
                decision=Decision(row["decision"]),
                scope=Scope(),
                evidence=(),
                claimed_grades=frozenset(),
                reason="synthetic",
                effective_at=row["effective_at"],
            )
            row["publication_payload"] = dumps(
                Publication(request, row["decision_at"], row["usable_at"])
            )
        return row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    @contextmanager
    def transaction(self):
        self.depth += 1
        try:
            yield
        except BaseException:
            self.rollbacks += 1
            raise
        finally:
            self.depth -= 1

    def cursor(self, **options):
        return Cursor(self)

    def execute(self, query, params=None):
        assert query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        self.queries.append((query, params))


def argv(
    root=None, *, cutoff=AVAILABLE, revision=VERSION, code=CODE, day=DAY, verify=True
):
    return [
        "--as-of",
        cutoff.isoformat(),
        *(["--verify-originals"] if verify else []),
        *(["--archive-root", str(root)] if root else []),
        "board-record",
        "weekly",
        code,
        str(day),
        *(["--revision", revision] if revision else []),
    ]


def lookup(conn, root, **options):
    with conn.transaction():
        return cli.lookup(conn, cli.parser().parse_args(argv(root, **options)))


@pytest.mark.parametrize("compressed,setup", [(False, False), (True, True)])
def test_exact_native_receipt_and_byte_locations(tmp_path, compressed, setup):
    conn = Fixture(tmp_path, compressed=compressed, setup=setup)
    fact = lookup(conn, tmp_path)
    result = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert result["state"] == "found" and result["evidence_gaps"] == []
    assert result["key"] == dict(code=ID, week_start=WEEK)
    assert result["business_row"]["volume_native"] == 32100
    assert result["business_row"]["source_native_day"] == DAY
    assert result["business_row"]["is_final"] is True
    assert result["observed_at"] != result["received_at"]
    assert result["source_event_time"] is None
    assert result["source_revision"] == VERSION and result["source_ordinal"] == 50
    assert result["provider_requests"] == 0 and result["local_only"] is True
    original = result["originals"][0]
    assert original["verification"] == "verified"
    assert original["role"] == "tdx_board_weekly_response"
    selector = original["selector"]
    assert selector["line_number"] == 2 and selector["native_row_index"] == 90
    assert selector["json_pointer"] == "/source_projection/List/90"
    assert selector["native_record_sha256"] == digest(conn.records[90])
    raw = conn.path.read_bytes()
    start, end = selector["receipt_file_byte_range"]
    assert raw[start:end].endswith(b"\r\n")
    start, end = selector["receipt_json_byte_range"]
    assert digest(raw[start:end]) == selector["receipt_sha256"]
    assert selector["receipt_sha256"] != selector["persisted_receipt_sha256"]
    assert (
        original["sha256"] == digest(raw) != fact["snapshot_summary"]["content_digest"]
    )
    wire = selector["wire"]["response_wire"]
    start, end = wire["file_byte_range"]
    response = b64decode(raw[start:end])
    start, end = wire["frame_byte_range"]
    frame = response[start:end]
    body = zlib.decompress(frame[16:]) if compressed else frame[16:]
    start, end = wire["decoded_body_byte_range"]
    assert body[start:end] == conn.records[90]


@pytest.mark.parametrize("pin", [None, VERSION])
def test_inclusive_publication_and_microsecond_before(tmp_path, pin):
    conn = Fixture(tmp_path)
    assert lookup(conn, tmp_path, cutoff=AVAILABLE - TICK, revision=pin) is None
    for date_in_week in (WEEK, WEEK + timedelta(days=2), DAY, DAY + timedelta(days=2)):
        fact = lookup(conn, tmp_path, revision=pin, day=date_in_week)
        assert (
            fact["available_at"] == AVAILABLE
            and fact["business_row"]["week_end"] == DAY
        )
    assert lookup(conn, tmp_path, revision=pin, day=WEEK - timedelta(days=1)) is None


def test_latest_snapshot_carried_source_and_no_unpublished_or_missing_row_fallback(
    tmp_path,
):
    conn = Fixture(tmp_path)
    assert lookup(conn, tmp_path, revision=None)["revision"] == VERSION
    fact = lookup(conn, tmp_path, revision=None, cutoff=conn.times[NEWER])
    assert fact["revision"] == NEWER and fact["source_revision"] == VERSION
    assert fact["source_ordinal"] == 50 and fact["business_row"]["ordinal"] == 70
    assert fact["publication_id"] == VERSION + "-publish"
    assert fact["publication"] == fact["source_publication"]
    assert fact["publication"]["usable_at"] == fact["available_at"]
    assert fact["selected_publication"]["identity"] == NEWER + "-publish"
    assert fact["selected_publication"]["usable_at"] == fact["version_available_at"]
    assert (
        fact["available_at"] == AVAILABLE
        and fact["version_available_at"] == conn.times[NEWER]
    )
    assert fact["originals"][0]["locator"] == str(conn.path)
    del conn.rows[NEWER]
    assert lookup(conn, tmp_path, revision=None, cutoff=conn.times[NEWER]) is None
    assert lookup(conn, tmp_path, revision=NEWER) is None


def test_withdrawal_restore_and_default_latest_visible(tmp_path):
    conn = Fixture(tmp_path)
    withdrawn = conn.times[NEWER] + TICK
    restored = withdrawn + TICK
    conn.decisions[NEWER] += [
        publication(NEWER, withdrawn, "withdraw"),
        publication(NEWER, restored, "restore"),
    ]
    assert lookup(conn, tmp_path, revision=NEWER, cutoff=withdrawn) is None
    assert (
        lookup(conn, tmp_path, revision=None, cutoff=withdrawn)["revision"] == VERSION
    )
    fact = lookup(conn, tmp_path, revision=NEWER, cutoff=restored)
    assert fact["publication_state"]["decision"] == "restore"
    assert fact["selected_publication"]["identity"] == NEWER + "-publish"
    assert fact["publication"]["identity"] == VERSION + "-publish"
    assert fact["available_at"] == AVAILABLE and fact["evidence_gaps"] == []
    assert lookup(conn, tmp_path, revision=None, cutoff=restored)["revision"] == NEWER


def test_missing_row_in_withdrawn_latest_reads_active_snapshot(tmp_path):
    conn = Fixture(tmp_path)
    del conn.rows[NEWER]
    before = conn.times[NEWER]
    withdrawn = before + TICK
    restored = withdrawn + TICK
    conn.decisions[NEWER] += [
        publication(NEWER, withdrawn, "withdraw"),
        publication(NEWER, restored, "restore"),
    ]

    assert lookup(conn, tmp_path, revision=None, cutoff=before) is None
    assert lookup(conn, tmp_path, revision=NEWER, cutoff=withdrawn) is None
    fact = lookup(conn, tmp_path, revision=None, cutoff=withdrawn)
    assert fact["revision"] == VERSION and fact["evidence_gaps"] == []
    assert lookup(conn, tmp_path, revision=None, cutoff=restored) is None


@pytest.mark.parametrize("field", ["usable_at", "effective_at"])
def test_decision_gates_use_all_publication_clocks(tmp_path, field):
    conn = Fixture(tmp_path)
    at = AVAILABLE + TICK
    decision = publication(VERSION, at, "withdraw")
    decision[field] = at + TICK
    conn.decisions[VERSION].append(decision)
    assert lookup(conn, tmp_path, cutoff=at)["revision"] == VERSION
    assert lookup(conn, tmp_path, cutoff=at + TICK) is None


@pytest.mark.parametrize("field", ["decision_at", "usable_at", "effective_at"])
def test_initial_decision_must_cross_every_clock(tmp_path, field):
    conn = Fixture(tmp_path)
    conn.decisions[VERSION][0][field] = AVAILABLE + TICK
    assert lookup(conn, tmp_path, revision=VERSION) is None
    assert lookup(conn, tmp_path, revision=None) is None


@pytest.mark.parametrize("code", [CODE, "sh" + CODE, ID])
def test_exact_identity_and_statistical_refusal(tmp_path, code):
    conn = Fixture(tmp_path)
    assert lookup(conn, tmp_path, code=code)["key"]["code"] == ID
    assert lookup(conn, tmp_path, code=STATISTICS[-6:]) is None
    args = cli.parser().parse_args(argv(tmp_path) + ["--sector-id", STATISTICS])
    with pytest.raises(ContractError, match="identity_conflict"):
        cli.lookup(conn, args)
    for bad in (
        "合成简称",
        "sz" + CODE,
        "tdx:board:sz:" + CODE,
        "tdx:statistics:tdx:" + CODE,
        "tdx:industry:tdxhy.tdx:" + CODE,
    ):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(argv(tmp_path, code=bad))


def test_metadata_only_never_probes_archive(tmp_path, monkeypatch):
    conn = Fixture(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("metadata-only lookup must not touch archives")

    monkeypatch.setattr(lineage, "bounded_archive_bytes", forbidden)
    monkeypatch.setattr(Path, "stat", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "resolve", forbidden)
    fact = lookup(conn, None, verify=False)
    original = fact["originals"][0]
    assert original["locator"] == str(conn.path) and original["sha256"] is None
    assert original["record_binding"] == "not_checked" and fact["evidence_gaps"] == []
    assert evidence_report(fact)["originals"][0]["verification"] == "not_checked"


@pytest.mark.parametrize(
    "problem",
    [
        "unadmitted",
        "missing",
        "capture_missing",
        "directory",
        "fifo",
        "symlink",
        "budget",
    ],
)
def test_archive_admission_and_budgets_preserve_fact(tmp_path, problem):
    conn = Fixture(tmp_path)
    roots = tmp_path
    if problem == "unadmitted":
        roots = tmp_path / "not-admitted"
    elif problem in {"missing", "directory", "fifo"}:
        checkpoint = conn.path.with_name("complete.json")
        checkpoint.unlink()
        if problem == "directory":
            checkpoint.mkdir()
        if problem == "fifo":
            os.mkfifo(checkpoint)
    elif problem == "capture_missing":
        conn.path.unlink()
    elif problem == "symlink":
        conn.path.with_name("complete.json").unlink()
        conn.path.with_name("complete.json").symlink_to(
            "/unadmitted/synthetic-checkpoint"
        )
    elif problem == "budget":
        with conn.path.with_name("complete.json").open("wb") as stream:
            stream.truncate(64 * 1024 + 1)
    fact = lookup(conn, roots)
    assert fact["business_row"]["close_native"] == 100100
    assert fact["evidence_gaps"] and fact["originals"][0]["record_binding"] != "matched"
    assert (
        evidence_report(fact, verify=True, local_roots=[roots])["originals"][0][
            "verification"
        ]
        != "verified"
    )


@pytest.mark.parametrize(
    "problem",
    [
        "code",
        "market",
        "operation",
        "period",
        "start",
        "count",
        "success",
        "writes",
        "requested",
        "received",
        "peer",
        "wire_code",
        "wire_period",
        "reply_id",
        "projection",
        "native_day",
        "duplicate_week",
        "duplicate_capture",
        "file_digest",
        "checkpoint",
        "driver",
    ],
)
def test_receipt_and_wire_conflicts_cannot_verify(tmp_path, problem):
    conn = Fixture(tmp_path)
    capture = conn.capture
    if problem == "code":
        capture["code"] = "sh889992"
    elif problem == "market":
        capture["market"] = 0
    elif problem == "operation":
        capture["operation"] = "GetKline"
    elif problem == "period":
        capture["period"] = 9
    elif problem == "start":
        capture["start"] = 1
    elif problem == "count":
        capture["count"] = 90
    elif problem == "success":
        capture["success"] = False
    elif problem == "writes":
        capture["request_wire_writes"] = 2
    elif problem == "requested":
        capture["requested_at"] = capture["received_at"].replace("789Z", "790Z")
    elif problem == "received":
        capture["received_at"] = AVAILABLE.isoformat().replace("123456", "123456001")
    elif problem == "peer":
        capture["peer"] = "another-synthetic-peer:7709"
    elif problem.startswith("wire_"):
        sent = bytearray(b64decode(capture["request_wire"]))
        if problem == "wire_code":
            sent[14:20] = b"889992"
        else:
            struct.pack_into("<H", sent, 20, 9)
        capture["request_wire"] = b64encode(sent).decode()
    elif problem == "reply_id":
        response = bytearray(b64decode(capture["response_wire"]))
        response[16 + 5] ^= 1
        capture["response_wire"] = b64encode(response).decode()
    elif problem == "projection":
        capture["source_projection"]["List"][90]["Close"] += 1
    elif problem in {"native_day", "duplicate_week"}:
        index = 90 if problem == "native_day" else 89
        day = DAY - timedelta(days=1)
        response = b64decode(capture["response_wire"])
        frame = response[16:]
        body = bytearray(zlib.decompress(frame[16:]))
        offset = 2 + sum(map(len, conn.records[:index]))
        struct.pack_into("<I", body, offset, int(day.strftime("%Y%m%d")))
        payload = zlib.compress(body)
        frame = frame[:12] + struct.pack("<HH", len(payload), len(body)) + payload
        capture["response_wire"] = b64encode(response[:16] + frame).decode()
        capture["source_projection"]["List"][index]["Time"] = f"{day}T15:00:00+08:00"
    conn.write(duplicates=problem == "duplicate_capture")
    if problem in {"file_digest", "checkpoint", "driver"}:
        path = conn.path.with_name("complete.json")
        complete = json.loads(path.read_bytes())
        if problem == "file_digest":
            complete["raw_sha256"] = "0" * 64
        elif problem == "checkpoint":
            complete["mode"] = "etf-week-scope"
        else:
            complete["driver"] = "0" * 64
        path.write_text(json.dumps(complete))
    fact = lookup(conn, tmp_path)
    assert fact["business_row"]["close_native"] == 100100
    assert fact["evidence_gaps"] and (
        not fact["originals"] or fact["originals"][0]["record_binding"] != "matched"
    )
    result = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert (
        not result["originals"] or result["originals"][0]["verification"] != "verified"
    )


def test_full_precision_persisted_clocks_cannot_be_replaced_by_same_microsecond(
    tmp_path,
):
    conn = Fixture(tmp_path)
    request = copy.deepcopy(conn.provenance["requests"])
    conn.capture["received_at"] = RECEIVED_RAW.replace("789Z", "790Z")
    conn.write()
    assert conn.rows[VERSION]["received_at"] == postgres_receipt_time(RECEIVED_RAW)
    conn.provenance["requests"] = request
    fact = lookup(conn, tmp_path)
    assert fact["evidence_gaps"] == [
        "board_weekly_request_metadata_missing_or_ambiguous"
    ]


@pytest.mark.parametrize(
    "hour,final,phase",
    [(1, False, "morning"), (9, True, "evening"), (1, None, "unknown")],
)
def test_native_date_label_does_not_invent_phase_or_business_observation(
    tmp_path, hour, final, phase
):
    conn = Fixture(tmp_path)
    received = f"{DAY}T{hour:02}:01:00.123456789Z"
    conn.capture.update(
        requested_at=received.replace(":01:", ":00:"), received_at=received
    )
    conn.write()
    for row in conn.rows.values():
        row["is_final"] = final
    for detail in conn.details.values():
        detail["is_final"] = final
        detail["extra"].update(
            is_complete=final, phase=phase, observed_at=f"{DAY}T00:30:00Z"
        )
    fact = lookup(conn, tmp_path, day=WEEK)
    assert fact["evidence_gaps"] == []
    assert fact["business_row"]["is_final"] is final
    assert fact["published_observation"]["phase"] == phase
    assert fact["observed_at"] == f"{DAY}T00:30:00Z"
    assert (
        fact["requested_date"] == WEEK
        and fact["business_row"]["source_native_day"] == DAY
    )
    assert fact["source_event_time"] is None


@pytest.mark.parametrize(
    "problem",
    [
        "permission",
        "binding",
        "detail",
        "source",
        "source_clock",
        "source_digest",
        "artifact",
        "locator",
        "request",
        "request_clock",
        "request_digest",
    ],
)
def test_metadata_conflicts_preserve_public_fact_and_savepoint(tmp_path, problem):
    conn = Fixture(tmp_path)
    if problem == "permission":
        conn.metadata_error = psycopg.errors.InsufficientPrivilege(
            "sensitive synthetic detail"
        )
    elif problem == "binding":
        conn.bindings = [dict(prosrc="SELECT 1")]
    elif problem == "detail":
        conn.details[VERSION]["close"] += 1
    elif problem == "source":
        conn.sources.append(copy.deepcopy(conn.sources[0]))
    elif problem == "source_clock":
        conn.sources[0]["usable_at"] += TICK
    elif problem == "source_digest":
        conn.sources[0]["stored_content_digest"] = "0" * 64
    elif problem == "artifact":
        conn.provenance["artifact"] = str(conn.path.parent.parent.with_name(OTHER_JOB))
    elif problem == "locator":
        conn.sources[0]["originals"] = {
            str(conn.path.with_name("wrong.jsonl")): "0" * 64
        }
    elif problem == "request":
        conn.provenance["requests"][0]["operation"] = "GetKline"
    elif problem == "request_clock":
        conn.provenance["requests"][0]["requested_at"] = RECEIVED_RAW
    elif problem == "request_digest":
        conn.provenance["requests"][0]["raw_sha256"] = "0" * 64
    fact = lookup(conn, tmp_path)
    assert fact["business_row"]["sector_id"] == ID and fact["evidence_gaps"]
    assert "sensitive synthetic detail" not in json.dumps(fact, default=str)
    if problem == "permission":
        assert fact["evidence_diagnostics"] == [
            dict(exception_class="InsufficientPrivilege", sqlstate="42501")
        ]
        assert conn.rollbacks == 1


def test_public_failures_are_not_not_available(tmp_path):
    conn = Fixture(tmp_path)
    conn.selection_error = psycopg.errors.InsufficientPrivilege("synthetic")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        lookup(conn, tmp_path)
    conn.selection_error = None
    conn.public_error = psycopg.errors.UndefinedFunction("synthetic")
    with pytest.raises(psycopg.errors.UndefinedFunction):
        lookup(conn, tmp_path)


@pytest.mark.parametrize("stage", ["visibility", "public_row"])
def test_failed_reselection_cannot_return_a_known_withdrawn_fact(tmp_path, stage):
    conn = Fixture(tmp_path)
    at = conn.times[NEWER] + TICK
    conn.decisions[NEWER].append(publication(NEWER, at, "withdraw"))
    if stage == "visibility":
        conn.visible_error = psycopg.errors.InsufficientPrivilege("synthetic")
    else:
        conn.public_error_version = VERSION
        conn.public_error = psycopg.errors.InsufficientPrivilege("synthetic")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        lookup(conn, tmp_path, revision=None, cutoff=at)
    # A fixed withdrawn version needs no fallback query or archive access.
    assert lookup(conn, tmp_path, revision=NEWER, cutoff=at) is None


@pytest.mark.parametrize("field", ["payload_version", "payload_identity"])
def test_canonical_publication_identity_must_match_its_projection(tmp_path, field):
    conn = Fixture(tmp_path)
    conn.decisions[VERSION][0][field] = "synthetic-wrong-identity"
    fact = lookup(conn, tmp_path)
    assert fact["business_row"]["sector_id"] == ID
    assert fact["evidence_gaps"] == ["board_weekly_publication_identity_mismatch"]


def test_missing_native_date_and_unqualified_units_preserve_published_values(tmp_path):
    conn = Fixture(tmp_path)
    conn.rows[VERSION]["source_native_day"] = None
    fact = lookup(conn, tmp_path)
    assert fact["business_row"]["source_native_day"] is None
    assert fact["evidence_gaps"] == ["board_weekly_native_week_metadata_invalid"]
    conn.rows[VERSION]["source_native_day"] = DAY
    conn.rows[VERSION]["native_volume_unit"] = "UNVERIFIED"
    fact = lookup(conn, tmp_path)
    assert fact["business_row"]["volume_native"] == 32100
    assert fact["evidence_gaps"] == ["board_weekly_native_units_mismatch"]


def test_metadata_mode_checks_request_without_archive_access(tmp_path, monkeypatch):
    conn = Fixture(tmp_path)
    conn.provenance["requests"][0]["operation"] = "GetKline"

    def forbidden(*args, **kwargs):
        pytest.fail("metadata mode cannot open the archive")

    monkeypatch.setattr(lineage, "bounded_archive_bytes", forbidden)
    fact = lookup(conn, None, verify=False)
    assert fact["business_row"]["sector_id"] == ID
    assert fact["evidence_gaps"] == ["board_weekly_request_identity"]
    assert fact["originals"][0]["locator"] == str(conn.path)


def test_only_one_exact_capture_is_read_and_public_reverification_is_bounded(
    tmp_path, monkeypatch
):
    conn = Fixture(tmp_path)
    reads = []
    original_read = lineage.bounded_archive_bytes

    def read(locator, roots, maximum):
        reads.append((locator, maximum))
        return original_read(locator, roots, maximum)

    def forbidden(*args, **kwargs):
        pytest.fail("lineage cannot scan archives")

    monkeypatch.setattr(lineage, "bounded_archive_bytes", read)
    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, forbidden)
    fact = lookup(conn, tmp_path)
    assert reads == [
        (str(conn.path.with_name("complete.json")), 64 * 1024),
        (str(conn.path), lineage._BUDGET),
    ]
    with conn.path.open("wb") as stream:
        stream.truncate(lineage._BUDGET + 1)
    result = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert result["originals"][0]["verification"] == "original_budget_exceeded"
    assert result["originals"][0]["verified_bytes"] is None


def test_persisted_file_digest_and_locator_have_independent_meaning(tmp_path):
    conn = Fixture(tmp_path)
    sha = digest(conn.path.read_bytes())
    conn.sources[0]["originals"] = {str(conn.path): sha}
    fact = lookup(conn, None, verify=False)
    assert fact["originals"][0]["sha256"] == sha
    fact = lookup(conn, tmp_path)
    assert fact["originals"][0]["record_binding"] == "matched"
    conn.sources[0]["originals"][str(conn.path)] = "0" * 64
    fact = lookup(conn, tmp_path)
    assert fact["evidence_gaps"] == ["board_weekly_checkpoint_digest_mismatch"]


@pytest.mark.parametrize("problem", ["events", "duplicate_json", "capture_budget"])
def test_capture_format_and_work_budgets(tmp_path, problem):
    conn = Fixture(tmp_path)
    if problem == "events":
        conn.write(raw=b'{"operation":"connect"}\n' * 513 + conn.path.read_bytes())
    elif problem == "duplicate_json":
        conn.write(
            raw=conn.path.read_bytes().replace(
                b'"success": true', b'"success": true, "success": true'
            )
        )
    else:
        with conn.path.open("wb") as stream:
            stream.truncate(lineage._BUDGET + 1)
    fact = lookup(conn, tmp_path)
    assert fact["business_row"]["sector_id"] == ID and fact["evidence_gaps"]
    assert fact["originals"][0]["record_binding"] != "matched"


def test_published_partial_week_uses_native_date_and_week_end_separately(tmp_path):
    conn = Fixture(tmp_path, compressed=False, setup=False)
    source_day = WEEK + timedelta(days=2)
    response = bytearray(b64decode(conn.capture["response_wire"]))
    offset = 16 + 2 + sum(map(len, conn.records[:90]))
    struct.pack_into("<I", response, offset, int(source_day.strftime("%Y%m%d")))
    conn.capture["response_wire"] = b64encode(response).decode()
    conn.capture["source_projection"]["List"][90]["Time"] = (
        f"{source_day}T15:00:00+08:00"
    )
    conn.capture.update(
        requested_at=f"{source_day}T01:00:00Z",
        received_at=f"{source_day}T01:00:01.123456789Z",
    )
    conn.write()
    for row in conn.rows.values():
        row.update(source_native_day=source_day, is_final=False)
    for detail in conn.details.values():
        detail.update(source_native_day=source_day, is_final=False)
        detail["extra"].update(is_complete=False, bar_state="unclosed_or_partial")
    fact = lookup(conn, tmp_path, day=WEEK)
    assert fact["evidence_gaps"] == []
    assert fact["business_row"]["source_native_day"] == source_day
    assert fact["business_row"]["week_end"] == DAY
    assert fact["business_row"]["is_final"] is False


def test_cli_reuses_read_only_transaction_and_exit_codes(tmp_path, monkeypatch, capsys):
    conn = Fixture(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    assert cli.main(argv(tmp_path)) == 0
    assert (
        json.loads(capsys.readouterr().out)["originals"][0]["verification"]
        == "verified"
    )
    assert (
        conn.queries[0][0]
        == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    assert cli.main(argv(tmp_path, cutoff=AVAILABLE - TICK)) == 1
    assert json.loads(capsys.readouterr().out) == dict(state="not_available")
    conn.path.unlink()
    assert cli.main(argv(tmp_path)) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "found" and result["evidence_gaps"]
    assert cli.main(argv(None, verify=False)) == 0
    assert (
        json.loads(capsys.readouterr().out)["originals"][0]["verification"]
        == "not_checked"
    )
