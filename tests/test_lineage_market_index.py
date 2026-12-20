"""Synthetic public-selection dispatch and archived native index day evidence."""

import json
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import index_kline
from market_data_foundation.historical import lineage_market_index as lineage
from market_data_foundation.historical.index_kline_store import VISIBLE
from market_data_foundation.historical.lineage_index_daily_wire import (
    EXHQ_UNITS,
    STANDARD_PRICE_ONLY,
    STANDARD_UNITS,
)
from market_data_foundation.historical.lineage_market_index_originals import (
    retained_originals,
)
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli

DAY = date(2042, 6, 9)
RECEIVED = datetime(2042, 6, 9, 7, 12, 0, 123456, UTC)
RAW_CLOCK = "2042-06-09T07:12:00.123456789Z"
PUBLISHED = RECEIVED + timedelta(seconds=1)
TICK = timedelta(microseconds=1)
ID, OTHER = "series:sse:009999", "series:csi:999998"
STANDARD, EXTENDED = "index:1:009999", "tdx-ex:99:5:TEST99"
SCHEMA = "mdf_p3_canonical_kernel_r1_index_fixture"
VERSION = "tdx-index-kline-coverage-synthetic"


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail(
            "index lineage must not access a database, archive service or source"
        )

    monkeypatch.setattr(cli, "connect", forbidden)
    monkeypatch.setattr(cli, "garage_reader", forbidden)
    monkeypatch.setattr("psycopg.connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr(index_kline.IndexKline, "query", forbidden)
    monkeypatch.setattr(index_kline.IndexKline, "read_calendar", forbidden)
    monkeypatch.setattr(index_kline, "RelationalIndexCatalogReader", Catalog)


def delta(value):
    parts = [abs(value) & 63 | (64 if value < 0 else 0)]
    remaining = abs(value) >> 6
    while remaining:
        parts[-1] |= 128
        parts.append(remaining & 127)
        remaining >>= 7
    return bytes(parts)


def capture(
    *, extended=False, modern=True, compressed=True, setup=False, period=9, days=None
):
    days = days if days is not None else (DAY - timedelta(days=1), DAY)
    market, code = (99, "TEST99") if extended else (1, "009999")
    request = dict(
        operation="ExBars" if extended else "GetIndex",
        market=market,
        code=code,
        period=period,
        start=17,
        count=32,
    )
    if extended:
        payload = (
            bytes([market])
            + code.encode().ljust(9, b"\0")
            + struct.pack("<HHIH", period, 1, 17, 32)
        )
        query = b"\x0c" + struct.pack("<IBHHH", 42, 1, 22, 22, 0x23FF) + payload
        body = bytearray(payload[:18] + struct.pack("<H", len(days)))
    else:
        query = request_wire(SimpleNamespace(**request), 40)
        query = query[:20] + struct.pack("<H", period) + query[22:]
        body = bytearray(struct.pack("<H", len(days)))
    projection, last = [], 0
    for day in days:
        body.extend(struct.pack("<I", int(day.strftime("%Y%m%d"))))
        if extended:
            # 1.100000023841858 is the exact decoded float32, not rounded 1.1.
            values = struct.pack("<fffffIf", 1.1, 1.5, 1.0, 1.25, 123.5, 7, 1.25)
            body.extend(values)
            op, hi, lo, cl, amount, trade, price = struct.unpack("<fffffIf", values)
            projection.append(
                dict(
                    datetime=f"{day} 15:00",
                    open=op,
                    high=hi,
                    low=lo,
                    close=cl,
                    amount=amount,
                    trade=trade,
                    position=struct.unpack_from("<I", values, 16)[0],
                    price=price,
                )
            )
        else:
            op, hi, lo, cl = 1234567, 1234999, 1234000, 1234801
            body.extend(
                b"".join(delta(v) for v in (op - last, cl - op, hi - op, lo - op))
            )
            body.extend(struct.pack("<ffHH", 3.5, 34567.0, 19, 11))
            projection.append(
                dict(
                    Time=f"{day}T15:00:00+08:00",
                    Open=op,
                    High=hi,
                    Low=lo,
                    Close=cl,
                    Volume=300,
                    Amount=34567000,
                    Last=last,
                    UpCount=19,
                    DownCount=11,
                )
            )
            last = cl
    payload = zlib.compress(body) if compressed else bytes(body)
    response = bytes.fromhex("b1cb7400") + b"\0" + query[1:5] + b"\0" + query[10:12]
    response += struct.pack("<HH", len(payload), len(body)) + payload
    if setup:
        response = (
            bytes.fromhex("b1cb7400")
            + bytes(6)
            + b"\x0d\x00"
            + struct.pack("<HH", 1, 1)
            + b"\0"
            + response
        )
    doc = dict(
        operation=request["operation"],
        success=True,
        requested_at=(RECEIVED - timedelta(seconds=1)).isoformat(),
        received_at=RAW_CLOCK,
        completed_at=PUBLISHED.isoformat(),
        request_wire=b64encode(query).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=projection
        if extended
        else dict(Count=len(days), List=projection),
    )
    if modern:
        doc["request"] = request
    else:
        doc.update(
            market=market,
            code="sh" + code,
            period=period,
            start=17,
            count=32,
            request_wire_writes=1,
            peer="synthetic.invalid:7709",
        )
    return doc


def row_for(doc, path, *, extended=False, version=VERSION):
    values = (
        ("1.100000023841858", "1.5", "1.0", "1.25", None, None)
        if extended
        else ("1234.567", "1234.999", "1234", "1234.801", "300", "34567")
    )
    return dict(
        release_id="a" * 64,
        official_id=ID,
        security_id=EXTENDED if extended else STANDARD,
        period="1d",
        slot=DAY,
        source_date=DAY,
        week_end=None,
        is_complete=True,
        **{
            k: Decimal(v) if v is not None else None
            for k, v in zip(
                ("open", "high", "low", "close", "volume", "amount"), values
            )
        },
        units=EXHQ_UNITS if extended else STANDARD_UNITS,
        source_version=version,
        source_run="synthetic-source-run",
        evidence_ref=str(path),
        evidence_sha256=digest(b64decode(doc["response_wire"])),
        observed_at=RECEIVED,
        source_available_at=PUBLISHED,
        identity_snapshot=None,
        identity_verified_at=None,
        available_at=PUBLISHED,
    )


def archive(
    tmp_path, *, extended=False, modern=True, kind="json", version=VERSION, **options
):
    doc = capture(extended=extended, modern=modern, **options)
    path = tmp_path / ("capture.jsonl" if kind == "jsonl" else "capture.json")
    if kind == "list":
        path.write_text(json.dumps([doc]))
    elif kind == "jsonl":
        path.write_text(
            json.dumps(dict(kind="metadata")) + "\n" + json.dumps(doc) + "\n"
        )
    else:
        path.write_text(json.dumps(doc))
    row = row_for(doc, path, extended=extended, version=version)
    if kind == "list":
        row["evidence_ref"] += "#/0"
    elif kind == "jsonl":
        row["evidence_ref"] += "#line=2;response_wire"
    return row, doc, path


class Catalog:
    """Retained catalog fixture; IndexKline.selection/admitted_identity stay real."""

    def __init__(self, ledger):
        self.conn = ledger.connection

    def select(self, cutoff, snapshot, *, projection):
        assert projection == "summary"
        return (
            None
            if self.conn.legacy
            else dict(version_identity="directory-current", has_official_series=True)
        )

    def coverage_context(self, cutoff, upper):
        return dict(
            coverage_snapshot_id="coverage-current", coverage_available_at=PUBLISHED
        )

    def revoked_periods(self, args):
        return self.conn.revoked

    def fetch(self, query, args):
        if "index_resolved_routes" in query:
            return self.conn.routes
        if "index_primary" in query:
            return []
        raise AssertionError(query)


class Connection:
    """Read-only SQL fixture; real PostgreSQL remains parent acceptance work."""

    def __init__(self, rows):
        self.rows = rows
        self.routes = [
            dict(official_id=ID, security_id=s) for s in (STANDARD, EXTENDED)
        ]
        self.revoked, self.legacy = set(), False
        self.queries, self.decisions, self.events = [], [], []
        self.metadata_error = False
        self.view_schemas = [SCHEMA]
        for row in rows:
            if not row["source_version"].startswith("read-through:"):
                self.decisions.append(
                    dict(
                        publication_id="proof-" + row["source_version"],
                        source_version=row["source_version"],
                        decision="publish",
                        decision_at=PUBLISHED,
                        visible_at=PUBLISHED,
                        imported_at=PUBLISHED,
                    )
                )
            if row["source_version"].startswith("tdx-index-kline-coverage-"):
                self.events.append(
                    dict(
                        row,
                        event_id="synthetic-event",
                        directory_version_identity="directory-source",
                        received_at=RECEIVED,
                        checked_at=PUBLISHED,
                        evidence_root=None,
                        observation=dict(
                            observed_at=RAW_CLOCK,
                            response_sha256=row["evidence_sha256"],
                        ),
                    )
                )

    def transaction(self):
        return nullcontext()

    def cursor(self, **kwargs):
        return Cursor(self)

    def execute(self, query, params=None):
        query = query if isinstance(query, str) else query.as_string()
        self.queries.append((query, params))
        assert query.lstrip().split()[0] in {"SELECT", "WITH", "SET"}
        if "clock_timestamp()" in query:
            return SimpleNamespace(fetchone=lambda: (PUBLISHED + timedelta(days=1),))
        if "to_regclass" in query:
            if params == (SCHEMA + ".index_projection_binding",):
                return SimpleNamespace(fetchone=lambda: (None,))
            assert params == (SCHEMA + ".index_kline_state",)
            return SimpleNamespace(fetchone=lambda: ("installed",))
        if query.startswith("SET TRANSACTION"):
            return None
        raise AssertionError(query)


class Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None, **kwargs):
        query = query.as_string() if not isinstance(query, str) else query
        self.conn.queries.append((query, params))
        if "to_regclass('mdf_index.versions')" in query:
            self.results = [dict(canonical_schema=s) for s in self.conn.view_schemas]
        elif "index_kline_state WHERE revision=1" in query:
            self.results = [dict(ready=1)]
        elif "SELECT DISTINCT r.official_id,r.security_id" in query:
            self.results = [
                dict(official_id=r["official_id"], security_id=r["security_id"])
                for r in self.conn.rows
                if r["identity_snapshot"]
            ]
        elif "WITH admitted AS" in query:
            assert query.index("r.release_id=%(release_id)s") < query.index(
                "ORDER BY b.official_id"
            )
            assert "r.source_version=%(source_version)s" in query
            rows = [
                r
                for r in self.conn.rows
                if (r["official_id"], r["security_id"])
                in zip(params["official_ids"], params["security_ids"])
                and r["available_at"] <= params["cutoff"]
                and r["slot"] == params["start"]
                and r["period"] == params["period"]
                and (
                    params["source_version"] is None
                    or r["source_version"] == params["source_version"]
                )
                and (
                    params["release_id"] is None
                    or r["release_id"] == params["release_id"]
                )
            ]
            for r in list(rows):
                decisions = [
                    d
                    for d in self.conn.decisions
                    if d["source_version"] == r["source_version"]
                    and d["visible_at"] <= params["cutoff"]
                ]
                if decisions and max(
                    decisions, key=lambda d: (d["decision_at"], d["publication_id"])
                )["decision"] not in {"publish", "restore"}:
                    rows.remove(r)
            self.results = (
                [
                    max(
                        rows,
                        key=lambda r: (
                            r["is_complete"] is True,
                            r["observed_at"],
                            r["available_at"],
                            r["release_id"],
                        ),
                    )
                ]
                if rows
                else []
            )
        elif 'FROM "' + SCHEMA + '".index_kline_ingest' in query:
            if self.conn.metadata_error:
                raise psycopg.errors.InsufficientPrivilege("synthetic private error")
            rows = [
                d
                for d in self.conn.decisions
                if d["source_version"] == params["source_version"]
                and d["visible_at"] <= params["cutoff"]
            ]
            self.results = sorted(
                rows,
                key=lambda d: (d["decision_at"], d["publication_id"]),
                reverse=True,
            )[:1]
        elif "index_coverage_event" in query:
            self.results = [
                e
                for e in self.conn.events
                if all(
                    e[k] == params[k]
                    for k in (
                        "source_version",
                        "official_id",
                        "security_id",
                        "period",
                        "evidence_ref",
                        "evidence_sha256",
                    )
                )
            ]
        else:
            raise AssertionError(query)
        return self

    def fetchall(self):
        return self.results


def args_for(root=None, *extra, as_of=PUBLISHED, official_id=ID, day=DAY, period="1d"):
    argv = ["--as-of", as_of.isoformat(), "--verify-originals"]
    if root is not None:
        argv += ["--archive-root", str(root)]
    return cli.parser().parse_args(
        argv
        + [
            "index-bars",
            official_id,
            period,
            str(day),
            "--tdx-index-roster-schema",
            SCHEMA,
            *extra,
        ]
    )


@pytest.mark.parametrize(
    "extended,modern,kind",
    [(False, False, "jsonl"), (False, True, "list"), (True, True, "json")],
)
def test_public_dispatch_exact_row_and_raw_clock(tmp_path, extended, modern, kind):
    row, _, _ = archive(
        tmp_path, extended=extended, modern=modern, kind=kind, setup=not extended
    )
    conn = Connection([row])
    fact = cli.lookup(
        conn,
        args_for(tmp_path, "--revision", VERSION, "--release-id", row["release_id"]),
    )
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert report["state"] == "found" and report["evidence_gaps"] == []
    public = index_kline.public_row(row)
    assert {key: report["business_row"][key] for key in public} == public
    for key in ("period", "slot", "source_date", "week_end", "is_complete"):
        assert report["business_row"][key] == row[key]
    assert report["identity"]["catalog_snapshot_id"] == "directory-current"
    assert (
        report["source_observation"]["directory_version_identity"] == "directory-source"
    )
    assert report["publication_id"] == "proof-" + VERSION
    assert report["release_id"] != report["publication_id"]
    original = report["originals"][0]
    assert (
        original["verification"] == "verified"
        and original["record_binding"] == "matched"
    )
    assert original["selector"]["native_row_index"] == 1
    assert original["selector"]["receipt_received_at"] == RAW_CLOCK
    assert original["selector"]["decoded_body_byte_range"][0] > 2
    assert report["received_at"] == RECEIVED
    assert report["provider_requests"] == 0


def test_visibility_revision_release_identity_and_day_pins(tmp_path):
    row, _, _ = archive(tmp_path)
    newer = dict(
        row,
        release_id="b" * 64,
        observed_at=RECEIVED + TICK,
        available_at=PUBLISHED + TICK,
    )
    conn = Connection([row, newer])
    assert cli.lookup(conn, args_for(tmp_path, as_of=PUBLISHED - TICK)) is None
    assert cli.lookup(conn, args_for(tmp_path))["release_id"] == row["release_id"]
    assert (
        cli.lookup(conn, args_for(tmp_path, as_of=PUBLISHED + TICK))["release_id"]
        == newer["release_id"]
    )
    assert (
        cli.lookup(
            conn,
            args_for(
                tmp_path, "--release-id", row["release_id"], as_of=PUBLISHED + TICK
            ),
        )["release_id"]
        == row["release_id"]
    )
    for extra in [("--revision", "directory-current"), ("--release-id", "c" * 64)]:
        assert cli.lookup(conn, args_for(tmp_path, *extra)) is None
    assert cli.lookup(conn, args_for(tmp_path, day=DAY - timedelta(days=20))) is None
    with pytest.raises(ContractError, match="identity_unverified"):
        cli.lookup(conn, args_for(tmp_path, official_id=OTHER))
    conn.decisions.append(
        dict(
            conn.decisions[0],
            decision="withdraw",
            decision_at=PUBLISHED + TICK,
            visible_at=PUBLISHED + TICK,
        )
    )
    assert cli.lookup(conn, args_for(tmp_path, as_of=PUBLISHED + TICK)) is None


def test_release_filter_keeps_public_sql_rules():
    assert (
        lineage._PICK.replace(
            " AND (%(release_id)s::text IS NULL OR r.release_id=%(release_id)s)", ""
        )
        == VISIBLE.format(identity="b.official_id") + "SELECT * FROM filtered"
    )


def test_shared_unqualified_and_cross_identity_routes_are_refused(tmp_path):
    row, _, _ = archive(tmp_path)
    conn = Connection([row])
    conn.routes.append(dict(official_id=OTHER, security_id=STANDARD))
    with pytest.raises(ContractError, match="shared_route"):
        cli.lookup(conn, args_for(tmp_path))
    conn.routes.pop()
    with pytest.raises(ContractError, match="route_not_admitted"):
        cli.lookup(conn, args_for(tmp_path, "--security-id", "index:0:009999"))
    conn.revoked.add((STANDARD, "1d"))
    with pytest.raises(ContractError, match="route_not_admitted"):
        cli.lookup(conn, args_for(tmp_path, "--security-id", STANDARD))
    conn.revoked.clear()
    assert (
        cli.lookup(conn, args_for(tmp_path, "--security-id", STANDARD))["business_row"][
            "security_id"
        ]
        == STANDARD
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("open", Decimal("1234.568")),
        ("high", Decimal("1235")),
        ("low", Decimal("1233")),
        ("close", Decimal("1234.8")),
        ("volume", Decimal(301)),
        ("amount", Decimal("34567.001")),
        ("source_date", DAY - timedelta(days=1)),
        ("observed_at", RECEIVED + TICK),
        ("units", EXHQ_UNITS),
        ("is_complete", False),
    ],
)
def test_file_hash_alone_never_verifies_a_different_row(tmp_path, field, value):
    row, _, path = archive(tmp_path)
    row.update({field: value}, evidence_sha256=digest(path.read_bytes()))
    originals, gaps, received = retained_originals(
        row, archive_roots=[tmp_path], verify=True
    )
    assert gaps and received is None
    result = evidence_report(
        dict(originals=originals), verify=True, local_roots=[tmp_path]
    )
    assert result["originals"][0]["verification"] == "record_binding_unverified"


@pytest.mark.parametrize(
    "tamper",
    [
        "market",
        "code",
        "operation",
        "period",
        "request_wire",
        "response_wire",
        "projection",
        "clock",
        "duplicate_date",
    ],
)
def test_bad_retained_protocol_never_erases_published_row(tmp_path, tamper):
    row, doc, path = archive(tmp_path)
    if tamper in {"market", "code", "operation", "period"}:
        doc["request"][tamper] = {
            "market": 0,
            "code": "999998",
            "operation": "GetKline",
            "period": 5,
        }[tamper]
    elif tamper in {"request_wire", "response_wire"}:
        wire = bytearray(b64decode(doc[tamper]))
        wire[1 if tamper == "request_wire" else 5] ^= 1
        doc[tamper] = b64encode(wire).decode()
    elif tamper == "projection":
        doc["source_projection"]["List"][1]["Close"] += 1
    elif tamper == "clock":
        doc["requested_at"] = "2042-06-09T07:12:00.123456790Z"
    else:
        doc["source_projection"]["List"][1]["Time"] = doc["source_projection"]["List"][
            0
        ]["Time"]
    path.write_text(json.dumps(doc))
    fact = cli.lookup(Connection([row]), args_for(tmp_path))
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert (
        report["state"] == "found" and report["business_row"]["close"] == row["close"]
    )
    assert report["evidence_gaps"]
    assert all(o["verification"] != "verified" for o in report["originals"])


def test_retained_read_through_without_ingest_publication_is_normal(
    tmp_path, monkeypatch, capsys
):
    row, _, _ = archive(
        tmp_path, version="read-through:17:32", modern=False, kind="jsonl"
    )
    conn = Connection([row])
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(conn))
    argv = [
        "--as-of",
        PUBLISHED.isoformat(),
        "--verify-originals",
        "--archive-root",
        str(tmp_path),
        "index-bars",
        ID,
        "1d",
        str(DAY),
        "--tdx-index-roster-schema",
        SCHEMA,
        "--revision",
        "read-through:17:32",
        "--release-id",
        row["release_id"],
    ]
    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["publication_id"] == row["release_id"]
    assert report["publication"] == {
        "kind": "retained_release",
        "release_id": row["release_id"],
        "visible_at": str(row["available_at"]),
    }
    assert report["observation_release"]["release_id"] == row["release_id"]
    assert report["evidence_gaps"] == [] and report["provider_requests"] == 0
    row["source_version"] = "read-through:18:32"
    assert cli.lookup(conn, args_for(tmp_path))["evidence_gaps"] == [
        "index_original_read_through_request"
    ]


def test_root_missing_relative_roots_and_unsafe_files(tmp_path):
    row, _, path = archive(tmp_path)
    report = cli.lookup(Connection([row]), args_for())
    assert report["business_row"]["close"] == row["close"]
    assert report["evidence_gaps"] == ["archive_root_not_admitted"]
    row["evidence_ref"] = path.name
    assert cli.lookup(Connection([row]), args_for(tmp_path))["evidence_gaps"] == [
        "immutable_archive_root_missing"
    ]
    conn = Connection([row])
    conn.events[0]["evidence_root"] = str(tmp_path)
    assert cli.lookup(conn, args_for(tmp_path))["evidence_gaps"] == []
    inside = tmp_path / "allowed"
    inside.mkdir()
    link = inside / "capture.json"
    link.symlink_to(path)
    row["evidence_ref"] = str(link)
    assert retained_originals(row, archive_roots=[inside], verify=True)[1] == [
        "archive_root_not_admitted"
    ]
    fifo = tmp_path / "fifo"
    import os

    os.mkfifo(fifo)
    row["evidence_ref"] = str(fifo)
    assert retained_originals(row, archive_roots=[tmp_path], verify=True)[1] == [
        "index_original_regular_file_required"
    ]


def test_optional_evidence_failure_preserves_business_fact(tmp_path):
    row, _, _ = archive(tmp_path)
    conn = Connection([row])
    conn.metadata_error = True
    result = cli.lookup(conn, args_for(tmp_path))
    public = index_kline.public_row(row)
    assert {key: result["business_row"][key] for key in public} == public
    for key in ("period", "slot", "source_date", "week_end", "is_complete"):
        assert result["business_row"][key] == row[key]
    assert result["publication"] is None
    assert "source_publication_receipt_unavailable" in result["evidence_gaps"]
    assert "synthetic private error" not in json.dumps(result, default=str)


def test_legacy_identity_and_unsupported_period_or_binding_are_explicit(tmp_path):
    row, _, _ = archive(tmp_path, version="synthetic-legacy")
    row.update(identity_snapshot="directory-old", identity_verified_at=PUBLISHED)
    conn = Connection([row])
    conn.legacy = True
    assert cli.lookup(conn, args_for(tmp_path))["evidence_gaps"] == []
    args = args_for(tmp_path)
    args.tdx_index_roster_schema = None
    selected = cli.lookup(conn, args)
    assert selected["key"]["slot"] == DAY
    assert selected["business_row"]["source_date"] == row["source_date"]
    assert selected["identity"]["qualification"] == "audited_legacy_attribution"
    conn.view_schemas = []
    with pytest.raises(ContractError, match="public_binding_required"):
        cli.lookup(conn, args)
    conn.view_schemas = [SCHEMA, "different_candidate"]
    with pytest.raises(ContractError, match="public_binding_required"):
        cli.lookup(conn, args)
    with pytest.raises(SystemExit):
        cli.parser().parse_args(
            ["--as-of", PUBLISHED.isoformat(), "index-bars", ID, "1m", str(DAY)]
        )
    with pytest.raises(SystemExit):
        cli.parser().parse_args(
            ["--as-of", PUBLISHED.isoformat(), "index-bars", "009999", "1d", str(DAY)]
        )


def stream_files(tmp_path, row, doc, *, extended=False, label=None):
    wire = tmp_path / "wire.jsonl"
    setup_request = request_wire(None, 0)
    setup_response = (
        bytes.fromhex("b1cb7400")
        + bytes(6)
        + b"\x0d\x00"
        + struct.pack("<HH", 1, 1)
        + b"\0"
    )
    query = setup_request + b64decode(doc["request_wire"])
    response = setup_response + b64decode(doc["response_wire"])
    chunks = [
        ("request", "requested_at", query[:13]),
        ("request", "requested_at", query[13:]),
        ("response", "received_at", response[:23]),
        ("response", "received_at", response[23:]),
    ]
    wire.write_bytes(
        b"\n".join(
            json.dumps(
                dict(
                    direction=direction,
                    at=doc[clock],
                    data=b64encode(chunk).decode(),
                    bytes=len(chunk),
                )
            ).encode()
            for direction, clock, chunk in chunks
        )
    )
    operation = label or ("ExBars" if extended else "GetIndex") + (
        "Week" if doc["request"]["period"] == 5 else "Day"
    )
    (tmp_path / "sdk.stdout").write_text(
        json.dumps(
            dict(operation=operation, at=RAW_CLOCK, result=doc["source_projection"])
        )
    )
    (tmp_path / "origin.json").write_text(
        json.dumps(
            dict(
                sdk="2a9000681f5a9896ea98e4de8bc4904f1dce78ba",
                exit=0,
                started=doc["requested_at"],
                mdftime=doc["completed_at"],
            )
        )
    )
    row["evidence_ref"] = str(wire) + "#quote-response"
    return query, response, setup_request, setup_response


@pytest.mark.parametrize("extended", [False, True])
def test_retained_tcp_stream_and_companions(tmp_path, extended):
    row, doc, _ = archive(tmp_path, extended=extended, compressed=False)
    query, response, setup_request, setup_response = stream_files(
        tmp_path, row, doc, extended=extended
    )
    report = evidence_report(
        cli.lookup(Connection([row]), args_for(tmp_path)),
        verify=True,
        local_roots=[tmp_path],
    )
    assert report["evidence_gaps"] == []
    assert len(report["originals"]) == 3
    assert all(o["verification"] == "verified" for o in report["originals"])
    selector = report["originals"][0]["selector"]
    assert selector["response_wire_lines"] == [3, 4]
    assert selector["request_wire_lines"] == [2]
    assert selector["frame_byte_range"] == [len(setup_response), len(response)]
    assert selector["request_stream_byte_range"] == [len(setup_request), len(query)]
    assert selector["frame_coordinate"] == "reassembled_response_stream"


def test_unqualified_activity_cannot_be_invented(tmp_path):
    row, _, _ = archive(tmp_path)
    row.update(units=STANDARD_PRICE_ONLY, volume=None, amount=None)
    assert cli.lookup(Connection([row]), args_for(tmp_path))["evidence_gaps"] == []
    row["volume"] = Decimal(300)
    assert cli.lookup(Connection([row]), args_for(tmp_path))["evidence_gaps"] == [
        "index_original_values"
    ]


@pytest.mark.parametrize("extended", [False, True])
def test_publication_boundary_for_each_source(tmp_path, extended):
    row, _, _ = archive(tmp_path, extended=extended)
    conn = Connection([row])
    pin = ("--revision", VERSION, "--release-id", row["release_id"])
    assert cli.lookup(conn, args_for(tmp_path, *pin, as_of=PUBLISHED - TICK)) is None
    assert cli.lookup(conn, args_for(tmp_path, *pin))["evidence_gaps"] == []


@pytest.mark.parametrize(
    "mismatch", ["identity", "version", "digest", "raw_clock", "ambiguous", "period"]
)
@pytest.mark.parametrize("period", ["1d", "1w"])
def test_immutable_event_cannot_borrow_current_directory_root(
    tmp_path, mismatch, period
):
    row, _, path = archive(
        tmp_path,
        extended=True,
        period=5 if period == "1w" else 9,
        days=(DAY - timedelta(days=7), DAY),
    )
    if period == "1w":
        row.update(period="1w", week_end=DAY + timedelta(days=4), is_complete=False)
    row["evidence_ref"] = path.name
    conn = Connection([row])
    event = conn.events[0]
    event["evidence_root"] = str(tmp_path)
    if mismatch == "identity":
        event["official_id"] = OTHER
    elif mismatch == "version":
        event["source_version"] = "directory-current"
    elif mismatch == "digest":
        event["evidence_sha256"] = "0" * 64
    elif mismatch == "raw_clock":
        event["observation"]["observed_at"] = RAW_CLOCK.replace("789", "788")
    elif mismatch == "period":
        event["period"] = "1d" if period == "1w" else "1w"
    else:
        conn.events.append(dict(event, event_id="second-event"))
    fact = cli.lookup(conn, args_for(tmp_path, period=period))
    public = index_kline.public_row(row)
    assert {key: fact["business_row"][key] for key in public} == public
    for key in ("period", "slot", "source_date", "week_end", "is_complete"):
        assert fact["business_row"][key] == row[key]
    assert fact["evidence_gaps"]
    assert all(o["record_binding"] != "matched" for o in fact["originals"])


@pytest.mark.parametrize(
    "tamper", ["projection", "wire_route", "wire_price", "rounded_price"]
)
def test_extended_native_values_and_route_are_verified(tmp_path, tamper):
    row, doc, path = archive(tmp_path, extended=True, compressed=False)
    if tamper == "projection":
        doc["source_projection"][1]["amount"] += 1
    elif tamper == "rounded_price":
        row["open"] = Decimal("1.1")
    else:
        key = "request_wire" if tamper == "wire_route" else "response_wire"
        raw = bytearray(b64decode(doc[key]))
        raw[12 if tamper == "wire_route" else 16 + 20 + 32 + 4] ^= 1
        doc[key] = b64encode(raw).decode()
    path.write_text(json.dumps(doc))
    # Even admitting the modified archive's file digest cannot prove its row.
    row["evidence_sha256"] = digest(path.read_bytes())
    result = cli.lookup(Connection([row]), args_for(tmp_path))
    assert result["evidence_gaps"]
    assert result["originals"][0]["record_binding"] != "matched"


def test_legacy_directory_requires_one_exact_capture(tmp_path):
    row, _, path = archive(tmp_path, modern=False, version="synthetic-legacy")
    job = tmp_path / "sh009999-17-main"
    job.mkdir()
    retained = job / "capture.jsonl"
    retained.write_bytes(path.read_bytes() + b"\n")
    row["evidence_ref"] = str(tmp_path)
    assert cli.lookup(Connection([row]), args_for(tmp_path))["evidence_gaps"] == []
    duplicate = tmp_path / "sh009999-18-main"
    duplicate.mkdir()
    (duplicate / "capture.jsonl").write_bytes(retained.read_bytes())
    assert cli.lookup(Connection([row]), args_for(tmp_path))["evidence_gaps"] == [
        "original_record_binding_ambiguous"
    ]


def test_cli_gap_and_not_available_exit_codes(tmp_path, monkeypatch, capsys):
    row, _, _ = archive(tmp_path)
    conn = Connection([row])
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(conn))
    argv = [
        "--as-of",
        PUBLISHED.isoformat(),
        "--verify-originals",
        "index-bars",
        ID,
        "1d",
        str(DAY),
        "--tdx-index-roster-schema",
        SCHEMA,
    ]
    assert cli.main(argv) == 3
    assert json.loads(capsys.readouterr().out)["state"] == "found"
    argv += ["--release-id", "0" * 64]
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {"state": "not_available"}
    implicit = ["--as-of", PUBLISHED.isoformat(), "index-bars", ID, "1d", str(DAY)]
    assert cli.main(implicit) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "found"
    conn.view_schemas = []
    with pytest.raises(SystemExit) as error:
        cli.main(implicit)
    assert error.value.code == 2


def test_metadata_only_never_opens_archives_and_quote_id_is_not_official(
    tmp_path, monkeypatch
):
    row, _, _ = archive(tmp_path)
    args = args_for(tmp_path)
    args.verify_originals = False

    def forbidden(*args, **kwargs):
        pytest.fail("metadata-only index lookup opened an archive")

    monkeypatch.setattr(
        "market_data_foundation.historical.lineage_market_index_originals._read",
        forbidden,
    )
    business = cli.lookup(Connection([row]), args)["business_row"]
    public = index_kline.public_row(row)
    assert {key: business[key] for key in public} == public
    with pytest.raises(ContractError, match="official_id_not_exact"):
        cli.lookup(Connection([row]), args_for(tmp_path, official_id=STANDARD))


def test_existing_commands_are_preserved():
    for argv in [
        ("stock-bars", "SH", "605999", str(DAY)),
        ("stock-roster", "SH", "605999"),
        ("calendar-day", str(DAY)),
        ("macro", "cpi", "synthetic", "2042-06"),
        ("retail", "2042-06", "44X72", "SM"),
    ]:
        assert (
            cli.parser().parse_args(["--as-of", PUBLISHED.isoformat(), *argv]).asset
            == argv[0]
        )
