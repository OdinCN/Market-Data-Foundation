"""Replay synthetic roster publications and independently matched originals."""

import json
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest

from market_data_foundation.canonical.model import digest
from market_data_foundation.historical import lineage_roster as lineage
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.historical.tdx_roster_verification import SOURCE_BINDING
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli

# Security identifiers, names, lifecycle dates, receipts and clocks are synthetic.
DAY = date(2043, 4, 15)
LISTED = date(2040, 8, 9)
DELISTED = date(2043, 3, 3)
TICK = timedelta(microseconds=1)
DIR_AVAILABLE = datetime(2043, 4, 15, 1, 15, 0, 123456, UTC)
OFFICIAL_AVAILABLE = datetime(2043, 4, 15, 8, 20, 0, 654321, UTC)
DIR_RECEIVED = "2043-04-15T01:14:54.120345678Z"
OFFICIAL_RECEIVED = (OFFICIAL_AVAILABLE - timedelta(seconds=2)).isoformat()
DIRECTORY = "synthetic-directory"
REVISION = "synthetic-exchange"
REQUEST_ID = "synthetic-directory-request"
SECURITIES = {
    "SH": (1, "605987", "沪样甲"),
    "SZ": (0, "003987", "深样乙"),
    "BJ": (2, "920987", "京样丙"),
}


def member(exchange, *, terminated=False, through=DAY, **evidence):
    market, code, name = SECURITIES[exchange]
    return dict(
        market=market,
        instrument=code,
        name=name,
        evidence=dict(
            listing_date=LISTED.isoformat(),
            delist_date=DELISTED.isoformat() if terminated else None,
            valid_through=through.isoformat(),
            **evidence,
        ),
    )


def publication(identity, available, members, *, through, **details):
    return dict(
        snapshot_id=identity,
        observed_at=available - timedelta(seconds=1),
        available_at=available,
        members=members,
        details=dict(
            markets=[dict(market=m, state="COMPLETE") for m in (0, 1, 2)],
            roster_kind="exchange_lifecycle",
            valid_through=through.isoformat(),
            **details,
        ),
    )


class Connection:
    """Simulate visibility, rank, and exact-key filters at the SQL boundaries."""

    def __init__(self, snapshots):
        self.snapshots = snapshots
        self.calls = []

    def cursor(self, **_):
        return self

    @contextmanager
    def transaction(self):
        yield

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, query, params=None):
        self.calls.append((query, params))
        if params is None:
            assert query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            return None
        if "snapshot" in params:
            assert "market=%(market)s AND instrument=%(code)s" in query
            snapshot = next(
                p for p in self.snapshots if p["snapshot_id"] == params["snapshot"]
            )
            rows = [
                dict(deepcopy(row), row_kind="member", candidate_index=None)
                for row in snapshot["members"]
                if (row["market"], row["instrument"])
                == (params["market"], params["code"])
            ]
            return SimpleNamespace(fetchall=lambda: rows)
        assert "available_at <= %(cutoff)s" in query
        directory = "directory_refreshed_at" in query
        day = date.fromisoformat(params["day"])
        revision = params["revision"]

        def directory_day(snapshot):
            refreshed = snapshot["details"].get("directory_refreshed_at")
            return (
                datetime.fromisoformat(refreshed)
                .astimezone(ZoneInfo("Asia/Shanghai"))
                .date()
                if refreshed
                else date.min
            )

        def rank(snapshot):
            return (
                directory_day(snapshot) if directory else date.min,
                snapshot["details"]["valid_through"] == params["day"],
                snapshot["available_at"],
            )

        eligible = [
            p
            for p in self.snapshots
            if p["available_at"] <= params["cutoff"]
            and (revision is None or p["snapshot_id"] == revision)
            and (not directory or directory_day(p) <= day)
        ]
        if not eligible:
            return SimpleNamespace(fetchone=lambda: None)
        row = deepcopy(max(eligible, key=rank))
        row.pop("members")
        return SimpleNamespace(fetchone=lambda: row)


def snapshots(row, directory_proof=None):
    exchange = next(
        market
        for market, (number, _, _) in SECURITIES.items()
        if row["market"] == number
    )
    previous = DAY - timedelta(days=1)
    directory_member = member(exchange, through=previous)
    if directory_proof is not None:
        directory_member["evidence"]["directory_verification"] = directory_proof
    return [
        publication(
            DIRECTORY,
            DIR_AVAILABLE,
            [directory_member],
            through=previous,
            directory_refreshed_at=(DIR_AVAILABLE - TICK).isoformat(),
            producer=dict(request_id=REQUEST_ID, source_binding=SOURCE_BINDING),
        ),
        publication(REVISION, OFFICIAL_AVAILABLE, [row], through=DAY),
    ]


def lookup(conn, exchange="SH", **kwargs):
    return lineage.lookup_stock_roster(
        conn,
        **(
            dict(
                exchange=exchange,
                code=SECURITIES[exchange][1],
                cutoff=OFFICIAL_AVAILABLE,
            )
            | kwargs
        ),
    )


def zip_file(name, content):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr(name, content)
    return stream.getvalue()


def exchange_proof(tmp_path, exchange, *, terminated=False):
    _, code, name = SECURITIES[exchange]
    if exchange == "SH":
        source_row = dict(
            A_STOCK_CODE=code, COMPANY_ABBR=name, LIST_DATE=LISTED.isoformat()
        )
        raw = json.dumps(dict(result=[source_row]), ensure_ascii=False).encode()
        path = tmp_path / "exchange.json"
        path.write_bytes(raw)
        return dict(
            kind="sh_main",
            path=str(path),
            sha256=digest(raw),
            received_at=OFFICIAL_RECEIVED,
        ), raw

    headers = (
        ["证券代码", "证券简称", "上市日期", "终止上市日期"]
        if terminated
        else [
            "A股代码",
            "A股简称",
            "A股上市日期",
        ]
    )
    cells = [code, name, LISTED.isoformat()]
    if terminated:
        cells.append(DELISTED.isoformat())
    xml = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        + "".join(
            f'<row r="{number}">'
            + "".join(
                f'<c r="{chr(65 + column)}{number}" t="inlineStr">'
                f"<is><t>{value}</t></is></c>"
                for column, value in enumerate(values)
            )
            + "</row>"
            for number, values in ((1, headers), (4, cells))
        )
        + "</sheetData></worksheet>"
    ).encode()
    raw = zip_file("xl/worksheets/sheet1.xml", xml)
    path = tmp_path / "exchange.xlsx"
    path.write_bytes(raw)
    return dict(
        kind="sz_terminated" if terminated else "sz_current",
        path=str(path),
        sha256=digest(raw),
        received_at=OFFICIAL_RECEIVED,
    ), xml


def directory_proof(tmp_path, exchange, *, mismatched=False):
    market, code, name = SECURITIES[exchange]
    other_code, other_name = code[:-1] + "6", "样本"
    rows = [dict(Code=other_code, Name=other_name), dict(Code=code, Name=name)]
    request = dict(operation="GetCode", market=market, start=0, count=1000)
    if exchange == "BJ":
        request = dict(operation="GetBJDirectory", market=market)
        entry = (
            f"44|{other_code}|2|{other_name}|0|\r\n44|{code}|2|{name}|0|\r\n".encode(
                "gb18030"
            )
        )
        archive = zip_file("tdxbjmore.cfg", entry)
        sent = bytearray(120)
        sent[0], sent[5] = 0x0C, 1
        struct.pack_into("<I", sent, 1, 1)
        struct.pack_into("<HHHII", sent, 6, 110, 110, 0x06B9, 0, 30000)
        sent[20:] = b"zhb.zip".ljust(100, b"\x00")
        body = struct.pack("<I", len(archive)) + archive
    else:
        sent = request_wire(SimpleNamespace(**request), 0)
        body = struct.pack("<H", len(rows)) + b"".join(
            r["Code"].encode()
            + bytes(2)
            + r["Name"].encode("gbk").ljust(8, b"\x00")
            + bytes(13)
            for r in rows
        )
        entry = body
    payload = zlib.compress(body) if exchange != "SH" else body
    frame = bytearray(16)
    frame[:4] = bytes.fromhex("b1cb7400")
    frame[4] = 0x1C if exchange != "SH" else 0x0C
    frame[5:9], frame[10:12] = sent[1:5], sent[10:12]
    struct.pack_into("<HH", frame, 12, len(payload), len(body))
    if mismatched:
        # Change a different member of the projection without changing wire.
        rows[0]["Name"] = "伪行"
    raw = json.dumps(
        dict(
            request=request,
            source_projection=dict(Count=len(rows), List=rows),
            request_wire=b64encode(sent).decode(),
            response_wire=b64encode(frame + payload).decode(),
            received_at=DIR_RECEIVED,
        ),
        ensure_ascii=False,
        indent=2,
    ).encode()
    path = tmp_path / "directory.json"
    path.write_bytes(raw)
    return dict(
        market=market,
        instrument=code,
        name=name,
        state="PRESENT",
        request_id=REQUEST_ID,
        source_binding=SOURCE_BINDING,
        observed_at=DIR_RECEIVED,
        path=str(path),
        sha256=digest(raw),
    ), entry


@pytest.mark.parametrize("exchange", ["SH", "SZ"])
def test_exchange_directory_row_and_native_wire_identity(tmp_path, exchange):
    official, official_raw = exchange_proof(tmp_path, exchange)
    native, body = directory_proof(tmp_path, exchange)
    row = member(exchange, **official)
    fact = lookup(
        Connection(snapshots(row, native)), exchange, archive_roots=[tmp_path]
    )
    assert fact["membership_state"] == "ACTIVE"
    assert fact["directory_membership_state"] == "PRESENT"
    assert fact["received_at"] == OFFICIAL_RECEIVED
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert [o["verification"] for o in report["originals"]] == ["verified"] * 2
    source, wire = [o["selector"] for o in report["originals"]]
    code = SECURITIES[exchange][1]
    assert source["lifecycle_fields"] == {"listing_date": LISTED.isoformat()}
    if exchange == "SH":
        assert source["json_pointer"] == "/result/0"
        assert source["source_row"] == json.loads(official_raw)["result"][0]
    else:
        assert source["zip_entry"] == "xl/worksheets/sheet1.xml"
        assert source["worksheet_row"] == 4
        start, end = source["decoded_entry_byte_range"]
        assert code.encode() in official_raw[start:end]
    assert wire["json_pointer"] == "/source_projection/List/1"
    assert wire["receipt_received_at"] == DIR_RECEIVED
    start, end = wire["response_wire"]["file_byte_range"]
    retained = (tmp_path / "directory.json").read_bytes()
    assert digest(b64decode(retained[start:end])) == wire["response_wire"]["sha256"]
    location = wire["wire_locations"][0]
    assert location["body_encoding"] == ("identity" if exchange == "SH" else "zlib")
    start, end = location["decoded_body_byte_range"]
    assert body[start:end][:6] == code.encode() and end - start == 29


@pytest.mark.parametrize("mismatched", [False, True])
def test_beijing_wire_zip_member_matches_the_published_projection(tmp_path, mismatched):
    native, entry = directory_proof(tmp_path, "BJ", mismatched=mismatched)
    fact = lookup(
        Connection(snapshots(member("BJ"), native)), "BJ", archive_roots=[tmp_path]
    )
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert fact["membership_state"] == "ACTIVE"
    (original,) = report["originals"]
    selector = original["selector"]
    if mismatched:
        assert original["verification"] == "record_binding_unverified"
        assert selector["row_location_state"] == "row_unlocated"
        assert "wire_locations" not in selector
        return
    assert original["verification"] == "verified"
    assert selector["json_pointer"] == "/source_projection/List/1"
    (location,) = selector["wire_locations"]
    assert location["zip_entry"] == "tdxbjmore.cfg"
    assert location["line"] == 2
    start, end = location["decoded_entry_byte_range"]
    assert entry[start:end].decode("gb18030").split("|")[1:4] == [
        SECURITIES["BJ"][1],
        "2",
        SECURITIES["BJ"][2],
    ]


def test_snapshot_cutoff_preserves_historical_termination(tmp_path):
    proof, _ = exchange_proof(tmp_path, "SZ", terminated=True)
    conn = Connection(snapshots(member("SZ", terminated=True, **proof)))
    early = lookup(conn, "SZ", cutoff=OFFICIAL_AVAILABLE - TICK)
    assert early["revision"] == DIRECTORY
    assert early["membership_state"] == "UNKNOWN"
    assert (
        lookup(conn, "SZ", cutoff=OFFICIAL_AVAILABLE - TICK, revision=REVISION) is None
    )
    fact = lookup(conn, "SZ", archive_roots=[tmp_path])
    assert fact["revision"] == fact["publication_id"] == REVISION
    assert fact["requested_day"] == DAY
    assert fact["directory_snapshot_id"] == DIRECTORY
    assert fact["membership_state"] == "DELISTED_OR_TERMINATED"
    assert fact["delist_date"] == DELISTED.isoformat()
    (original,) = evidence_report(fact, verify=True, local_roots=[tmp_path])[
        "originals"
    ]
    assert original["verification"] == "verified"
    assert (
        original["selector"]["lifecycle_fields"]["delist_date"] == DELISTED.isoformat()
    )
    past = lookup(conn, "SZ", revision=REVISION, day=DELISTED - timedelta(days=1))
    assert past["membership_state"] == "ACTIVE"
    assert (
        lookup(conn, "SZ", revision=REVISION, day=DELISTED)["membership_state"]
        == "DELISTED_OR_TERMINATED"
    )


@pytest.mark.parametrize(
    "case,state",
    [
        ("missing", "original_unavailable"),
        ("wrong_lifecycle", "record_binding_unverified"),
    ],
)
def test_unproven_exchange_receipt_preserves_business_row(tmp_path, case, state):
    proof, _ = exchange_proof(tmp_path, "SH")
    row = member("SH", **proof)
    if case == "missing":
        (tmp_path / "exchange.json").unlink()
    else:
        row["evidence"]["listing_date"] = (LISTED + timedelta(days=1)).isoformat()
    fact = lookup(Connection(snapshots(row)), archive_roots=[tmp_path])
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert report["state"] == "found"
    assert fact["membership_state"] == "ACTIVE"
    assert fact["listing_date"] == row["evidence"]["listing_date"]
    (original,) = report["originals"]
    assert original["verification"] == state
    assert "source_row" not in original["selector"]


@pytest.mark.parametrize(
    "case,exit_code", [("found", 0), ("unknown", 1), ("missing", 3)]
)
def test_stock_roster_command_uses_optional_day_pin_and_verification(
    tmp_path, monkeypatch, capsys, case, exit_code
):
    proof, _ = exchange_proof(tmp_path, "SH")
    if case == "missing":
        (tmp_path / "exchange.json").unlink()
    conn = Connection(snapshots(member("SH", **proof)))
    monkeypatch.setattr(cli, "connect", lambda: conn)
    code = "605986" if case == "unknown" else SECURITIES["SH"][1]
    assert (
        cli.main(
            [
                "--as-of",
                OFFICIAL_AVAILABLE.isoformat(),
                "--verify-originals",
                "--archive-root",
                str(tmp_path),
                "stock-roster",
                "sh",
                code,
                "--day",
                DAY.isoformat(),
                "--revision",
                REVISION,
            ]
        )
        == exit_code
    )
    report = json.loads(capsys.readouterr().out)
    assert (
        conn.calls[0][0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    if case == "unknown":
        assert report == {"state": "not_available"}
    else:
        assert report["key"] == {"exchange": "SH", "code": code}
        assert report["publication_id"] == REVISION
        assert report["requested_day"] == DAY.isoformat()
        assert report["originals"][0]["verification"] == (
            "verified" if case == "found" else "original_unavailable"
        )


@pytest.mark.parametrize(
    "exchange,code,day",
    [
        ("XX", SECURITIES["SH"][1], DAY.isoformat()),
        ("SZ", SECURITIES["SH"][1], DAY.isoformat()),
        ("SH", "６" + SECURITIES["SH"][1][1:], DAY.isoformat()),
        ("SH", SECURITIES["SH"][1], DAY.strftime("%Y%m%d")),
    ],
)
def test_stock_roster_command_rejects_invalid_keys_before_connecting(
    monkeypatch, exchange, code, day
):
    monkeypatch.setattr(cli, "connect", lambda: pytest.fail("unexpected connection"))
    with pytest.raises(SystemExit) as error:
        cli.main(
            [
                "--as-of",
                OFFICIAL_AVAILABLE.isoformat(),
                "stock-roster",
                exchange,
                code,
                "--day",
                day,
            ]
        )
    assert error.value.code == 2
