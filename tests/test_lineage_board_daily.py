"""Invented public daily selection and retained batches, without external I/O.

The cursor models the public SQL contract; it does not execute PostgreSQL or
qualify real archives. All dates, codes, versions and frames here are synthetic.
"""

import copy
import json
import os
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_board_daily as lineage
from market_data_foundation.historical import lineage_board_daily_originals as evidence
from market_data_foundation.historical.lineage_market_fund import _encoded
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    postgres_receipt_time,
)
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli
from tests.test_lineage_stock_daily import delta

CODE = "889993"
ID = "tdx:board:sh:" + CODE
LEGACY = "tdx:industry:fixture:" + CODE
VERSION, NEWER = "synthetic-board-day-first", "synthetic-board-day-second"
DAY = date(2044, 4, 7)
RECEIVED_RAW = f"{DAY}T07:01:02.123456789Z"
RECEIVED = postgres_receipt_time(RECEIVED_RAW)
AVAILABLE = datetime(2044, 4, 7, 7, 2, 3, 123456, UTC)
OBSERVED = AVAILABLE - timedelta(minutes=1)
FROZEN = AVAILABLE - timedelta(seconds=1)
TICK = timedelta(microseconds=1)
VALUES = (3100, 3104, 3099, 3103, 32100, 34567000)
SCHEMA = "mdf_p3_canonical_kernel_r1_board_daily_fixture"
FIELDS = ("open", "high", "low", "close", "volume", "amount")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("board lineage must not access a database or provider")

    for name in ("connect", "garage_reader"):
        monkeypatch.setattr(cli, name, forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("requests.Session.request", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)


def args(*extra, code=CODE, cutoff=AVAILABLE, verify=True, revision=VERSION):
    return cli.parser().parse_args(
        [
            "--as-of",
            cutoff.isoformat(),
            *(["--verify-originals"] if verify else []),
            "board-record",
            "daily",
            code,
            DAY.isoformat(),
            *(["--revision", revision] if revision is not None else []),
            *extra,
        ]
    )


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def execute(self, query, params=None):
        text = query if isinstance(query, str) else query.as_string()
        conn = self.conn
        conn.queries.append((text, params))
        if "mdf_sector.members_at" in text:
            assert "'statistics',NULL,NULL" in text
            assert params["native_identity"] == ID and params["code"] == CODE
            rows = [dict(found=True)] if conn.statistics else []
        elif "mdf_sector.daily_at" in text:
            assert "%(day)s,%(day)s,NULL,%(revision)s,NULL" in text
            assert "LIMIT 2" in text and "ORDER BY" not in text
            assert params["identity"] in (ID, LEGACY)
            if conn.selection_error:
                raise conn.selection_error
            candidates = []
            for version, at in (
                (VERSION, AVAILABLE),
                (NEWER, AVAILABLE + timedelta(days=1)),
            ):
                if params["revision"] not in (None, version) or at > params["cutoff"]:
                    continue
                decisions = [
                    d for d in conn.decisions[version] if d[0] <= params["cutoff"]
                ]
                if decisions[-1][1] in ("publish", "restore"):
                    candidates.append((at, version))
            version = max(candidates)[1] if candidates else None
            rows = [
                copy.deepcopy(r)
                for r in conn.rows.get(version, [])
                if r["trading_day"] == params["day"]
                and params["identity"] in (r["sector_id"], r["legacy_id"])
            ]
            if conn.forced_rows is not None:
                rows = copy.deepcopy(conn.forced_rows)
            conn.business_read = bool(rows)
        else:
            assert conn.business_read and conn.depth >= 1
            if "pg_catalog.pg_proc" in text:
                if conn.binding_error:
                    raise conn.binding_error
                assert params == (
                    "mdf_sector.daily_at(timestamptz,text,date,date,text,text,date)",
                )
                rows = conn.bindings
            elif ".sector_daily_projection" in text:
                assert '"' + SCHEMA + '"' in text
                assert params == dict(
                    version=conn.selected["snapshot_id"],
                    ordinal=17,
                    legacy=LEGACY,
                    day=DAY,
                )
                if conn.metadata_error:
                    raise conn.metadata_error
                rows = [copy.deepcopy(conn.detail)]
            elif ".live_jobs" in text:
                assert conn.depth >= 1
                if conn.batch_error:
                    raise conn.batch_error
                rows = copy.deepcopy(conn.batches)
            else:
                raise AssertionError(text)
        self.rows = rows
        return self

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, row, detail):
        self.selected, self.detail = row, detail
        self.rows = {
            VERSION: [row],
            NEWER: [
                dict(row, snapshot_id=NEWER, available_at=AVAILABLE + timedelta(days=1))
            ],
        }
        self.decisions = {
            v: [(r[0]["available_at"], "publish")] for v, r in self.rows.items()
        }
        self.bindings = [
            dict(
                prosrc=f'SELECT * FROM "{SCHEMA}".sector_daily_release_at($1,$2,$3,$4)'
            )
        ]
        self.batches = [dict(batch_id="synthetic-acquisition", provenance={})]
        self.statistics = False
        self.selection_error = self.metadata_error = self.binding_error = (
            self.batch_error
        ) = None
        self.forced_rows = None
        self.depth, self.rollbacks, self.business_read, self.queries = 0, 0, False, []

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

    def execute(self, query):
        assert query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        self.queries.append((query, None))


def capture(*, compressed=True, setup=True, duplicate=False, source_day=DAY):
    sent = request_wire(
        SimpleNamespace(operation="GetIndex", market=1, code=CODE, start=13, count=20),
        7,
    )
    records, projected, last = [], [], 0
    for day in (
        source_day if duplicate else source_day - timedelta(days=1),
        source_day,
    ):
        op, hi, lo, cl, volume, amount = VALUES
        record = struct.pack("<I", int(day.strftime("%Y%m%d")))
        record += b"".join(delta(v) for v in (op - last, cl - op, hi - op, lo - op))
        record += struct.pack("<ffHH", volume / 100, amount / 1000, 3, 2)
        records.append(record)
        projected.append(
            dict(
                Time=f"{day}T15:00:00+08:00",
                Open=op,
                High=hi,
                Low=lo,
                Close=cl,
                Volume=volume,
                Amount=amount,
                Last=last,
                UpCount=3,
                DownCount=2,
            )
        )
        last = cl
    body = struct.pack("<H", len(records)) + b"".join(records)
    payload = zlib.compress(body) if compressed else body
    response = (
        bytes.fromhex("b1cb740000")
        + sent[1:5]
        + b"\0"
        + sent[10:12]
        + struct.pack("<HH", len(payload), len(body))
        + payload
    )
    if setup:
        response = (
            bytes.fromhex("b1cb7400") + bytes(6) + b"\x0d\0" + bytes(4) + response
        )
    return dict(
        success=True,
        operation="GetIndex",
        market=1,
        code="sh" + CODE,
        start=13,
        count=20,
        request_wire_writes=1,
        requested_at=f"{DAY}T07:01:01.000000001Z",
        received_at=RECEIVED_RAW,
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=dict(Count=2, List=projected),
    )


def fixture(tmp_path, **options):
    root = tmp_path / "synthetic-acquisition"
    root.mkdir()
    row = dict(
        snapshot_id=VERSION,
        available_at=AVAILABLE,
        ordinal=17,
        sector_id=ID,
        legacy_id=LEGACY,
        category="industry",
        quote_code="sh" + CODE,
        trading_day=DAY,
        **{k + "_native": Decimal(v) for k, v in zip(FIELDS, VALUES, strict=True)},
        native_price_unit="0.001 index point",
        native_volume_unit="lot",
        native_amount_unit="0.001 CNY",
        source="injoyai/tdx@v1.0.0",
        bar_received_at=RECEIVED,
        evidence_snapshot_id=VERSION,
        evidence_available_at=AVAILABLE,
        batch_observed_at=OBSERVED,
        evidence_ref=str(root),
        evidence_sha256=None,
    )
    value = dict(
        sector_id=LEGACY,
        quote_code="sh" + CODE,
        trading_day=DAY.isoformat(),
        **dict(zip(FIELDS[:4], VALUES[:4], strict=True)),
        volume_native=VALUES[4],
        amount_native=VALUES[5],
        received_at=RECEIVED_RAW,
    )
    detail = dict(
        value=value,
        snapshot_id=VERSION,
        available_at=AVAILABLE,
        source_observed_at=OBSERVED,
        prepared_at=FROZEN,
        category="industry",
        source="injoyai/tdx@v1.0.0",
        original_snapshot_id=None,
        artifact=str(root),
        raw_sha256=None,
        proofs=[],
        snapshot_sha256=None,
        original_ordinals=[],
    )
    conn = Connection(row, detail)
    conn.captures = [dict(operation="connect", label="合成连接"), capture(**options)]
    conn.path = root / "raw-batch.json"
    write_batch(conn)
    return conn


def write_batch(conn, *, sync=True, pretty=False):
    raw = (
        json.dumps(conn.captures, ensure_ascii=False, indent=2).encode()
        if pretty
        else _encoded(conn.captures)
    )
    conn.path.write_bytes(raw)
    conn.detail["raw_sha256"] = conn.selected["evidence_sha256"] = digest(raw)
    if sync:
        conn.detail["proofs"] = [
            dict({k: c[k] for k in evidence._REQUEST}, raw_sha256=digest(_encoded(c)))
            for c in conn.captures
            if c.get("code")
        ]


def lookup(conn, tmp_path, **options):
    parsed = args(**options)
    parsed.archive_root = [tmp_path]
    return lineage.lookup_daily(conn, parsed)


@pytest.mark.parametrize(
    "compressed,setup,pretty", [(False, False, False), (True, True, True)]
)
def test_exact_fact_and_file_frame_row_coordinates(tmp_path, compressed, setup, pretty):
    conn = fixture(tmp_path, compressed=compressed, setup=setup)
    write_batch(conn, pretty=pretty)
    fact = lookup(conn, tmp_path)
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert not fact["evidence_gaps"]
    assert tuple(report["business_row"][k + "_native"] for k in FIELDS) == VALUES
    assert all(type(report["business_row"][k + "_native"]) is int for k in FIELDS)
    assert fact["observed_at"] == OBSERVED
    assert fact["received_at"] == RECEIVED and fact["received_at_raw"] == RECEIVED_RAW
    assert fact["evidence_frozen_at"] == FROZEN and fact["available_at"] == AVAILABLE
    assert fact["revision"] == fact["publication_id"] == VERSION
    assert fact["provider_requests"] == 0 and fact["local_only"] is True
    (original,) = report["originals"]
    assert (
        original["record_binding"] == "matched"
        and original["verification"] == "verified"
    )
    assert original["role"] == "tdx_board_daily_response"
    selector, raw = original["selector"], conn.path.read_bytes()
    assert selector["json_pointer"] == "/1/source_projection/List/1"
    assert selector["received_at_raw"] == RECEIVED_RAW
    start, end = selector["receipt_file_byte_range"]
    receipt = json.loads(raw[start:end])
    assert receipt == conn.captures[1]
    assert selector["receipt_sha256"] == digest(_encoded(receipt))
    for name in ("request_wire", "response_wire"):
        lo, hi = selector[name]["file_byte_range"]
        wire = b64decode(raw[lo:hi], validate=True)
        assert (
            wire == b64decode(receipt[name])
            and digest(wire) == selector[name]["sha256"]
        )
    lo, hi = selector["response_wire"]["frame_byte_range"]
    frame = wire[lo:hi]
    body = zlib.decompress(frame[16:]) if compressed else frame[16:]
    lo, hi = selector["response_wire"]["decoded_body_byte_range"]
    assert struct.unpack_from("<I", body, lo)[0] == int(DAY.strftime("%Y%m%d"))
    assert hi == len(body)


def test_retained_batch_with_a_thousand_other_receipts(tmp_path):
    conn = fixture(tmp_path)
    conn.captures[1:1] = [dict(operation="connect")] * 1_100
    write_batch(conn)

    report = evidence_report(
        lookup(conn, tmp_path), verify=True, local_roots=[tmp_path]
    )

    (original,) = report["originals"]
    assert original["verification"] == "verified"
    assert original["selector"]["json_pointer"] == "/1101/source_projection/List/1"


def test_public_boundary_pin_no_stale_fallback_and_restore(tmp_path):
    conn = fixture(tmp_path)
    assert lookup(conn, tmp_path, cutoff=AVAILABLE - TICK) is None
    assert lookup(conn, tmp_path)["revision"] == VERSION
    assert lookup(conn, tmp_path, revision="unknown") is None
    assert lookup(conn, tmp_path, revision=None)["revision"] == VERSION
    later = AVAILABLE + timedelta(days=2)
    conn.selected = conn.rows[NEWER][0]
    assert lookup(conn, tmp_path, revision=None, cutoff=later)["revision"] == NEWER
    conn.selected = conn.rows[VERSION][0]
    assert lookup(conn, tmp_path, cutoff=later)["revision"] == VERSION
    conn.rows[NEWER] = []
    assert lookup(conn, tmp_path, revision=None, cutoff=later) is None
    withdraw, restore = (
        AVAILABLE + timedelta(minutes=1),
        AVAILABLE + timedelta(minutes=2),
    )
    conn.decisions[VERSION] += [(withdraw, "withdraw"), (restore, "restore")]
    assert lookup(conn, tmp_path, cutoff=withdraw) is None
    assert lookup(conn, tmp_path, cutoff=restore)["available_at"] == AVAILABLE


def test_dates_are_exact_persisted_days_and_never_shifted(tmp_path):
    conn = fixture(tmp_path)
    parsed = args()
    for day in (DAY + timedelta(days=1), DAY - timedelta(days=1)):
        parsed.day = day
        assert lineage.lookup_daily(conn, parsed) is None
    for day in (
        "2044-4-7",
        "2044-02-30",
        "20440407",
        "2044-04-07T00:00:00",
        "1989-12-31",
    ):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(
                ["--as-of", AVAILABLE.isoformat(), "board-record", "daily", CODE, day]
            )


def test_same_code_other_page_cannot_supply_the_requested_day_or_clock(tmp_path):
    conn = fixture(tmp_path)
    older = capture(source_day=DAY - timedelta(days=7))
    older["received_at"] = f"{DAY}T07:01:02.200000001Z"
    conn.captures.insert(1, older)
    write_batch(conn)
    fact = lookup(conn, tmp_path)
    assert not fact["evidence_gaps"]
    assert (
        fact["originals"][0]["selector"]["json_pointer"]
        == "/2/source_projection/List/1"
    )
    assert fact["received_at_raw"] == RECEIVED_RAW


@pytest.mark.parametrize("code", [CODE, "sh" + CODE, ID, LEGACY])
def test_exact_identity_routes_and_disambiguation(tmp_path, code):
    conn = fixture(tmp_path)
    assert lookup(conn, tmp_path, code=code)["key"] == dict(code=ID, day=DAY)
    parsed = args("--sector-id", LEGACY)
    parsed.archive_root = [tmp_path]
    assert lineage.lookup_daily(conn, parsed)["business_row"]["legacy_id"] == LEGACY
    conn.forced_rows = conn.rows[VERSION] * 2
    with pytest.raises(ContractError, match="ambiguous"):
        lookup(conn, tmp_path, code=code)


def test_statistics_and_conflicting_exact_identities(tmp_path):
    conn = fixture(tmp_path)
    conn.statistics = True
    assert lookup(conn, tmp_path) is None
    assert not any("mdf_sector.daily_at" in q for q, _ in conn.queries)
    conn.statistics = False
    for sid in ("tdx:board:sh:889994", LEGACY):
        parsed = args("--sector-id", sid, code=ID)
        with pytest.raises(ContractError, match="identity_conflict"):
            lineage.lookup_daily(conn, parsed)
    for code in ("合成板块", "sz" + CODE, "tdx:statistics:fixture:" + CODE):
        with pytest.raises(SystemExit):
            args(code=code)
    conn.forced_rows = [dict(conn.selected, category="statistics")]
    with pytest.raises(ContractError, match="ordinary_identity_required"):
        lookup(conn, tmp_path)


def test_location_only_does_not_inspect_files_even_without_roots(tmp_path, monkeypatch):
    conn = fixture(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("location-only mode touched a file")

    parsed = args(verify=False)
    with monkeypatch.context() as patch:
        for name in ("stat", "is_file", "exists", "resolve", "open", "glob", "rglob"):
            patch.setattr(Path, name, forbidden)
        patch.setattr(os, "open", forbidden)
        patch.setattr(evidence, "bounded_archive_bytes", forbidden)
        fact = lineage.lookup_daily(conn, parsed)
        report = evidence_report(fact)
    assert not fact["evidence_gaps"]
    assert report["originals"][0]["verification"] == "not_checked"
    assert report["originals"][0]["record_binding"] == "not_checked"


@pytest.mark.parametrize("which", ["metadata_error", "binding_error", "batch_error"])
def test_supplementary_permissions_keep_fact_and_use_savepoints(tmp_path, which):
    conn = fixture(tmp_path)
    setattr(
        conn,
        which,
        psycopg.errors.InsufficientPrivilege("private diagnostic must not escape"),
    )
    fact = lookup(conn, tmp_path)
    assert fact["key"] == dict(code=ID, day=DAY) and conn.rollbacks == 1
    assert fact["evidence_gaps"] and conn.depth == 0
    assert fact["evidence_diagnostics"] == [
        dict(exception_class="InsufficientPrivilege", sqlstate="42501")
    ]
    assert "private diagnostic" not in json.dumps(fact, default=str)
    if which == "batch_error":
        assert fact["originals"][0]["record_binding"] == "matched"


@pytest.mark.parametrize(
    "batches,gap",
    [
        ([], "board_daily_batch_identity_missing"),
        (
            [dict(batch_id="synthetic-one"), dict(batch_id="synthetic-two")],
            "board_daily_batch_ambiguous",
        ),
    ],
)
def test_unknown_batch_attribution_does_not_hide_retained_response(
    tmp_path, batches, gap
):
    conn = fixture(tmp_path)
    conn.batches = batches
    fact = lookup(conn, tmp_path)
    assert fact["batch_id"] is None and fact["evidence_gaps"] == [gap]
    assert fact["originals"][0]["record_binding"] == "matched"


def test_missing_persisted_clock_is_separate_from_bound_receipt_clock(tmp_path):
    conn = fixture(tmp_path)
    conn.selected["bar_received_at"] = None
    del conn.detail["value"]["received_at"]
    fact = lookup(conn, tmp_path)
    assert not fact["evidence_gaps"]
    assert fact["persisted_received_at"] is None
    assert fact["received_at"] == datetime.fromisoformat(RECEIVED_RAW)
    assert fact["received_at_raw"] == RECEIVED_RAW


def test_selection_errors_are_not_silently_no_record(tmp_path):
    conn = fixture(tmp_path)
    for error in (
        psycopg.errors.UndefinedFunction("synthetic"),
        psycopg.errors.InsufficientPrivilege("synthetic"),
        psycopg.errors.RaiseException("unrelated"),
    ):
        conn.selection_error = error
        with pytest.raises(type(error)):
            lookup(conn, tmp_path)

    class Invisible(psycopg.errors.RaiseException):
        @property
        def diag(self):
            return SimpleNamespace(message_primary="sector_snapshot_not_visible")

    conn.selection_error = Invisible()
    assert lookup(conn, tmp_path) is None
    with pytest.raises(Invisible):
        lookup(conn, tmp_path, revision=None)


@pytest.mark.parametrize(
    "damage",
    [
        "market",
        "operation",
        "code",
        "period",
        "request_wire",
        "response_identity",
        "projection",
        "native_value",
        "date",
        "duplicate_day",
        "receipt_sha",
        "missing_proof",
        "duplicate_proof",
        "nanosecond",
        "raw_clock_string",
        "late_publication",
        "late_freeze",
        "request_after_receive",
        "completion",
        "observation",
        "unit",
        "duplicate_receipt",
        "duplicate_json",
        "trailing_json",
        "work_budget",
    ],
)
def test_valid_digest_cannot_hide_mismatched_identity_frame_row_or_clock(
    tmp_path, damage
):
    conn = fixture(tmp_path)
    c = conn.captures[1]
    sync = True
    if damage in ("market", "operation", "code", "period"):
        c[damage] = dict(market=0, operation="GetKline", code="sh889994", period=5)[
            damage
        ]
    elif damage == "request_wire":
        wire = bytearray(b64decode(c["request_wire"]))
        wire[-1] ^= 1
        c["request_wire"] = b64encode(wire).decode()
    elif damage == "response_identity":
        wire = bytearray(b64decode(c["response_wire"]))
        wire[16 + 5] ^= 1
        c["response_wire"] = b64encode(wire).decode()
    elif damage == "projection":
        c["source_projection"]["List"][1]["Close"] += 1
    elif damage == "native_value":
        conn.selected["close_native"] += 1
        conn.detail["value"]["close"] += 1
    elif damage == "date":
        conn.selected["trading_day"] -= timedelta(days=2)
        conn.detail["value"]["trading_day"] = conn.selected["trading_day"].isoformat()
    elif damage == "duplicate_day":
        conn.captures[1] = capture(duplicate=True)
    elif damage in ("receipt_sha", "missing_proof", "duplicate_proof"):
        if damage == "receipt_sha":
            conn.detail["proofs"][0]["raw_sha256"] = "b" * 64
        elif damage == "missing_proof":
            conn.detail["proofs"] = []
        else:
            conn.detail["proofs"] *= 2
        sync = False
    elif damage == "nanosecond":
        c["received_at"] = RECEIVED_RAW.replace("789Z", "788Z")
        # The PostgreSQL projection is unchanged; a different raw instant must fail.
        assert postgres_receipt_time(c["received_at"]) == RECEIVED
    elif damage == "raw_clock_string":
        c["received_at"] = RECEIVED_RAW.replace("Z", "+00:00")
    elif damage == "late_publication":
        # Same microsecond projection, but full precision is after availability.
        conn.detail["available_at"] = conn.selected["evidence_available_at"] = (
            RECEIVED - TICK
        )
    elif damage == "late_freeze":
        conn.detail["prepared_at"] = RECEIVED - TICK
    elif damage == "request_after_receive":
        c["requested_at"] = AVAILABLE.isoformat()
    elif damage == "completion":
        c["completed_at"] = (AVAILABLE + TICK).isoformat()
    elif damage == "observation":
        conn.detail["source_observed_at"] = conn.selected["batch_observed_at"] = (
            AVAILABLE + TICK
        )
    elif damage == "unit":
        conn.selected["native_volume_unit"] = "shares"
    elif damage == "duplicate_receipt":
        conn.captures.append(copy.deepcopy(c))
        sync = False
    elif damage == "work_budget":
        conn.captures = [dict(operation="connect")] * evidence.MAX_CAPTURES + [c]
    write_batch(conn, sync=sync)
    if damage in ("duplicate_json", "trailing_json"):
        raw = conn.path.read_bytes()
        raw = (
            raw.replace(b'"market":1', b'"market":0,"market":1')
            if damage == "duplicate_json"
            else raw + b"{}"
        )
        conn.path.write_bytes(raw)
        conn.detail["raw_sha256"] = conn.selected["evidence_sha256"] = digest(raw)
    if damage == "date":
        # Force a dishonest public reader so the exact-day postcondition, too,
        # is exercised instead of letting the fake selector return no row.
        conn.forced_rows = [conn.selected]
        with pytest.raises(ContractError, match="public_row_mismatch"):
            lookup(conn, tmp_path)
        return
    fact = lookup(conn, tmp_path)
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert fact["business_row"] and fact["evidence_gaps"]
    assert all(o["verification"] != "verified" for o in report["originals"])


def legacy(conn):
    conn.detail.update(
        original_snapshot_id="synthetic-legacy-snapshot",
        snapshot_sha256="a" * 64,
        original_ordinals=[9],
        prepared_at=None,
    )
    return conn


def test_legacy_with_equivalent_evidence_and_snapshot_only_gap(tmp_path):
    conn = legacy(fixture(tmp_path))
    fact = lookup(conn, tmp_path)
    assert (
        not fact["evidence_gaps"]
        and fact["originals"][0]["record_binding"] == "matched"
    )
    assert fact["snapshot_summary"]["sha256"] == "a" * 64
    assert fact["originals"][0]["sha256"] != "a" * 64
    conn.detail.update(artifact=None, raw_sha256=None, proofs=[])
    conn.selected.update(
        evidence_ref="legacy-sector-snapshot:synthetic-legacy-snapshot",
        evidence_sha256=None,
    )
    report = evidence_report(
        lookup(conn, tmp_path), verify=True, local_roots=[tmp_path]
    )
    assert report["state"] == "found" and "snapshot_only" in report["evidence_gaps"][0]
    assert report["batch_id"] is None
    (snapshot,) = report["originals"]
    assert (
        snapshot["verification"] == "snapshot_only"
        and snapshot["record_binding"] == "snapshot_only"
    )
    assert snapshot["selector"]["json_pointer"] == "/daily/8"


def test_legacy_cross_archive_pointer_is_used_without_guessing_or_scanning(
    tmp_path, monkeypatch
):
    conn = legacy(fixture(tmp_path))
    other = tmp_path / "another-retained-batch" / "raw-batch.json"
    other.parent.mkdir()
    conn.path.rename(other)
    conn.detail["proofs"].append(
        dict(path=str(other), sha256=conn.detail["raw_sha256"])
    )
    seen = []
    read = evidence.bounded_archive_bytes

    def tracked(locator, roots, maximum):
        seen.append(locator)
        return read(locator, roots, maximum)

    monkeypatch.setattr(evidence, "bounded_archive_bytes", tracked)
    monkeypatch.setattr(Path, "glob", lambda *a, **k: pytest.fail("no scanning"))
    fact = lookup(conn, tmp_path)
    assert not fact["evidence_gaps"]
    assert seen == [str(other)] and fact["originals"][0]["locator"] == str(other)
    conn.detail["proofs"].append(
        dict(path=str(tmp_path / "ambiguous/raw-batch.json"), sha256="c" * 64)
    )
    fact = lookup(conn, tmp_path)
    assert "pointer_ambiguous" in fact["evidence_gaps"][0]
    assert seen == [str(other)]


@pytest.mark.parametrize(
    "damage",
    ["unadmitted", "missing", "symlink", "fifo", "directory", "oversize", "digest"],
)
def test_bounded_single_file_admission_and_failures_keep_facts(
    tmp_path, monkeypatch, damage
):
    conn = fixture(tmp_path)
    roots = [tmp_path]
    if damage == "unadmitted":
        roots = []
    elif damage == "missing":
        conn.path.unlink()
    elif damage == "symlink":
        target = tmp_path / "outside-roots.json"
        conn.path.rename(target)
        conn.path.symlink_to(target)
        roots = [conn.path.parent]
    elif damage == "fifo":
        conn.path.unlink()
        os.mkfifo(conn.path)
    elif damage == "directory":
        conn.path.unlink()
        conn.path.mkdir()
    elif damage == "oversize":
        monkeypatch.setattr(evidence, "MAX_BYTES", 8)
    elif damage == "digest":
        conn.path.write_bytes(conn.path.read_bytes() + b" ")
    parsed = args()
    parsed.archive_root = roots
    fact = lineage.lookup_daily(conn, parsed)
    assert fact["key"] == dict(code=ID, day=DAY)
    assert fact["evidence_gaps"] and fact["originals"][0]["record_binding"] != "matched"


@pytest.mark.parametrize(
    "binding",
    [
        "SELECT 1",
        f"SELECT {SCHEMA}.sector_daily_release_at(), other.sector_daily_release_at()",
    ],
)
def test_bad_public_binding_preserves_the_independently_selected_fact(
    tmp_path, binding
):
    conn = fixture(tmp_path)
    conn.bindings = [dict(prosrc=binding)]
    fact = lookup(conn, tmp_path)
    assert fact["business_row"] and fact["evidence_gaps"] == [
        "board_daily_public_binding_required"
    ]


def test_offline_cli_json_read_only_and_exit_codes(tmp_path, monkeypatch, capsys):
    conn = fixture(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    argv = [
        "--as-of",
        AVAILABLE.isoformat(),
        "--verify-originals",
        "--archive-root",
        str(tmp_path),
        "board-record",
        "daily",
        CODE,
        DAY.isoformat(),
        "--revision",
        VERSION,
    ]
    assert cli.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert (
        result["state"] == "found"
        and result["business_row"]["close_native"] == VALUES[3]
    )
    assert (
        conn.queries[0][0]
        == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    argv[1] = (AVAILABLE - TICK).isoformat()
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == dict(state="not_available")
    argv[1], argv[4] = AVAILABLE.isoformat(), str(tmp_path / "not-admitted")
    assert cli.main(argv) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "found" and result["evidence_gaps"]
