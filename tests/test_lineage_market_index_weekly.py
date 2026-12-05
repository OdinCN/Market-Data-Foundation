"""Offline weekly index lineage; only synthetic retained frames and SQL fixtures."""

import json
from base64 import b64decode, b64encode
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical.index_kline import monday, public_row
from market_data_foundation.historical.lineage_index_daily_wire import decode_capture
from market_data_foundation.historical.lineage_market_index_originals import (
    retained_originals,
)
from market_data_foundation.historical.lineage_stock_wire import decode_daily_receipt
from market_data_foundation.historical.record_lineage import evidence_report
from scripts import mdf_record_lineage as cli
from tests import test_lineage_market_index as daily

no_external_io = daily.no_external_io
COMPLETE = daily.DAY - timedelta(days=3)
WEEK_END = daily.DAY + timedelta(days=4)


def weekly_archive(tmp_path, *, extended=True, modern=True, **options):
    row, doc, path = daily.archive(
        tmp_path,
        extended=extended,
        modern=modern,
        period=5,
        days=(COMPLETE, daily.DAY),
        **options,
    )
    row.update(period="1w", slot=daily.DAY, week_end=WEEK_END, is_complete=False)
    return row, doc, path


def args_for(root=None, *extra, day=daily.DAY, **kwargs):
    return daily.args_for(root, *extra, day=day, period="1w", **kwargs)


def report(row, root):
    return evidence_report(
        cli.lookup(daily.Connection([row]), args_for(root, day=row["source_date"])),
        verify=True,
        local_roots=[root],
    )


@pytest.mark.parametrize(
    "extended,modern", [(False, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("state", ["complete", "incomplete", "unknown"])
def test_same_week_identity_actual_date_and_completion(
    tmp_path, extended, modern, state
):
    row, _, _ = weekly_archive(tmp_path, extended=extended, modern=modern, kind="jsonl")
    if state == "complete":
        row.update(
            slot=monday(COMPLETE),
            source_date=COMPLETE,
            week_end=COMPLETE,
            is_complete=True,
        )
    elif state == "unknown":
        row.update(week_end=None, is_complete=None)
    conn = daily.Connection([row])
    results = [
        cli.lookup(conn, args_for(tmp_path, day=row["slot"] + timedelta(days=i)))
        for i in range(7)
    ]
    assert all(r == results[0] for r in results)
    fact = results[0]
    assert fact["asset"] == "mdf.market.tdx.index.weekly.native"
    assert fact["key"] == dict(official_id=daily.ID, period="1w", slot=row["slot"])
    assert fact["evidence_gaps"] == []
    assert fact["received_at_raw"] == daily.RAW_CLOCK
    assert fact["publication_id"] != fact["release_id"]
    assert fact["business_row"] == dict(
        public_row(row),
        **{
            k: row[k]
            for k in ("period", "slot", "source_date", "week_end", "is_complete")
        },
    )
    if extended:
        assert fact["business_row"]["volume"] is None
        assert fact["business_row"]["amount"] is None
    original = evidence_report(fact, verify=True, local_roots=[tmp_path])["originals"][
        0
    ]
    selector = original["selector"]
    assert original["verification"] == "verified"
    assert selector["native_row_index"] == (0 if state == "complete" else 1)
    assert selector["source_date"] == row["source_date"]
    assert selector["period"] == "1w" and selector["request"]["period"] == 5
    assert selector["line"] == 2
    assert selector["json_pointer"].endswith("/" + str(selector["native_row_index"]))
    picks = [p for q, p in conn.queries if "WITH admitted AS" in q]
    assert all(p["start"] == p["end"] == row["slot"] for p in picks)


def test_two_exhq_weeks_share_file_but_bind_different_native_rows(tmp_path):
    ongoing, _, _ = weekly_archive(tmp_path)
    complete = dict(
        ongoing,
        slot=monday(COMPLETE),
        source_date=COMPLETE,
        week_end=COMPLETE,
        is_complete=True,
    )
    conn = daily.Connection([ongoing, complete])
    conn.events = conn.events[:1]  # One retained observation contains both weeks.
    facts = [cli.lookup(conn, args_for(tmp_path, day=d)) for d in (COMPLETE, WEEK_END)]
    assert all(f["evidence_gaps"] == [] for f in facts)
    a, b = [f["originals"][0] for f in facts]
    assert a["locator"] == b["locator"] and a["sha256"] == b["sha256"]
    assert [o["selector"]["native_row_index"] for o in (a, b)] == [0, 1]
    assert a["selector"]["decoded_body_byte_range"] == [20, 52]
    assert b["selector"]["decoded_body_byte_range"] == [52, 84]
    assert facts[1]["business_row"]["date"] == WEEK_END
    assert facts[1]["business_row"]["source_date"] == daily.DAY
    assert facts[1]["business_row"]["is_complete"] is False


@pytest.mark.parametrize(
    "extended,modern", [(False, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("actual,expected", [(5, 9), (9, 5)])
@pytest.mark.parametrize("layer", ["envelope", "wire"])
def test_type5_type9_cross_rejection(extended, modern, actual, expected, layer):
    doc = daily.capture(extended=extended, modern=modern, period=actual)
    route = ("exhq", 99, 5, "TEST99") if extended else ("standard", 1, None, "009999")
    if layer == "wire":
        (doc["request"] if modern else doc)["period"] = expected
    with pytest.raises(ContractError):
        decode_capture(doc, route, expected_period=expected)
    if actual == 5 and not extended and modern and layer == "envelope":
        with pytest.raises(ContractError):
            decode_daily_receipt(doc, index=True)  # Type9 remains the default.
        with pytest.raises(ContractError):
            decode_capture(doc, route)


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize(
    "tamper", ["market", "code", "start", "count", "response_id", "response_route"]
)
def test_weekly_request_and_response_identity(tmp_path, extended, tamper):
    row, doc, path = weekly_archive(tmp_path, extended=extended, compressed=False)
    if tamper in {"market", "code", "start", "count"}:
        doc["request"][tamper] = dict(market=0, code="BAD", start=18, count=31)[tamper]
    else:
        wire = bytearray(b64decode(doc["response_wire"]))
        wire[5 if tamper == "response_id" else (16 if extended else 10)] ^= 1
        doc["response_wire"] = b64encode(wire).decode()
    path.write_text(json.dumps(doc))
    row["evidence_sha256"] = digest(path.read_bytes())
    result = report(row, tmp_path)
    assert result["business_row"]["source_date"] == daily.DAY
    assert result["evidence_gaps"]
    assert result["originals"][0]["verification"] != "verified"


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume", "amount"])
def test_weekly_six_values_including_unqualified_nulls(tmp_path, extended, field):
    row, _, _ = weekly_archive(tmp_path, extended=extended)
    row[field] = (row[field] or Decimal(0)) + 1
    result = report(row, tmp_path)
    assert "index_original_values" in result["evidence_gaps"]
    assert result["originals"][0]["verification"] != "verified"


@pytest.mark.parametrize(
    "changes,gap",
    [
        ({"is_complete": True}, "index_original_completion"),
        ({"week_end": None}, "index_original_completion_calendar_missing"),
        ({"week_end": WEEK_END + timedelta(days=7)}, "index_original_week_end"),
        ({"slot": daily.DAY - timedelta(days=7)}, "index_original_week_slot"),
        ({"source_date": WEEK_END}, "index_original_source_date"),
        ({"source_date": COMPLETE}, "index_original_week_slot"),
        (
            {"observed_at": daily.RECEIVED + daily.TICK},
            "index_original_observation_clock",
        ),
    ],
)
def test_wrong_source_week_completion_and_clock_keep_published_fact(
    tmp_path, changes, gap
):
    row, _, _ = weekly_archive(tmp_path)
    row.update(changes)
    originals, gaps, received = retained_originals(
        row, archive_roots=[tmp_path], verify=True
    )
    assert gaps == [gap] and received is None
    assert originals[0]["record_binding"] == gap


@pytest.mark.parametrize("state", [False, True, None])
@pytest.mark.parametrize("source_day", [daily.DAY, WEEK_END])
@pytest.mark.parametrize("after_close", [False, True])
def test_completion_uses_original_reception_not_later_publication(
    tmp_path, state, source_day, after_close
):
    row, _, _ = weekly_archive(tmp_path)
    doc = daily.capture(period=5, extended=True, days=(COMPLETE, source_day))
    time = "07:05:00.000000001Z" if after_close else "07:04:59.999999999Z"
    raw_clock = f"{WEEK_END}T{time}"
    doc.update(
        requested_at=f"{WEEK_END}T07:04:58Z",
        received_at=raw_clock,
        completed_at=f"{WEEK_END}T07:06:00Z",
    )
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(doc))
    row.update(
        source_date=source_day,
        observed_at=datetime.fromisoformat(raw_clock),
        available_at=datetime.fromisoformat(doc["completed_at"]),
        is_complete=state,
        evidence_sha256=digest(b64decode(doc["response_wire"])),
    )
    _, gaps, received = retained_originals(row, archive_roots=[tmp_path], verify=True)
    expected = source_day == WEEK_END and after_close
    invalid = state is not None and state != expected
    assert gaps == (["index_original_completion"] if invalid else [])
    assert (received is None) == invalid


@pytest.mark.parametrize("extended", [False, True])
def test_duplicate_week_slot_cannot_bind_one_of_two_dates(tmp_path, extended):
    doc = daily.capture(
        period=5, extended=extended, days=(daily.DAY, daily.DAY + timedelta(days=1))
    )
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(doc))
    row = daily.row_for(doc, path, extended=extended)
    row.update(period="1w", week_end=WEEK_END, is_complete=False)
    assert report(row, tmp_path)["evidence_gaps"] == [
        "index_original_duplicate_week_slot"
    ]


@pytest.mark.parametrize("extended", [False, True])
def test_weekly_stream_period_label_and_companion_files(tmp_path, extended):
    row, doc, _ = weekly_archive(tmp_path, extended=extended, compressed=False)
    daily.stream_files(tmp_path, row, doc, extended=extended)
    result = report(row, tmp_path)
    assert result["evidence_gaps"] == []
    label = ("ExBars" if extended else "GetIndex") + "Week"
    assert len(result["originals"]) == 3
    for original in result["originals"]:
        assert original["verification"] == "verified"
        assert original["selector"]["period"] == "1w"
        assert original["selector"]["projection_operation"] == label
    assert result["originals"][0]["selector"]["request"]["period"] == 5
    daily.stream_files(
        tmp_path, row, doc, extended=extended, label=label.replace("Week", "Day")
    )
    assert report(row, tmp_path)["evidence_gaps"] == ["index_stream_projection_unique"]


def test_weekly_versions_releases_and_visibility_use_existing_gates(tmp_path):
    row, _, _ = weekly_archive(tmp_path)
    newer = dict(row, release_id="b" * 64, available_at=daily.PUBLISHED + daily.TICK)
    conn = daily.Connection([row, newer])
    conn.events = conn.events[:1]
    pin = ("--revision", daily.VERSION, "--release-id", row["release_id"])
    assert (
        cli.lookup(conn, args_for(tmp_path, *pin, as_of=daily.PUBLISHED - daily.TICK))
        is None
    )
    assert cli.lookup(conn, args_for(tmp_path, *pin))["release_id"] == row["release_id"]
    assert (
        cli.lookup(conn, args_for(tmp_path, as_of=daily.PUBLISHED + daily.TICK))[
            "release_id"
        ]
        == newer["release_id"]
    )
    assert (
        cli.lookup(conn, args_for(tmp_path, *pin, as_of=daily.PUBLISHED + daily.TICK))[
            "release_id"
        ]
        == row["release_id"]
    )
    assert (
        cli.lookup(conn, args_for(tmp_path, "--revision", "directory-current")) is None
    )
    assert cli.lookup(conn, args_for(tmp_path, "--release-id", "0" * 64)) is None
    successor = dict(
        row, source_version=daily.VERSION + "-successor", release_id="e" * 64
    )
    versions = daily.Connection([row, successor])
    assert (
        cli.lookup(versions, args_for(tmp_path))["source_version"]
        == successor["source_version"]
    )
    assert (
        cli.lookup(versions, args_for(tmp_path, "--revision", daily.VERSION))[
            "release_id"
        ]
        == row["release_id"]
    )
    assert (
        cli.lookup(
            versions,
            args_for(
                tmp_path,
                "--revision",
                daily.VERSION,
                "--release-id",
                successor["release_id"],
            ),
        )
        is None
    )
    conn.decisions[0].update(decision="withdraw")
    assert cli.lookup(conn, args_for(tmp_path)) is None
    conn.decisions[0].update(decision="restore")
    conn.revoked.add((daily.EXTENDED, "1w"))
    with pytest.raises(ContractError, match="route_not_admitted"):
        cli.lookup(conn, args_for(tmp_path, "--security-id", daily.EXTENDED))


def test_weekly_retained_release_and_request_range_remain_distinct(tmp_path):
    row, _, _ = weekly_archive(
        tmp_path,
        extended=False,
        modern=False,
        kind="jsonl",
        version="read-through:17:32",
    )
    result = report(row, tmp_path)
    assert result["evidence_gaps"] == []
    assert result["publication"]["kind"] == "retained_release"
    assert result["publication_id"] == row["release_id"]
    assert result["received_at_raw"] == daily.RAW_CLOCK
    row["source_version"] = "read-through:18:32"
    assert report(row, tmp_path)["evidence_gaps"] == [
        "index_original_read_through_request"
    ]


@pytest.mark.parametrize("missing", ["root", "file", "event_root"])
def test_weekly_missing_archive_retains_fact_and_cli_exit3(
    tmp_path, monkeypatch, capsys, missing
):
    row, _, path = weekly_archive(tmp_path)
    if missing == "file":
        path.unlink()
    elif missing == "event_root":
        row["evidence_ref"] = path.name
    conn = daily.Connection([row])
    monkeypatch.setattr(cli, "connect", lambda: nullcontext(conn))
    args = args_for(None if missing == "root" else tmp_path)
    # Build CLI argv from the same public parser; do not bypass exit handling.
    argv = ["--as-of", daily.PUBLISHED.isoformat(), "--verify-originals"]
    for root in args.archive_root:
        argv += ["--archive-root", str(root)]
    argv += ["index-bars", daily.ID, "1w", str(daily.DAY)]  # Default schema binding.
    assert cli.main(argv) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "found" and result["evidence_gaps"]
    assert result["source_version"] == daily.VERSION
    assert result["business_row"]["source_date"] == str(daily.DAY)
    assert result["business_row"]["is_complete"] is False
