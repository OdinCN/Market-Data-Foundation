"""Replay synthetic annual notices and independently published cash-equity trades."""

import json
import struct
from base64 import b64encode
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from market_data_foundation.canonical.model import digest
from market_data_foundation.historical import lineage_calendar as lineage
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.historical.tdx_trading_calendar import GOVERNMENT_TITLE
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli

# The notice, quote, receipt identifiers, and all clocks are synthetic.
YEAR = 2042
DAY = date(YEAR, 1, 2)
SCHEMA = "mdf_tdx_p0_test_abcdefabcdef"
NOTICE_RECEIVED = datetime(YEAR - 1, 12, 3, 2, 45, 0, 123456, UTC)
SCHEDULE_AVAILABLE = NOTICE_RECEIVED + timedelta(seconds=3)
TRADE_RECEIVED = datetime(YEAR, 1, 2, 7, 15, 0, 654321, UTC)
TRADE_AVAILABLE = TRADE_RECEIVED + timedelta(seconds=1)
TICK = timedelta(microseconds=1)
REQUEST_ID = "1" * 32
CODE = "999999"
SCHEDULE_URL = "https://calendar.example.test/annual.html"
HOLIDAY_WINDOWS = {
    "元旦": (1, 1, 2),
    "春节": (2, 10, 15),
    "清明节": (4, 3, 4),
    "劳动节": (5, 2, 4),
    "端午节": (6, 15, 17),
    "中秋节": (9, 10, 12),
    "国庆节": (10, 2, 7),
}


def notice_row(tmp_path):
    title = GOVERNMENT_TITLE.format(year=YEAR)
    paragraphs = "".join(
        f"<p>{name}：{month}月{first}日至{last}日放假。</p>"
        for name, (month, first, last) in HOLIDAY_WINDOWS.items()
    )
    raw = f"<h1>{title}</h1>{paragraphs}".encode()
    path = tmp_path / "annual.html"
    path.write_bytes(raw)
    evidence = dict(
        path=str(path),
        sha256=digest(raw),
        url=SCHEDULE_URL,
        received_at=NOTICE_RECEIVED.isoformat(),
        holiday_windows={
            name: [date(YEAR, month, day).isoformat() for day in (first, last)]
            for name, (month, first, last) in HOLIDAY_WINDOWS.items()
        },
    )
    return (
        dict(
            day=DAY,
            is_open=False,
            reason="元旦",
            evidence_state="PREARRANGED",
            publication_year=YEAR,
            source="state_council_holiday_notice",
            available_at=SCHEDULE_AVAILABLE,
            holidays=[DAY - timedelta(days=1), DAY],
            evidence=evidence,
        ),
        raw,
    )


def trade_receipt(tmp_path, *, day=DAY):
    request = dict(
        id=REQUEST_ID, operation="GetKline", market=1, code=CODE, start=0, count=1
    )
    sent = request_wire(SimpleNamespace(**request), 0)
    # Type9 encodes the 3200 opening price and relative close/high/low deltas.
    body = struct.pack(
        "<HI5Bff", 1, int(day.strftime("%Y%m%d")), 0x80, 0x32, 3, 4, 65, 321, 34567
    )
    frame = bytearray(16)
    frame[:4] = bytes.fromhex("b1cb7400")
    frame[5:9], frame[10:12] = sent[1:5], sent[10:12]
    struct.pack_into("<HH", frame, 12, len(body), len(body))
    wire = frame + body
    row = dict(
        Time=f"{day}T15:00:00+08:00",
        Open=3200,
        Close=3203,
        High=3204,
        Low=3199,
        Volume=321,
        Amount=34567000,
        Last=0,
        UpCount=0,
        DownCount=0,
    )
    projection = dict(Count=1, List=[row])
    receipt = dict(
        request=request,
        requested_at=(TRADE_RECEIVED - TICK).isoformat(),
        received_at=TRADE_RECEIVED.isoformat(),
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(wire).decode(),
        source_projection=projection,
        classification="retained_raw",
    )
    raw = encoded(receipt)
    path = tmp_path / f"{REQUEST_ID}.json"
    path.write_bytes(raw)
    proof = dict(
        request_index=0,
        received_at=TRADE_RECEIVED.isoformat(),
        line_sha256=digest(raw),
        wire_sha256=digest(wire),
        request_sha256=digest(sent),
        projection_sha256=digest(encoded(projection)),
    )
    witness = dict(
        market=1,
        instrument=CODE,
        trading_day=day,
        open=3200,
        close=3203,
        high=3204,
        low=3199,
        volume=321,
        amount=34567000,
        received_at=TRADE_RECEIVED,
        available_at=TRADE_AVAILABLE,
        source="tdx-v100-primary",
        batch_id=f"p0-{REQUEST_ID}",
        instruments=7,
        receipts=[proof],
        batch_digest="a" * 64,
    )
    return witness, path, raw


def connection_for(row, witnesses=()):
    """Simulate key and visibility filtering at the two existing SQL boundaries."""

    def execute(query, args=None):
        if args is None:
            assert "pg_catalog.pg_proc" in query
            return SimpleNamespace(
                fetchone=lambda: {
                    "prosrc": f'SELECT * FROM "{SCHEMA}".p0_trading_calendar'
                }
            )
        if "schedule_cutoff" in args:
            assert "FROM mdf_calendar.days_at(" in query.as_string()
            assert f'LEFT JOIN "{SCHEMA}".p0_trading_calendar' in query.as_string()
            visible = None
            if row and row["day"] == args["day"]:
                at = row["available_at"]
                if at is None or (
                    at <= args["schedule_cutoff"] and args["revision"] in (None, at)
                ):
                    visible = row
            return SimpleNamespace(fetchone=lambda: deepcopy(visible))
        assert "p.available_at <= %(cutoff)s" in query
        assert "successor.available_at <= %(cutoff)s" in query
        assert "FROM versions WHERE volume > 0" in query
        return SimpleNamespace(
            fetchall=lambda: deepcopy(
                [
                    witness
                    for witness in witnesses
                    if witness["trading_day"] == args["day"]
                    and witness["available_at"] <= args["cutoff"]
                ]
            )
        )

    conn = MagicMock()
    conn.__enter__.return_value = conn
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.execute.side_effect = execute
    return conn, cursor


def lookup(conn, **kwargs):
    return lineage.lookup_calendar_day(
        conn, **(dict(day=DAY, cutoff=TRADE_AVAILABLE) | kwargs)
    )


def test_selected_annual_notice_and_trade_use_distinct_cutoffs(tmp_path):
    row, announcement = notice_row(tmp_path)
    witness, path, raw = trade_receipt(tmp_path)
    conn, cursor = connection_for(row, [witness])
    assert lookup(conn, cutoff=SCHEDULE_AVAILABLE - TICK) is None
    early = lookup(conn, cutoff=TRADE_AVAILABLE - TICK, archive_roots=[tmp_path])
    assert early["history_state"] == "UNVERIFIED"
    assert early["trade_witnesses"] == []
    (notice,) = evidence_report(early, verify=True, local_roots=[tmp_path])["originals"]
    assert notice["verification"] == "verified"
    assert notice["selector"]["record_check"] == "matched"
    assert notice["selector"]["file_byte_range"] == [0, len(announcement)]
    assert notice["selector"]["windows"]["元旦"] == [f"{YEAR}-01-01", DAY.isoformat()]

    cursor.reset_mock()
    revision = SCHEDULE_AVAILABLE.astimezone(timezone(timedelta(hours=8)))
    fact = lookup(conn, revision=revision.isoformat(), archive_roots=[tmp_path])
    assert fact["revision"] == SCHEDULE_AVAILABLE.isoformat(timespec="microseconds")
    assert fact["key"] == {"day": DAY}
    assert fact["publication_id"] == dict(year=YEAR, available_at=SCHEDULE_AVAILABLE)
    assert fact["received_at"] == NOTICE_RECEIVED
    assert fact["calendar_row"]["is_open"] is False
    assert fact["calendar_row"]["evidence_state"] == "PREARRANGED"
    assert fact["history_state"] == "PLANNED_CLOSED_WITH_TRADES"
    assert fact["markets_with_positive_volume"] == {"sh": 7}
    assert fact["trade_witnesses"][0]["received_at"] == TRADE_RECEIVED
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert [item["verification"] for item in report["originals"]] == ["verified"] * 2
    trade = report["originals"][1]
    assert trade["role"] == "positive_trade_witness"
    assert trade["locator"] == str(path)
    assert trade["sha256"] == digest(raw)
    assert trade["selector"]["json_pointer"] == "/source_projection/List/0"
    start, end = trade["selector"]["row_file_byte_range"]
    assert json.loads(raw[start:end])["Time"] == f"{DAY}T15:00:00+08:00"
    assert trade["selector"]["response_wire"]["decoded_body_byte_range"] == [2, 19]
    assert cursor.execute.call_args_list[1].args[1] == dict(
        day=DAY, schedule_cutoff=SCHEDULE_AVAILABLE, revision=SCHEDULE_AVAILABLE
    )
    assert cursor.execute.call_args_list[2].args[1]["cutoff"] == TRADE_AVAILABLE


@pytest.mark.parametrize(
    "case,format_state,verification",
    [
        ("missing", "original_unavailable", "original_unavailable"),
        ("outside", "locator_not_admitted", "locator_not_admitted"),
        ("wrong_projection", "projection_mismatch", "record_binding_unverified"),
        ("later_receipt", "receipt_after_publication", "record_binding_unverified"),
    ],
)
def test_unproven_notice_preserves_the_published_schedule(
    tmp_path, case, format_state, verification
):
    row, _ = notice_row(tmp_path)
    roots = [tmp_path]
    if case == "missing":
        (tmp_path / "annual.html").unlink()
    elif case == "outside":
        roots = []
    elif case == "later_receipt":
        row["evidence"]["received_at"] = (SCHEDULE_AVAILABLE + TICK).isoformat()
    else:
        row["evidence"]["holiday_windows"]["元旦"][1] = f"{YEAR}-01-03"
    conn, _ = connection_for(row)
    fact = lookup(conn, archive_roots=roots)
    assert fact["calendar_row"]["is_open"] is False
    assert fact["received_at"] == datetime.fromisoformat(row["evidence"]["received_at"])
    report = evidence_report(fact, verify=True, local_roots=roots)
    assert report["state"] == "found"
    (notice,) = report["originals"]
    assert notice["selector"]["record_check"] == format_state
    assert notice["verification"] == verification


def test_relative_archive_root_resolves_notice_and_trade(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    retained = tmp_path / "retained"
    retained.mkdir()
    row, _ = notice_row(retained)
    witness, _, _ = trade_receipt(retained)
    conn, _ = connection_for(row, [witness])
    fact = lookup(conn, archive_roots=["retained"])
    report = evidence_report(fact, verify=True, local_roots=["retained"])
    assert [item["verification"] for item in report["originals"]] == ["verified"] * 2


def test_applied_supplement_without_metadata_reports_an_evidence_gap(tmp_path):
    row, _ = notice_row(tmp_path)
    supplement = "https://calendar.example.test/amendment.html"
    row["evidence"]["applied_supplements"] = [supplement]
    conn, _ = connection_for(row)
    fact = lookup(conn, archive_roots=[tmp_path])
    assert fact["calendar_row"]["is_open"] is False
    assert [item["role"] for item in fact["originals"]] == ["annual_notice"]
    assert fact["evidence_gaps"] == [
        dict(
            role="exchange_supplement",
            state="no_original_metadata",
            source_url=supplement,
        )
    ]


@pytest.mark.parametrize(
    "case", ["missing", "outside", "wrong_day", "wrong_value", "forged_projection"]
)
def test_unproven_trade_keeps_market_count_without_claiming_original(tmp_path, case):
    row, _ = notice_row(tmp_path)
    witness, path, raw = trade_receipt(
        tmp_path, day=DAY + timedelta(days=1) if case == "wrong_day" else DAY
    )
    witness["trading_day"] = DAY
    roots = [tmp_path]
    if case == "missing":
        path.unlink()
    elif case == "outside":
        roots = []
    elif case == "wrong_value":
        witness["close"] += 1
    elif case == "forged_projection":
        receipt = json.loads(raw)
        projection = receipt["source_projection"]
        projection["List"][0]["Close"] += 1
        witness["close"] += 1
        raw = encoded(receipt)
        path.write_bytes(raw)
        witness["receipts"][0].update(
            line_sha256=digest(raw), projection_sha256=digest(encoded(projection))
        )
    conn, _ = connection_for(row, [witness])
    fact = lookup(conn, archive_roots=roots)
    assert fact["history_state"] == "PLANNED_CLOSED_WITH_TRADES"
    assert fact["markets_with_positive_volume"] == {"sh": 7}
    assert [item["role"] for item in fact["originals"]] == ["annual_notice"]
    (trade,) = fact["trade_witnesses"]
    assert trade["batch_id"] == f"p0-{REQUEST_ID}"
    assert trade["received_at"] == TRADE_RECEIVED
    assert trade["original_state"] == (
        "receipt_not_located"
        if case in {"missing", "outside"}
        else "receipt_binding_unproven"
    )


def test_trade_without_published_schedule_is_observed_only(tmp_path):
    row, _ = notice_row(tmp_path)
    row.update(available_at=None, is_open=None, evidence={})
    witness, _, _ = trade_receipt(tmp_path)
    conn, _ = connection_for(row, [witness])
    assert lookup(conn, cutoff=TRADE_AVAILABLE - TICK) is None
    fact = lookup(conn, archive_roots=[tmp_path])
    assert fact["history_state"] == "OBSERVED_OPEN_NO_PLAN"
    assert fact["publication_id"] is fact["revision"] is fact["available_at"] is None
    assert fact["originals_state"] == "no_schedule_publication"


def test_unknown_day_unmatched_revision_and_future_pin(tmp_path):
    row, _ = notice_row(tmp_path)
    conn, _ = connection_for(row)
    assert lookup(conn, day=DAY + timedelta(days=1)) is None
    assert lookup(conn, revision=(SCHEDULE_AVAILABLE + TICK).isoformat()) is None
    conn.reset_mock()
    assert lookup(conn, revision=(TRADE_AVAILABLE + TICK).isoformat()) is None
    conn.cursor.assert_not_called()


@pytest.mark.parametrize("case,exit_code", [("found", 0), ("unknown", 1)])
def test_calendar_command_returns_normal_verified_report(
    tmp_path, monkeypatch, capsys, case, exit_code
):
    row, _ = notice_row(tmp_path)
    witness, _, _ = trade_receipt(tmp_path)
    conn, _ = connection_for(row, [witness])
    monkeypatch.setattr(cli, "connect", lambda: conn)
    day = DAY if case == "found" else DAY + timedelta(days=1)
    assert (
        cli.main(
            [
                "--as-of",
                TRADE_AVAILABLE.isoformat(),
                "--archive-root",
                str(tmp_path),
                "--verify-originals",
                "calendar-day",
                day.isoformat(),
                "--revision",
                SCHEDULE_AVAILABLE.isoformat(),
            ]
        )
        == exit_code
    )
    result = json.loads(capsys.readouterr().out)
    conn.execute.assert_called_once_with(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    if case == "unknown":
        assert result == {"state": "not_available"}
    else:
        assert result["state"] == "found"
        assert result["key"] == {"day": DAY.isoformat()}
        assert result["history_state"] == "PLANNED_CLOSED_WITH_TRADES"
        assert [item["verification"] for item in result["originals"]] == [
            "verified"
        ] * 2


@pytest.mark.parametrize("day", ["1989-12-31", "2101-01-01"])
def test_calendar_command_rejects_out_of_range_days_before_connecting(monkeypatch, day):
    monkeypatch.setattr(
        cli, "connect", lambda: pytest.fail("unexpected database connection")
    )
    with pytest.raises(SystemExit) as error:
        cli.main(["--as-of", TRADE_AVAILABLE.isoformat(), "calendar-day", day])
    assert error.value.code == 2
