"""Deterministic product-reader boundaries and independent P0 receipt binding."""

import json
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_corrections as lineage
from market_data_foundation.historical import lineage_stock_wire
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from market_data_foundation.storage.tdx_daily_pg import Bar
from scripts import mdf_record_lineage as cli

# All instrument, publication, clock and quote data are synthetic.
CODE = "999999"
OTHER_CODE = "999998"
DAY = date(2004, 5, 17)
OLD_RECEIVED = datetime(2004, 5, 17, 7, 5, 0, 123456, UTC)
NEW_RECEIVED = OLD_RECEIVED + timedelta(days=1, seconds=10)
OLD_AVAILABLE = OLD_RECEIVED + timedelta(milliseconds=300)
AVAILABLE = NEW_RECEIVED + timedelta(milliseconds=400)
OLD_BATCH = "p0-" + "1" * 32
NEW_BATCH = "p0-" + "2" * 32
OLD_VALUES = (20340, 21460, 19990, 20570, 12345, 249008000)
NEW_VALUES = (*OLD_VALUES[:4], 12346, OLD_VALUES[-1])


def correction(*, batch=NEW_BATCH, new=NEW_VALUES, available=AVAILABLE):
    rows = []
    for field, before, after in zip(lineage._FIELDS, OLD_VALUES, new, strict=True):
        if before == after:
            continue
        rows.append(
            dict(
                market=1,
                instrument=CODE,
                trading_day=DAY,
                period="1d",
                basis="native_projection",
                field=field,
                old_value=before,
                new_value=after,
                unit="hand" if field == "volume" else "0.001 CNY",
                old_source=lineage.PRIMARY_SOURCE,
                old_batch_id=OLD_BATCH,
                old_digest=Bar(1, CODE, DAY, OLD_VALUES).value_digest,
                old_received_at=OLD_RECEIVED,
                old_changed_at=OLD_RECEIVED + timedelta(milliseconds=20),
                old_available_at=OLD_AVAILABLE,
                new_source=lineage.PRIMARY_SOURCE,
                new_batch_id=batch,
                new_digest=Bar(1, CODE, DAY, new).value_digest,
                new_received_at=NEW_RECEIVED,
                new_changed_at=NEW_RECEIVED + timedelta(milliseconds=20),
                new_available_at=available,
                available_at=max(OLD_AVAILABLE, available),
                reason="vendor_correction_or_unknown",
            )
        )
    return rows


class ProductConnection:
    """Supply recorded product rows; only the cutoff/key filters are simulated.

    No write, provider, connection or transaction API is available to the lookup.
    SQL assertions also keep selection on the product function, with left joins
    for optional request evidence and the complete source/batch/business key.
    """

    def __init__(self, rows, details=None):
        self.rows = rows
        self.details = details or {}
        self.calls = []

    def cursor(self, *, row_factory):
        assert row_factory is lineage.dict_row
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, query, args):
        self.calls.append((query, args))
        if "mdf_stock.daily_corrections_at(" in query:
            assert "cutoff=>%(cutoff)s" in query
            assert "start_day=>%(day)s, end_day=>%(day)s" in query
            assert "page_offset=>%(offset)s, page_limit=>1000" in query
            rows = [
                r
                for r in self.rows
                if (r["market"], r["instrument"], r["trading_day"])
                == (args["market"], args["code"], args["day"])
                and r["old_available_at"] <= args["cutoff"]
                and r["new_available_at"] <= args["cutoff"]
            ]
            return SimpleNamespace(
                fetchall=lambda: rows[args["offset"] : args["offset"] + 1000]
            )
        assert "FROM mdf_tdx_daily.bars_daily_corrections c" in query
        assert query.count("LEFT JOIN mdf_tdx_daily.source_refresh_batches") == 2
        assert "o.source,o.batch_id,o.market,o.instrument,o.period,o.basis" in query
        assert "n.source,n.batch_id,n.market,n.instrument,n.period,n.basis" in query
        assert (
            "c.source,c.batch_id,c.market,c.instrument,c.trading_day,c.period,c.basis"
            in query
        )
        return SimpleNamespace(fetchone=lambda: self.details.get(args["batch"]))


def lookup(conn, **kwargs):
    return lineage.lookup_stock_correction(
        conn,
        **dict(dict(exchange="SH", code=CODE, day=DAY, cutoff=AVAILABLE), **kwargs),
    )


def delta(value):
    sign = 64 if value < 0 else 0
    value = abs(value)
    parts = [value & 63 | sign]
    value >>= 6
    while value:
        parts[-1] |= 128
        parts.append(value & 127)
        value >>= 7
    return bytes(parts)


def capture(
    batch, received, values, *, compressed, setup, market=1, days=None, count=32
):
    if days is None:
        days = (DAY - timedelta(days=3), DAY)
    request = dict(
        id=batch[3:],
        operation="GetKline",
        market=market,
        code=CODE,
        start=0,
        count=count,
    )
    sent = request_wire(SimpleNamespace(**request), 7)
    body, bars, records = bytearray(struct.pack("<H", len(days))), [], []
    last = 0
    # The target is not the first decoded row; price context must be retained.
    for trading_day in days:
        op, hi, lo, cl, volume, amount = values
        record = struct.pack("<I", int(trading_day.strftime("%Y%m%d")))
        record += b"".join(delta(v) for v in (op - last, cl - op, hi - op, lo - op))
        record += struct.pack("<ff", volume, amount / 1000)
        records.append(record)
        body.extend(record)
        bars.append(
            dict(
                Time=trading_day.isoformat() + "T15:00:00+08:00",
                Open=op,
                High=hi,
                Low=lo,
                Close=cl,
                Volume=volume,
                Amount=amount,
                Last=last,
                UpCount=0,
                DownCount=0,
                Order=0,
            )
        )
        last = cl
    wire_body = zlib.compress(body) if compressed else bytes(body)
    response = (
        b"\xb1\xcb\x74\x00\x00"
        + sent[1:5]
        + b"\x00"
        + sent[10:12]
        + struct.pack("<HH", len(wire_body), len(body))
        + wire_body
    )
    if setup:
        response = b"\xb1\xcb\x74\x00" + bytes(6) + b"\x0d\x00" + bytes(4) + response
    return dict(
        classification="retained_raw",
        sdk_release=lineage.V100_DRIVER_SDK_RELEASE,
        request=request,
        requested_at=(received - timedelta(milliseconds=20)).isoformat(),
        # Preserve the nanosecond text while comparing the persisted PG micros.
        received_at=received.strftime("%Y-%m-%dT%H:%M:%S.%f") + "719Z",
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=dict(Count=len(bars), List=bars),
    ), records


@pytest.mark.parametrize("compressed", [False, True])
def test_decode_daily_receipt_accepts_800_row_initialization_page(compressed):
    start = DAY - timedelta(weeks=160)
    days = [
        start + timedelta(days=7 * week + weekday)
        for week in range(160)
        for weekday in range(5)
    ]
    obj, records = capture(
        OLD_BATCH,
        OLD_RECEIVED,
        OLD_VALUES,
        compressed=compressed,
        setup=False,
        days=days,
        count=800,
    )
    response = b64decode(obj["response_wire"])
    wire_size, body_size = struct.unpack_from("<HH", response, 12)
    assert body_size == 2 + sum(map(len, records)) > 8192
    assert (wire_size != body_size) is compressed

    decoded = lineage_stock_wire.decode_daily_receipt(obj)

    assert len(decoded) == 800
    assert [entry["value"]["Time"] for entry in decoded] == [
        f"{day}T15:00:00+08:00" for day in days
    ]
    assert decoded[-1]["value"]["Volume"] == OLD_VALUES[4]


def proof_for(obj, raw):
    return dict(
        request_index=0,
        received_at=obj["received_at"],
        line_sha256=digest(raw),
        request_sha256=digest(b64decode(obj["request_wire"])),
        wire_sha256=digest(b64decode(obj["response_wire"])),
        projection_sha256=lineage.projection_digest(obj["source_projection"]),
    )


def archive(tmp_path, *, compressed=False, setup=False, market=1, new=NEW_VALUES):
    detail, files, records = {}, {}, {}
    for role, batch, received, values in (
        ("old", OLD_BATCH, OLD_RECEIVED, OLD_VALUES),
        ("new", NEW_BATCH, NEW_RECEIVED, new),
    ):
        obj, body_records = capture(
            batch, received, values, compressed=compressed, setup=setup, market=market
        )
        # P0 receipts use compact canonical JSON; also exercise whitespace-safe
        # locating with a pretty printed receipt on the new side.
        raw = encoded(obj) if role == "old" else json.dumps(obj, indent=2).encode()
        path = tmp_path / role / (batch[3:] + ".json")
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
        detail.update(
            {
                role + "_values": list(values),
                role + "_evidence": [proof_for(obj, raw)],
                role + "_batch_digest": ("a" if role == "old" else "b") * 64,
                role + "_batch_observed_at": received,
                role + "_batch_admitted_at": received + timedelta(milliseconds=20),
            }
        )
        files[role] = path
        records[role] = body_records
    return detail, files, records


@pytest.mark.parametrize(
    "revision", [None, NEW_BATCH, lineage.PRIMARY_SOURCE + "/" + NEW_BATCH]
)
def test_visibility_boundary_and_pin_never_see_future(revision):
    conn = ProductConnection(correction())
    assert (
        lookup(conn, cutoff=AVAILABLE - timedelta(microseconds=1), revision=revision)
        is None
    )
    assert len(conn.calls) == 1
    result = lookup(conn, revision=revision)
    assert result["revision"] == NEW_BATCH
    assert result["available_at"] == AVAILABLE
    assert result["changes"] == [
        dict(
            field="volume",
            old_value=OLD_VALUES[4],
            new_value=NEW_VALUES[4],
            unit="hand",
        )
    ]
    assert result["old"]["received_at"] == OLD_RECEIVED
    assert result["new"]["received_at"] == result["received_at"] == NEW_RECEIVED
    assert result["old"]["available_at"] == OLD_AVAILABLE
    assert result["old"]["publication_id"] == dict(
        source=lineage.PRIMARY_SOURCE, batch_id=OLD_BATCH
    )
    assert (
        result["publication_id"]
        == result["new"]["publication_id"]
        == dict(source=lineage.PRIMARY_SOURCE, batch_id=NEW_BATCH)
    )
    assert result["old"]["value_digest"] == correction()[0]["old_digest"]
    report = evidence_report(result, verify=True)
    assert report["state"] == "found"
    assert [o["verification"] for o in report["originals"]] == ["metadata_missing"] * 2
    assert all(o["sha256"] is None for o in result["originals"])


def test_both_publications_required_and_missing_keys_return_none():
    row = correction()[0]
    row["old_available_at"] = AVAILABLE + timedelta(seconds=1)
    conn = ProductConnection([row])
    assert lookup(conn) is None
    assert lookup(ProductConnection(correction()), code=OTHER_CODE) is None
    assert lookup(ProductConnection(correction()), exchange="SZ") is None
    assert lookup(ProductConnection(correction()), day=DAY - timedelta(days=1)) is None
    assert lookup(ProductConnection(correction()), revision="absent-batch") is None
    assert evidence_report(None) == {"state": "not_available"}


def test_one_version_keeps_every_changed_field_and_native_units():
    changed = (20660, 22110, 19330, 21550, NEW_VALUES[4], 299016000)
    conn = ProductConnection(
        correction(new=changed),
        {NEW_BATCH: dict(old_values=OLD_VALUES, new_values=changed)},
    )
    result = lookup(conn)
    assert [c["field"] for c in result["changes"]] == list(lineage._FIELDS)
    assert result["old"]["values"] == dict(
        zip(lineage._FIELDS, OLD_VALUES, strict=True)
    )
    assert result["new"]["values"] == dict(zip(lineage._FIELDS, changed, strict=True))
    assert result["units"] == dict(
        open="0.001 CNY",
        high="0.001 CNY",
        low="0.001 CNY",
        close="0.001 CNY",
        volume="hand",
        amount="0.001 CNY",
    )
    assert [c["unit"] for c in result["changes"]] == list(result["units"].values())


def test_default_latest_and_pin_older_across_product_page_boundary():
    changed = (20660, 22110, *NEW_VALUES[2:])
    newest = []
    for number in range(333):
        newest.extend(
            correction(
                batch=f"later-{number}",
                new=changed,
                available=AVAILABLE + timedelta(seconds=400 - number),
            )
        )
    pinned = correction(new=changed)
    assert len(newest) == 999 and len(pinned) == 3
    conn = ProductConnection(newest + pinned)
    cutoff = AVAILABLE + timedelta(seconds=500)
    assert lookup(conn, cutoff=cutoff)["revision"] == "later-0"
    conn.calls.clear()
    result = lookup(conn, cutoff=cutoff, revision=NEW_BATCH)
    assert result["changes"] == [
        {k: r[k] for k in ("field", "old_value", "new_value", "unit")} for r in pinned
    ]
    assert [
        args["offset"] for query, args in conn.calls if "daily_corrections_at(" in query
    ] == [0, 1000]


@pytest.mark.parametrize(
    "compressed,setup", [(False, False), (True, False), (True, True)]
)
def test_both_realistic_receipts_have_exact_business_and_wire_locations(
    tmp_path, compressed, setup
):
    detail, files, records = archive(tmp_path, compressed=compressed, setup=setup)
    result = lookup(
        ProductConnection(correction(), {NEW_BATCH: detail}), archive_roots=[tmp_path]
    )
    report = evidence_report(result, verify=True, local_roots=[tmp_path])
    assert [o["verification"] for o in report["originals"]] == ["verified"] * 2
    for original in result["originals"]:
        role = original["role"]
        assert result[role]["evidence_state"] == original["binding_state"] == "bound"
        assert original["locator"] == str(files[role])
        raw = files[role].read_bytes()
        assert original["sha256"] == digest(raw)
        selector = original["selector"]
        assert selector["json_pointer"] == "/source_projection/List/1"
        assert selector["receipt_file_byte_range"] == [0, len(raw)]
        assert selector["receipt_received_at"].endswith("719Z")
        for field in ("request_wire", "response_wire"):
            a, b = selector[field]["file_byte_range"]
            assert selector[field]["sha256"] == digest(
                b64decode(raw[a:b], validate=True)
            )
        response = selector["response_wire"]
        a, b = response["file_byte_range"]
        wire = b64decode(raw[a:b])
        a, b = response["frame_byte_range"]
        assert a == (16 if setup else 0) and b == len(wire)
        body = wire[a + 16 : b]
        if compressed:
            body = zlib.decompress(body)
        assert response["body_encoding"] == ("zlib" if compressed else "identity")
        a, b = response["decoded_body_byte_range"]
        assert a == 2 + len(records[role][0])
        assert body[a:b] == records[role][1]
    assert result["old"]["batch_id"] == OLD_BATCH
    assert result["new"]["batch_id"] == NEW_BATCH
    assert result["old"]["batch_digest"] != result["new"]["batch_digest"]


@pytest.mark.parametrize(
    "case",
    ["no_roots", "missing_old", "missing_new", "missing_proof", "bad_digest", "escape"],
)
def test_business_record_survives_missing_or_unadmitted_originals(tmp_path, case):
    allowed = tmp_path / "allowed"
    detail, files, _ = archive(allowed)
    roots = [allowed]
    expected = "original_unavailable"
    missing_side = "new" if case == "missing_new" else "old"
    retained_side = "old" if missing_side == "new" else "new"
    if case == "no_roots":
        roots, expected = [], "archive_roots_required"
    elif case in {"missing_old", "missing_new"}:
        files[missing_side].unlink()
    elif case == "missing_proof":
        detail["old_evidence"] = None
        expected = "request_evidence_missing"
    elif case == "bad_digest":
        files["old"].write_bytes(b"corrupt")
        expected = "digest_mismatch"
    else:
        outside = tmp_path / "outside.json"
        files["old"].rename(outside)
        files["old"].symlink_to(outside)
        expected = "locator_not_admitted"
    result = lookup(
        ProductConnection(correction(), {NEW_BATCH: detail}), archive_roots=roots
    )
    report = evidence_report(result, verify=True, local_roots=roots)
    assert (
        report["state"] == "found"
        and result["changes"][0]["new_value"] == NEW_VALUES[4]
    )
    assert result[missing_side]["evidence_state"] == expected
    assert result["old"]["batch_id"] == OLD_BATCH
    assert result["old"]["received_at"] == OLD_RECEIVED
    assert result["new"]["batch_id"] == NEW_BATCH
    assert result["new"]["received_at"] == NEW_RECEIVED
    originals = {item["role"]: item for item in report["originals"]}
    assert originals[missing_side]["verification"] != "verified"
    if case != "no_roots":
        assert originals[retained_side]["verification"] == "verified"
    if case in {"missing_old", "missing_new"}:
        assert originals[missing_side]["locator"] is None
        assert "json_pointer" not in originals[missing_side]["selector"]


@pytest.mark.parametrize(
    "case",
    [
        "wire",
        "code",
        "market",
        "batch",
        "sdk",
        "clock",
        "digest",
        "projection",
        "values",
        "ambiguous",
        "invalid_json",
    ],
)
def test_hash_only_success_cannot_mask_false_business_binding(tmp_path, case):
    detail, files, _ = archive(tmp_path)
    obj = json.loads(files["old"].read_bytes())
    if case == "wire":
        raw = bytearray(b64decode(obj["request_wire"]))
        raw[12] = 0
        obj["request_wire"] = b64encode(raw).decode()
    elif case in {"code", "market", "batch"}:
        key = "id" if case == "batch" else case
        obj["request"][key] = {"code": OTHER_CODE, "market": 0, "id": "0" * 32}[key]
    elif case == "sdk":
        obj["sdk_release"] = "another-sdk"
    elif case == "clock":
        obj["received_at"] = NEW_RECEIVED.isoformat()
    elif case == "projection":
        obj["source_projection"]["List"][1]["Volume"] += 1
    raw = encoded(obj)
    files["old"].write_bytes(raw)
    detail["old_evidence"] = [proof_for(obj, raw)]
    if case == "digest":
        detail["old_evidence"][0]["wire_sha256"] = "0" * 64
    elif case == "values":
        detail["old_values"][4] += 1
    elif case == "ambiguous":
        detail["old_evidence"] *= 2
    elif case == "invalid_json":
        files["old"].write_bytes(b"null")
        detail["old_evidence"][0]["line_sha256"] = digest(b"null")
    result = lookup(
        ProductConnection(correction(), {NEW_BATCH: detail}), archive_roots=[tmp_path]
    )
    assert result["old"]["evidence_state"] != "bound"
    assert result["new"]["evidence_state"] == "bound"
    assert (
        evidence_report(result, verify=True, local_roots=[tmp_path])["originals"][0][
            "verification"
        ]
        != "verified"
    )
    assert result["changes"][0]["old_value"] == OLD_VALUES[4]


@pytest.mark.parametrize(
    ("day", "values", "state"),
    [
        (
            DAY + timedelta(days=1),
            OLD_VALUES,
            "tdx_correction_business_row_missing_or_ambiguous",
        ),
        (
            DAY,
            (*OLD_VALUES[:4], NEW_VALUES[4] + 2, OLD_VALUES[-1]),
            "tdx_correction_values",
        ),
    ],
)
def test_consistent_hashes_and_projection_still_require_correct_wire_day_and_values(
    tmp_path, day, values, state
):
    detail, files, _ = archive(tmp_path, compressed=True, setup=True)
    wrong, _ = capture(
        OLD_BATCH,
        OLD_RECEIVED,
        values,
        compressed=True,
        setup=True,
        days=(DAY - timedelta(days=3), day),
    )
    raw = encoded(wrong)
    files["old"].write_bytes(raw)
    detail["old_evidence"] = [proof_for(wrong, raw)]
    result = lookup(
        ProductConnection(correction(), {NEW_BATCH: detail}), archive_roots=[tmp_path]
    )
    report = evidence_report(result, verify=True, local_roots=[tmp_path])
    old, new = report["originals"]
    assert report["state"] == "found"
    assert result["old"]["evidence_state"] == state
    assert result["changes"][0] == dict(
        field="volume", old_value=OLD_VALUES[4], new_value=NEW_VALUES[4], unit="hand"
    )
    assert old["locator"] is None and old["verification"] != "verified"
    assert old["selector"]["candidate_locator"] == str(files["old"])
    assert new["verification"] == "verified"


@pytest.mark.parametrize("exchange,market", [("SZ", 0), ("BJ", 2)])
def test_other_product_markets_reuse_mapping_and_decode_without_provider_fallback(
    tmp_path, exchange, market
):
    detail, _, _ = archive(tmp_path, market=market)
    rows = correction()
    for row in rows:
        row["market"] = market
    result = lookup(
        ProductConnection(rows, {NEW_BATCH: detail}),
        exchange=exchange,
        archive_roots=[tmp_path],
    )
    assert result["key"]["market"] == market
    assert all(o["binding_state"] == "bound" for o in result["originals"])
    rows[0]["old_source"] = "controlled-secondary"
    result = lookup(
        ProductConnection(rows, {NEW_BATCH: detail}),
        exchange=exchange,
        archive_roots=[tmp_path],
    )
    assert result["old"]["evidence_state"] == "provider_binding_not_supported"


def test_missing_detail_does_not_invent_snapshot_hash_or_drop_published_fact():
    result = lookup(ProductConnection(correction()))
    assert result["observed_at"] is None
    assert result["old"]["values"] is None
    assert result["new"]["batch_digest"] is None
    assert all(
        o["sha256"] is None and o["locator"] is None for o in result["originals"]
    )


@pytest.mark.parametrize(
    "change",
    [
        dict(exchange="sh"),
        dict(code=CODE[:-1]),
        dict(day=DAY.isoformat()),
        dict(cutoff=AVAILABLE.replace(tzinfo=None)),
        dict(revision=1),
    ],
)
def test_invalid_inputs_fail_before_db_access(change):
    conn = ProductConnection([])
    with pytest.raises(ContractError):
        lookup(conn, **change)
    assert conn.calls == []


class CliConnection(ProductConnection):
    @contextmanager
    def transaction(self):
        yield

    def execute(self, query, args=None):
        if args is None:
            assert query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            self.calls.append((query, None))
            return None
        return super().execute(query, args)


@pytest.mark.parametrize(
    "case,exit_code", [("published", 0), ("early", 1), ("missing_new", 3)]
)
def test_stock_correction_command_reports_published_or_partial_evidence(
    tmp_path, monkeypatch, capsys, case, exit_code
):
    detail, files, _ = archive(tmp_path, compressed=True, setup=True)
    if case == "missing_new":
        files["new"].unlink()
    conn = CliConnection(correction(), {NEW_BATCH: detail})
    monkeypatch.setattr(cli, "connect", lambda: conn)
    cutoff = AVAILABLE - timedelta(microseconds=1) if case == "early" else AVAILABLE

    assert (
        cli.main(
            [
                "--as-of",
                cutoff.isoformat(),
                "--archive-root",
                str(tmp_path),
                "--verify-originals",
                "stock-correction",
                "sh",
                CODE,
                DAY.isoformat(),
                "--revision",
                NEW_BATCH,
            ]
        )
        == exit_code
    )
    report = json.loads(capsys.readouterr().out)
    assert (
        conn.calls[0][0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    if case == "early":
        assert report == {"state": "not_available"}
        return
    assert report["state"] == "found"
    assert report["key"] == dict(
        exchange="SH", market=1, code=CODE, day=DAY.isoformat()
    )
    assert report["revision"] == NEW_BATCH
    assert report["changes"] == [
        dict(
            field="volume",
            old_value=OLD_VALUES[4],
            new_value=NEW_VALUES[4],
            unit="hand",
        )
    ]
    assert report["originals"][0]["verification"] == "verified"
    if case == "published":
        assert report["originals"][1]["verification"] == "verified"
    else:
        assert report["new"]["evidence_state"] == "original_unavailable"
        assert report["originals"][1]["verification"] != "verified"


@pytest.mark.parametrize(
    "code,day", [(CODE, DAY.strftime("%Y%m%d")), ("９" + CODE[1:], DAY.isoformat())]
)
def test_stock_correction_command_rejects_malformed_keys_without_connection(
    monkeypatch, code, day
):
    monkeypatch.setattr(
        cli, "connect", lambda: pytest.fail("unexpected database connect")
    )
    with pytest.raises(SystemExit) as error:
        cli.main(
            ["--as-of", AVAILABLE.isoformat(), "stock-correction", "SH", code, day]
        )
    assert error.value.code == 2
