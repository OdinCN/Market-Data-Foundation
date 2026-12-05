"""Synthetic ordinary directory contract, public selection and offline evidence."""

import copy
import json
import os
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_market_board as lineage
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli

SCHEMA = "mdf_p3_canonical_kernel_r1_board_fixture"
JOB = "00000000-1111-2222-3333-444444444444"
VERSION = "tdx-live-sector-list-" + JOB
NEWER = "tdx-live-sector-list-00000000-1111-2222-3333-555555555555"
CODE, ID, LEGACY = "889991", "tdx:board:sh:889991", "tdx:industry:tdxhy.tdx:889991"
AVAILABLE = datetime(2043, 5, 6, 1, 2, 4, 123456, UTC)
RECEIVED_RAW = "2043-05-06T01:02:03.123456789Z"
RECEIVED = datetime(2043, 5, 6, 1, 2, 3, 123457, UTC)
TICK = timedelta(microseconds=1)
PEER = "synthetic-peer:7709"


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("ordinary directory lineage must remain offline")

    for name in ("connect", "garage_reader"):
        monkeypatch.setattr(cli, name, forbidden)
    monkeypatch.setattr("psycopg.connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)


def args(*extra, verify=True, cutoff=AVAILABLE):
    return cli.parser().parse_args(
        [
            "--as-of",
            cutoff.isoformat(),
            *(["--verify-originals"] if verify else []),
            "board-record",
            "directory",
            CODE,
            "--revision",
            VERSION,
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
        if "pg_catalog.pg_proc" in text:
            assert params == ("mdf_sector.members_at(timestamptz,text,date,text)",)
            rows = conn.bindings
        elif ".board_release_at" in text:
            if conn.selection_error:
                raise conn.selection_error
            cutoff, observed, pin = params
            candidates = []
            for version, release in conn.releases.items():
                if (
                    pin not in (None, version)
                    or release["classification_date"] > observed
                ):
                    continue
                eligible = [
                    d
                    for d in conn.decisions[version]
                    if d["decided_at"] <= cutoff
                    and d["usable_at"] <= cutoff
                    and (d["effective_at"] is None or d["effective_at"] <= cutoff)
                ]
                eligible.sort(key=lambda d: (d["decided_at"], d["publication_id"]))
                published = [
                    d["usable_at"] for d in eligible if d["decision"] == "publish"
                ]
                if (
                    eligible
                    and published
                    and eligible[-1]["decision"] in {"publish", "restore"}
                ):
                    candidates.append(dict(release, available_at=min(published)))
            rows = sorted(
                candidates,
                key=lambda r: (r["available_at"], r["version_id"]),
                reverse=True,
            )[:1]
        elif "i.code=%(code)s" in text:
            conn.business_read = True
            rows = [
                copy.deepcopy(r)
                for r in conn.members[params["version"]]
                if r["native_code"] == params["code"]
                and params["identity"] in (None, r["sector_id"], r["legacy_id"])
            ][:2]
        else:
            assert conn.business_read and conn.depth >= 1
            if conn.metadata_error:
                raise conn.metadata_error
            assert params["version"] == VERSION
            if "i.evidence" in text:
                assert params["identity"] == ID
                rows = [copy.deepcopy(conn.detail)]
            elif ".board_decision" in text:
                assert "d.decided_at<=%(cutoff)s" in text
                assert "d.usable_at<=%(cutoff)s" in text
                assert "d.effective_at<=%(cutoff)s" in text
                rows = [copy.deepcopy(conn.context)]
            elif ".board_original" in text:
                rows = copy.deepcopy(conn.originals)
            else:
                raise AssertionError(text)
        self.rows = rows
        return self

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class Connection:
    def __init__(self, member, detail, context, originals):
        self.members = {VERSION: [member], NEWER: [dict(member, name="较新样本")]}
        self.detail, self.context, self.originals = detail, context, originals
        self.releases = {
            v: dict(
                version_id=v,
                classification_date=at.date(),
                source_at=None,
                received_at=RECEIVED,
                available_at=at,
                mode="live",
            )
            for v, at in ((VERSION, AVAILABLE), (NEWER, AVAILABLE + timedelta(days=1)))
        }
        self.decisions = {
            v: [
                dict(
                    publication_id=v + "-publication",
                    decision="publish",
                    decided_at=r["available_at"],
                    usable_at=r["available_at"],
                    effective_at=None,
                )
            ]
            for v, r in self.releases.items()
        }
        self.bindings = [
            dict(prosrc=f'SELECT * FROM "{SCHEMA}".board_release_at($1,$3,$4)')
        ]
        self.selection_error = self.metadata_error = None
        self.queries, self.depth, self.rollbacks, self.business_read = [], 0, 0, False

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
        self.queries.append((query, params))
        assert query.startswith(("SET TRANSACTION", "SELECT to_regclass"))
        return self

    def fetchone(self):
        return ("installed",)


def frame(sent, body, *, compressed=True):
    payload = zlib.compress(body) if compressed else body
    header = bytearray(16)
    header[:4] = bytes.fromhex("b1cb7400")
    header[4] = 0x1C if compressed else 0x0C
    header[5:9], header[10:12] = sent[1:5], sent[10:12]
    struct.pack_into("<HH", header, 12, len(payload), len(body))
    return bytes(header) + payload


def fixture(tmp_path, *, compressed=True, setup=True):
    root = tmp_path / "sector-list" / JOB
    (root / "0").mkdir(parents=True)
    config = (
        "邻居板块|889990|2|1|1|T990102\r\n合成板块|889991|2|1|1|T990101\r\n".encode(
            "gb18030"
        )
    )
    nodes = (
        "#TDXNHY\r\nT99|合成大类\r\nT9901|合成父类\r\n"
        "T990101|合成板块\r\nT990102|邻居板块\r\n"
        "#TDXRSHY\r\nX990101|另体系同名\r\n"
    ).encode("gb18030")
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("tdxzs3.cfg", config)
        archive.writestr("incon.dat", nodes)
        archive.writestr("unrelated.dat", b"never read me")
    zipped = buffer.getvalue()
    common = dict(
        peer=PEER,
        success=True,
        period=9,
        requested_at="2043-05-06T01:02:02.000000001Z",
        received_at=RECEIVED_RAW,
    )
    sent = bytearray(120)
    sent[0], sent[5] = 0x0C, 1
    struct.pack_into("<I", sent, 1, 1)
    struct.pack_into("<HHHII", sent, 6, 110, 110, 0x06B9, 0, 30000)
    sent[20:] = b"zhb.zip".ljust(100, b"\0")
    archive_capture = dict(
        common,
        operation="GetConfigFile",
        market=0,
        code="zhb.zip",
        start=0,
        count=0,
        request_wire_writes=1,
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(
            frame(sent, struct.pack("<I", len(zipped)) + zipped)
        ).decode(),
        source_projection=b64encode(zipped).decode(),
    )
    # A second row with the SAME NAME is intentionally present. Only Code may
    # select the business row, and both projection and native bytes must agree.
    rows = [dict(Code="889990", Name="合成板块"), dict(Code=CODE, Name="合成板块")]
    body = struct.pack("<H", len(rows)) + b"".join(
        r["Code"].encode()
        + bytes(2)
        + r["Name"].encode("gbk").ljust(8, b"\0")
        + bytes(13)
        for r in rows
    )
    sent = request_wire(SimpleNamespace(operation="GetCode", market=1, start=0), 7)
    response = frame(sent, body, compressed=compressed)
    if setup:
        response = (
            bytes.fromhex("b1cb7400") + bytes(6) + b"\x0d\0" + bytes(4) + response
        )
    capture = dict(
        common,
        operation="GetCode",
        market=1,
        code="",
        start=0,
        count=1000,
        request_wire_writes=1,
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=dict(Count=2, List=rows),
    )
    member = dict(
        sector_id=ID,
        native_code=CODE,
        legacy_id=LEGACY,
        name="合成板块",
        category="industry",
        taxonomy="ordinary",
        level=3,
        quote_code="sh" + CODE,
        quote_state="NATIVE_CODE",
    )
    detail = dict(
        evidence=dict(
            source_type="2",
            source_subtype="1",
            source_flag="1",
            source_ref="T990101",
            config_line=2,
            directory_name="合成板块",
        ),
        memberships=["all:ordinary_detail", "industry:ordinary_detail"],
        node=dict(
            taxonomy="ordinary",
            ref="T990101",
            name="合成板块",
            parent="T9901",
            level=3,
            line=4,
        ),
    )
    context = dict(
        publication_id=VERSION + "-publication",
        decision="publish",
        decided_at=AVAILABLE,
        usable_at=AVAILABLE,
        effective_at=None,
        content_digest="a" * 64,
        provenance=dict(artifact=str(root), peer=PEER),
        originals={},
        archive_sha256=digest(zipped),
        archive_members={"tdxzs3.cfg": digest(config), "incon.dat": digest(nodes)},
    )
    conn = Connection(member, detail, context, [])
    conn.root, conn.events = root, [dict(operation="connect"), archive_capture, capture]
    (root / "zhb.zip").write_bytes(zipped)
    write_capture(conn)
    refresh_originals(conn)
    return conn


def write_capture(conn, *, sync_requests=True):
    (conn.root / "0/capture.jsonl").write_bytes(
        b"".join(
            json.dumps(c, ensure_ascii=False).encode() + b"\r\n" for c in conn.events
        )
    )
    if sync_requests:
        conn.context["provenance"]["requests"] = [
            {
                k: c[k]
                for k in (
                    "operation",
                    "code",
                    "start",
                    "count",
                    "market",
                    "requested_at",
                    "received_at",
                )
            }
            | dict(
                raw_sha256=digest(
                    json.dumps(
                        c,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode()
                )
            )
            for c in conn.events
            if c.get("operation") != "connect"
        ]
    if conn.originals:
        refresh_originals(conn)


def refresh_originals(conn):
    conn.originals = [
        dict(locator=str(p), sha256=digest(p.read_bytes()))
        for p in (
            conn.root / "0/capture.jsonl",
            conn.root / "zhb.zip",
        )
    ]
    conn.context["originals"] = {o["locator"]: o["sha256"] for o in conn.originals}


def lookup(conn, tmp_path, **options):
    parsed = args(**options)
    parsed.archive_root = [tmp_path]
    return lineage.lookup(conn, parsed)


@pytest.mark.parametrize("compressed,setup", [(False, False), (True, True)])
def test_exact_public_fact_and_independent_original_roles(
    tmp_path, compressed, setup, monkeypatch
):
    conn = fixture(tmp_path, compressed=compressed, setup=setup)
    opened = []
    original_open = ZipFile.open

    def tracked_open(self, info, *a, **kw):
        opened.append(info.filename)
        return original_open(self, info, *a, **kw)

    monkeypatch.setattr(ZipFile, "open", tracked_open)
    monkeypatch.setattr(
        ZipFile, "extract", lambda *a, **kw: pytest.fail("no extraction")
    )
    monkeypatch.setattr(
        ZipFile, "extractall", lambda *a, **kw: pytest.fail("no extraction")
    )
    fact = lookup(conn, tmp_path, cutoff=AVAILABLE + timedelta(days=2))
    assert fact["revision"] == VERSION
    assert fact["key"] == dict(code=ID)
    assert fact["available_at"] == AVAILABLE and fact["observed_at"] is None
    assert fact["received_at"] == RECEIVED
    assert fact["directory_row"]["taxonomy"] == "ordinary"
    assert fact["directory_row"]["memberships"] == [
        "all:ordinary_detail",
        "industry:ordinary_detail",
    ]
    assert fact["evidence_gaps"] == []
    assert opened == ["tdxzs3.cfg", "incon.dat"]
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert [o["verification"] for o in report["originals"]] == ["verified", "verified"]
    capture, archive = report["originals"]
    assert capture["proves_fields"] != archive["proves_fields"]
    selector = capture["selector"]
    assert selector["json_pointer"] == "/source_projection/List/1"
    assert selector["code_json_pointer"].endswith("/1/Code")
    assert selector["name_json_pointer"].endswith("/1/Name")
    assert selector["line_number"] == 3
    assert selector["persisted_request_ordinal"] == 1
    assert (
        selector["persisted_receipt_sha256"]
        == conn.context["provenance"]["requests"][1]["raw_sha256"]
    )
    assert selector["persisted_receipt_digest_basis"] == "canonical_json"
    assert selector["batch_received_at_raw"] == RECEIVED_RAW
    raw = (conn.root / "0/capture.jsonl").read_bytes()
    start, end = selector["receipt_file_byte_range"]
    assert raw[start:end] == raw.splitlines(keepends=True)[2]
    assert raw[start:end].endswith(b"\r\n")
    assert json.loads(raw[start:end])["source_projection"]["List"][1]["Code"] == CODE
    assert selector["business_row_locator"] == f"board_item/{VERSION}/{ID}"
    assert archive["selector"]["config_line"] == 2
    assert archive["selector"]["batch_received_at_raw"] == RECEIVED_RAW
    assert archive["selector"]["node_line"] == 4
    assert archive["selector"]["node"]["parent"] == "T9901"
    assert fact["snapshot_summary"]["sha256"] not in [
        o["sha256"] for o in report["originals"]
    ]


def test_public_history_boundary_withdrawal_restore_and_no_fallback(tmp_path):
    conn = fixture(tmp_path)
    assert lookup(conn, tmp_path, cutoff=AVAILABLE - TICK) is None
    assert lookup(conn, tmp_path)["available_at"] == AVAILABLE
    parsed = args()
    parsed.revision, parsed.archive_root = None, [tmp_path]
    assert lineage.lookup(conn, parsed)["revision"] == VERSION
    withdraw = AVAILABLE + timedelta(hours=1)
    restore = withdraw + timedelta(hours=1)
    conn.decisions[VERSION].extend(
        [
            dict(
                publication_id="withdraw",
                decision="withdraw",
                decided_at=withdraw,
                usable_at=withdraw,
                effective_at=None,
            ),
            dict(
                publication_id="restore",
                decision="restore",
                decided_at=restore,
                usable_at=restore,
                effective_at=None,
            ),
        ]
    )
    assert lookup(conn, tmp_path, cutoff=withdraw) is None
    conn.context.update(conn.decisions[VERSION][-1])
    fact = lookup(conn, tmp_path, cutoff=restore)
    assert fact["publication_details"]["decision"] == "restore"
    assert fact["available_at"] == AVAILABLE
    conn.members[NEWER] = []
    parsed = args(cutoff=AVAILABLE + timedelta(days=2))
    parsed.revision = None
    assert lineage.lookup(conn, parsed) is None
    assert lookup(conn, tmp_path, cutoff=parsed.as_of)["revision"] == VERSION


@pytest.mark.parametrize(
    "category,taxonomy,kind",
    [
        ("industry", "research", "12"),
        ("concept", "tdx", "4"),
        ("style", "tdx", "5"),
        ("region", "tdx", "3"),
    ],
)
def test_existing_nonstatistical_classifications_use_only_needed_members(
    tmp_path, monkeypatch, category, taxonomy, kind
):
    conn = fixture(tmp_path)
    path = conn.root / "zhb.zip"
    with ZipFile(path) as archive:
        config = archive.read("tdxzs3.cfg").decode("gb18030")
    ref = "X990101" if category == "industry" else "0"
    config = config.replace("|2|1|1|T990101", f"|{kind}|1|1|{ref}").encode("gb18030")
    nodes = "#TDXRSHY\r\nX99|合成大类\r\nX9901|合成父类\r\nX990101|合成板块\r\n".encode(
        "gb18030"
    )
    member = conn.members[VERSION][0]
    member.update(
        category=category,
        taxonomy=taxonomy,
        level=3 if category == "industry" else None,
    )
    namespace = "tdxhy.sw" if category == "industry" else "tdx"
    member["legacy_id"] = f"tdx:{category}:{namespace}:{CODE}"
    conn.detail["evidence"].update(source_type=kind, source_ref=ref)
    conn.detail["memberships"] = [
        "industry:research_l3" if category == "industry" else category
    ]
    if category == "industry":
        conn.detail["node"].update(taxonomy=taxonomy, ref=ref, parent="X9901")
    else:
        conn.detail["node"] = None
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr("tdxzs3.cfg", config)
        archive.writestr("incon.dat", nodes)
    raw = buffer.getvalue()
    path.write_bytes(raw)
    conn.context["archive_sha256"] = digest(raw)
    conn.context["archive_members"] = {
        "tdxzs3.cfg": digest(config),
        "incon.dat": digest(nodes),
    }
    event = conn.events[1]
    event["source_projection"] = b64encode(raw).decode()
    event["response_wire"] = b64encode(
        frame(b64decode(event["request_wire"]), struct.pack("<I", len(raw)) + raw)
    ).decode()
    write_capture(conn)
    original_open, opened = ZipFile.open, []

    def tracked(self, info, *a, **kw):
        opened.append(info.filename)
        return original_open(self, info, *a, **kw)

    monkeypatch.setattr(ZipFile, "open", tracked)
    fact = lookup(conn, tmp_path)
    assert fact["evidence_gaps"] == []
    assert all(o["record_binding"] == "matched" for o in fact["originals"])
    assert opened == ["tdxzs3.cfg"] + (["incon.dat"] if category == "industry" else [])
    assert fact["directory_row"]["category"] == category


def test_identity_ambiguity_requires_exact_business_id_and_statistics_are_rejected(
    tmp_path,
):
    conn = fixture(tmp_path)
    conn.members[VERSION].append(
        dict(
            conn.members[VERSION][0], sector_id="tdx:board:sh:889990", legacy_id="other"
        )
    )
    with pytest.raises(ContractError, match="code_ambiguous_use_sector_id"):
        lookup(conn, tmp_path)
    parsed = args("--sector-id", ID)
    parsed.archive_root = [tmp_path]
    assert lineage.lookup(conn, parsed)["key"] == dict(code=ID)
    for identity in (ID, LEGACY, "sh" + CODE):
        parsed = args()
        parsed.code, parsed.archive_root = identity, [tmp_path]
        assert lineage.lookup(conn, parsed)["key"] == dict(code=ID)
    parsed.code = "889992"
    assert lineage.lookup(conn, parsed) is None
    conn.members[VERSION] = [
        dict(conn.members[VERSION][0], category="statistics", taxonomy="statistics")
    ]
    with pytest.raises(ContractError, match="ordinary_identity_required"):
        lookup(conn, tmp_path)


@pytest.mark.parametrize(
    "damage",
    [
        "same_name_wrong_code",
        "duplicate_code",
        "market",
        "name",
        "wire_name",
        "wire_code",
        "route",
        "taxonomy",
        "node_parent",
        "config_line",
        "source_type",
        "batch_clock",
        "receipt_after_publication",
        "nanosecond_clock",
        "peer",
        "digest",
        "archive_link",
        "config_node",
        "directory_name",
    ],
)
def test_hash_alone_never_claims_a_row_and_facts_survive(tmp_path, damage):
    conn = fixture(tmp_path)
    event = conn.events[2]
    if damage == "same_name_wrong_code":
        event["source_projection"]["List"][1]["Code"] = "889992"
    elif damage == "duplicate_code":
        event["source_projection"]["List"][0]["Code"] = CODE
    elif damage in {"market", "name", "peer"}:
        if damage == "name":
            event["source_projection"]["List"][1]["Name"] = "别的板块"
        else:
            event[damage] = 0 if damage == "market" else "other-peer"
    elif damage in {"wire_name", "wire_code"}:
        # Replace the stream with an uncompressed, validly framed conflicting row.
        body = bytearray(2 + 29 * 2)
        struct.pack_into("<H", body, 0, 2)
        for n, code in enumerate(("889990", CODE)):
            body[2 + n * 29 : 8 + n * 29] = code.encode()
            body[10 + n * 29 : 18 + n * 29] = "合成板块".encode("gbk")
        if damage == "wire_code":
            body[31:37] = b"889992"
        else:
            body[39:47] = "另一板块".encode("gbk")
        sent = b64decode(event["request_wire"])
        event["response_wire"] = b64encode(frame(sent, body, compressed=False)).decode()
    elif damage == "route":
        conn.members[VERSION][0]["quote_code"] = "sz" + CODE
    elif damage == "taxonomy":
        conn.members[VERSION][0]["taxonomy"] = "research"
    elif damage == "node_parent":
        conn.detail["node"]["parent"] = "T9902"
    elif damage in {"config_line", "source_type", "directory_name"}:
        conn.detail["evidence"][damage] = {
            "config_line": 1,
            "source_type": "12",
            "directory_name": "错误",
        }[damage]
    elif damage == "batch_clock":
        conn.releases[VERSION]["received_at"] -= TICK
    elif damage == "receipt_after_publication":
        event["received_at"] = (AVAILABLE + TICK).isoformat()
    elif damage == "nanosecond_clock":
        event["requested_at"] = "2043-05-06T01:02:03.123456790Z"
    elif damage == "archive_link":
        conn.context["archive_sha256"] = "b" * 64
    elif damage == "config_node":
        conn.detail["node"]["taxonomy"] = "research"
    write_capture(conn)
    if damage == "digest":
        (conn.root / "0/capture.jsonl").write_bytes(b"modified")
    fact = lookup(conn, tmp_path)
    assert fact["revision"] == VERSION and fact["directory_row"]["name"] == "合成板块"
    assert fact["evidence_gaps"]
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert any(o["verification"] != "verified" for o in report["originals"])


def test_locator_only_never_opens_files_and_missing_root_keeps_business_fact(
    tmp_path, monkeypatch
):
    conn = fixture(tmp_path)
    with monkeypatch.context() as patch:

        def forbidden(*a, **kw):
            pytest.fail("locator mode opened an original")

        patch.setattr("builtins.open", forbidden)
        patch.setattr("os.open", forbidden)
        patch.setattr(Path, "open", forbidden)
        patch.setattr(Path, "stat", forbidden)
        fact = lookup(conn, tmp_path, verify=False)
        report = evidence_report(fact)
    assert all(o["verification"] == "not_checked" for o in report["originals"])
    assert not fact["evidence_gaps"]
    rejected = lineage.lookup(conn, args())
    assert rejected["directory_row"] == fact["directory_row"]
    assert rejected["evidence_gaps"] == ["locator_not_admitted"]
    (conn.root / "zhb.zip").unlink()
    assert "original_unavailable" in lookup(conn, tmp_path)["evidence_gaps"]


@pytest.mark.parametrize("kind", ["fifo", "directory", "budget", "symlink"])
def test_bounded_ordinary_files_and_admitted_real_paths(tmp_path, kind):
    conn = fixture(tmp_path)
    path = conn.root / "zhb.zip"
    raw = path.read_bytes()
    path.unlink()
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "budget":
        with path.open("wb") as stream:
            stream.truncate(2 * 1024**2 + 1)
    else:
        outside = tmp_path / "outside.zip"
        outside.write_bytes(raw)
        path.symlink_to(outside)
    fact = lookup(conn, conn.root)
    expected = {
        "budget": "original_budget_exceeded",
        "symlink": "locator_not_admitted",
    }.get(kind, "original_regular_file_required")
    assert expected in fact["evidence_gaps"]
    assert fact["directory_row"]["name"] == "合成板块"


@pytest.mark.parametrize(
    "damage", ["path", "unsupported", "version", "sha", "missing", "duplicates"]
)
def test_persisted_metadata_cannot_drift_or_substitute_whole_file_digest(
    tmp_path, damage
):
    conn = fixture(tmp_path)
    if damage in {"path", "unsupported"}:
        old = conn.root / "zhb.zip"
        path = conn.root / (
            "elsewhere/zhb.zip" if damage == "path" else "classification.bin"
        )
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(old.read_bytes())
        conn.originals[1]["locator"] = str(path)
        conn.context["originals"] = {o["locator"]: o["sha256"] for o in conn.originals}
    elif damage == "version":
        conn.context["provenance"]["artifact"] = str(
            conn.root.with_name("different-job")
        )
    elif damage == "sha":
        conn.context["originals"][str(conn.root / "zhb.zip")] = "b" * 64
    elif damage == "missing":
        conn.originals.clear()
    else:
        conn.originals.append(copy.deepcopy(conn.originals[1]))
    fact = lookup(conn, tmp_path)
    assert fact["evidence_gaps"] and fact["key"] == dict(code=ID)
    assert (
        not all(o["record_binding"] == "matched" for o in fact["originals"])
        or not fact["originals"]
    )


@pytest.mark.parametrize(
    "damage",
    [
        "traversal",
        "duplicate",
        "bomb",
        "members",
        "member_path",
        "config_work",
        "line_work",
        "symlink",
    ],
)
def test_zip_admission_and_work_budgets_without_extracting(tmp_path, damage):
    conn = fixture(tmp_path)
    path = conn.root / "zhb.zip"
    with ZipFile(path) as source:
        config, nodes = source.read("tdxzs3.cfg"), source.read("incon.dat")
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        if damage == "traversal":
            archive.writestr("../tdxzs3.cfg", config)
        elif damage == "duplicate":
            archive.writestr("tdxzs3.cfg", config)
        elif damage == "bomb":
            config = b"a" * (2 * 1024**2 + 1)
        elif damage == "members":
            for n in range(257):
                archive.writestr(f"unused-{n}", b"0")
        elif damage == "config_work":
            config = b"\n" * 32769
        elif damage == "line_work":
            config = b"a" * 4097 + b"\n" + config
        if damage == "symlink":
            info = ZipInfo("tdxzs3.cfg")
            info.external_attr = 0o120777 << 16
            archive.writestr(info, config)
        else:
            archive.writestr(
                "nested/tdxzs3.cfg" if damage == "member_path" else "tdxzs3.cfg", config
            )
        archive.writestr("incon.dat", nodes)
    raw = buffer.getvalue()
    path.write_bytes(raw)
    conn.context["archive_sha256"] = digest(raw)
    conn.context["archive_members"].update(
        {"tdxzs3.cfg": digest(config), "incon.dat": digest(nodes)}
    )
    refresh_originals(conn)
    fact = lookup(conn, tmp_path)
    archive = fact["originals"][1]
    assert archive["record_binding"] != "matched"
    assert fact["evidence_gaps"] and fact["directory_row"]["name"] == "合成板块"


def test_selection_faults_and_savepoint_metadata_faults_remain_distinct(tmp_path):
    conn = fixture(tmp_path)
    conn.metadata_error = psycopg.errors.InsufficientPrivilege("private server detail")
    fact = lookup(conn, tmp_path)
    assert fact["directory_row"]["name"] == "合成板块"
    assert fact["evidence_gaps"] == ["board_directory_metadata_unavailable"]
    assert fact["evidence_diagnostics"] == [
        dict(exception_class="InsufficientPrivilege", sqlstate="42501")
    ]
    assert "private server detail" not in json.dumps(fact, default=str)
    assert conn.rollbacks == 1 and conn.depth == 0
    conn.selection_error = psycopg.errors.QueryCanceled("private server detail")
    with pytest.raises(psycopg.errors.QueryCanceled):
        lookup(conn, tmp_path)
    conn.selection_error = ContractError("sector_identity_not_in_snapshot")
    with pytest.raises(ContractError, match="sector_identity_not_in_snapshot"):
        lookup(conn, tmp_path)
    conn.selection_error = ContractError("sector_snapshot_not_visible")
    assert lookup(conn, tmp_path) is None
    parsed = args()
    parsed.revision = None
    with pytest.raises(ContractError, match="sector_snapshot_not_visible"):
        lineage.lookup(conn, parsed)

    class DeclaredUnavailable(psycopg.errors.RaiseException):
        @property
        def diag(self):
            return SimpleNamespace(message_primary="sector_snapshot_not_visible")

    conn.selection_error = DeclaredUnavailable()
    assert lookup(conn, tmp_path) is None


@pytest.mark.parametrize(
    "damage",
    [
        "code",
        "name",
        "statistics",
        "taxonomy",
        "ref",
        "subtype",
        "flag",
        "node_name",
        "node_parent",
        "node_taxonomy",
        "duplicate_code",
        "format",
    ],
)
def test_actual_config_and_node_rows_must_match_even_with_new_valid_digests(
    tmp_path, damage
):
    conn = fixture(tmp_path)
    path = conn.root / "zhb.zip"
    with ZipFile(path) as archive:
        config = archive.read("tdxzs3.cfg").decode("gb18030")
        nodes = archive.read("incon.dat").decode("gb18030")
    replacements = {
        "code": (CODE, "889992"),
        "name": ("合成板块|" + CODE, "不同板块|" + CODE),
        "statistics": ("|2|1|1|T990101", "|99|1|1|T990101"),
        "taxonomy": ("|2|1|1|T990101", "|12|1|1|T990101"),
        "ref": ("|T990101", "|T990102"),
        "subtype": ("|2|1|1|T990101", "|2|2|1|T990101"),
        "flag": ("|2|1|1|T990101", "|2|1|0|T990101"),
        "format": ("|2|1|1|T990101", "|2|1|1|T990101|extra"),
    }
    if damage in replacements:
        config = config.replace(*replacements[damage])
    elif damage == "duplicate_code":
        config += f"合成板块|{CODE}|2|1|1|T990101\r\n"
    elif damage == "node_name":
        nodes = nodes.replace("T990101|合成板块", "T990101|不同节点")
    elif damage == "node_parent":
        nodes = nodes.replace("T9901|合成父类\r\n", "")
        # Keep the published node line equal to isolate missing-parent evidence.
        conn.detail["node"]["line"] = 3
    else:
        nodes = nodes.replace("#TDXNHY", "#TDXRSHY")
    raw_members = [config.encode("gb18030"), nodes.encode("gb18030")]
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, raw in zip(("tdxzs3.cfg", "incon.dat"), raw_members, strict=True):
            archive.writestr(name, raw)
    raw = buffer.getvalue()
    path.write_bytes(raw)
    conn.context["archive_sha256"] = digest(raw)
    conn.context["archive_members"] = dict(
        zip(("tdxzs3.cfg", "incon.dat"), map(digest, raw_members), strict=True)
    )
    refresh_originals(conn)
    fact = lookup(conn, tmp_path)
    assert fact["directory_row"]["name"] == "合成板块"
    assert fact["originals"][1]["record_binding"] != "matched"
    assert fact["evidence_gaps"]


@pytest.mark.parametrize(
    "damage",
    ["work_budget", "unsupported", "duplicate_json", "bad_request", "archive_writes"],
)
def test_capture_work_and_source_format_are_bounded(tmp_path, damage):
    conn = fixture(tmp_path)
    if damage == "work_budget":
        conn.events = [dict(operation="connect")] * 513 + conn.events[1:]
    elif damage == "unsupported":
        conn.events[2]["operation"] = "GetKline"
    elif damage == "bad_request":
        sent = bytearray(b64decode(conn.events[2]["request_wire"]))
        sent[-1] ^= 1
        conn.events[2]["request_wire"] = b64encode(sent).decode()
    elif damage == "archive_writes":
        conn.events[1]["request_wire_writes"] += 1
    write_capture(conn)
    if damage == "duplicate_json":
        path = conn.root / "0/capture.jsonl"
        path.write_bytes(
            path.read_bytes().replace(b'"market": 1', b'"market": 0, "market": 1')
        )
        refresh_originals(conn)
    fact = lookup(conn, tmp_path)
    assert fact["originals"][0]["record_binding"] != "matched"
    assert fact["originals"][1]["record_binding"] == "matched"
    assert fact["evidence_gaps"]


@pytest.mark.parametrize(
    "damage", ["nanoseconds", "clock_string", "sha", "route", "missing", "duplicate"]
)
def test_persisted_request_identity_and_full_nanoseconds_are_required(tmp_path, damage):
    conn = fixture(tmp_path)
    requests = conn.context["provenance"]["requests"]
    if damage == "nanoseconds":
        # Both timestamps project to .123457 in PostgreSQL; the raw receipt is
        # still different and cannot adopt the old persisted request identity.
        conn.events[2]["received_at"] = "2043-05-06T01:02:03.123456788Z"
    elif damage == "clock_string":
        requests[1]["received_at"] = "2043-05-06T01:02:03.123456789+00:00"
    elif damage in {"sha", "route"}:
        requests[1]["raw_sha256" if damage == "sha" else "market"] = (
            "b" * 64 if damage == "sha" else 0
        )
    elif damage == "missing":
        requests.clear()
    else:
        requests.append(copy.deepcopy(requests[1]))
    write_capture(conn, sync_requests=False)
    fact = lookup(conn, tmp_path)
    assert fact["originals"][0]["record_binding"] != "matched"
    assert fact["originals"][1]["record_binding"] == "matched"
    assert fact["directory_row"]["name"] == "合成板块" and fact["evidence_gaps"]


def test_unique_product_binding_and_no_new_protocol_routes(tmp_path):
    conn = fixture(tmp_path)
    for prosrc in (
        "SELECT 1",
        f"SELECT * FROM {SCHEMA}.board_release_at(), other.board_release_at()",
    ):
        conn.bindings = [dict(prosrc=prosrc)]
        with pytest.raises(ContractError, match="public_binding_required"):
            lookup(conn, tmp_path)
    for family in ("daily", "weekly", "statistics"):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(
                ["--as-of", AVAILABLE.isoformat(), "board-record", family, CODE]
            )
    for value in ("合成板块", "sz" + CODE, "tdx:board:sz:" + CODE):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(
                ["--as-of", AVAILABLE.isoformat(), "board-record", "directory", value]
            )


def test_cli_exit_codes_read_only_and_no_provider(tmp_path, monkeypatch, capsys):
    conn = fixture(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    argv = [
        "--as-of",
        AVAILABLE.isoformat(),
        "--verify-originals",
        "--archive-root",
        str(tmp_path),
        "board-record",
        "directory",
        CODE,
        "--revision",
        VERSION,
    ]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "found"
    assert (
        conn.queries[0][0]
        == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    argv[1] = (AVAILABLE - TICK).isoformat()
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == dict(state="not_available")
    argv[1], argv[4] = AVAILABLE.isoformat(), str(tmp_path / "unadmitted")
    assert cli.main(argv) == 3
    assert json.loads(capsys.readouterr().out)["key"] == dict(code=ID)
    conn.metadata_error = psycopg.errors.UndefinedTable("private server detail")
    assert cli.main(argv) == 3
    assert (
        json.loads(capsys.readouterr().out)["evidence_diagnostics"][0]["sqlstate"]
        == "42P01"
    )
