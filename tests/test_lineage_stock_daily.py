"""Synthetic PIT publications and native frames through the public CLI dispatch."""

import json
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_stock_daily as lineage
from market_data_foundation.historical.tdx_p0_source import encoded
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from market_data_foundation.runtime.tdx_watchlist import V100_DRIVER_SDK_RELEASE
from market_data_foundation.storage.tdx_daily_pg import Bar
from market_data_foundation.storage.tdx_daily_pg import digest as projection_digest
from scripts import mdf_record_lineage as cli

# Invented keys, clocks, batches and values; no retained production samples.
DAY = date(2042, 6, 9)
RECEIVED = datetime(2042, 6, 9, 7, 12, 0, 123456, UTC)
TICK = timedelta(microseconds=1)
FIRST, CONFIRM, SECOND = ("p0-" + digit * 32 for digit in "123")
VALUES = (3200, 3204, 3199, 3203, 321, 34567000)
UPDATED = (3210, 3214, 3209, 3213, 322, 34568000)
CODES = {0: "003999", 1: "605999", 2: "929999"}


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("external I/O is forbidden in the daily lineage fixtures")

    monkeypatch.setattr(cli, "connect", forbidden)
    monkeypatch.setattr(cli, "garage_reader", forbidden)
    monkeypatch.setattr("psycopg.connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr(
        "market_data_foundation.historical.tdx_p0_source.GoDailySource.request",
        forbidden,
    )


def delta(value):
    parts = [abs(value) & 63 | (64 if value < 0 else 0)]
    remaining = abs(value) >> 6
    while remaining:
        parts[-1] |= 128
        parts.append(remaining & 127)
        remaining >>= 7
    return bytes(parts)


def receipt(batch, received, values, market, *, compressed, setup):
    request = dict(
        id=batch[3:],
        operation="GetKline",
        market=market,
        code=CODES[market],
        start=17,
        count=32,
    )
    sent = request_wire(SimpleNamespace(**request), 7)
    body, projected, records = bytearray(struct.pack("<H", 2)), [], []
    last = 0
    for day in (DAY - timedelta(days=1), DAY):
        op, hi, lo, cl, volume, amount = values
        record = struct.pack("<I", int(day.strftime("%Y%m%d")))
        record += b"".join(delta(v) for v in (op - last, cl - op, hi - op, lo - op))
        record += struct.pack("<ff", volume, amount / 1000)
        records.append(record)
        body.extend(record)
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
                UpCount=0,
                DownCount=0,
            )
        )
        last = cl
    payload = zlib.compress(body) if compressed else body
    frame = (
        bytes.fromhex("b1cb740000")
        + sent[1:5]
        + b"\0"
        + sent[10:12]
        + struct.pack("<HH", len(payload), len(body))
        + payload
    )
    if setup:
        frame = bytes.fromhex("b1cb7400") + bytes(6) + b"\x0d\0" + bytes(4) + frame
    return dict(
        classification="retained_raw",
        sdk_release=V100_DRIVER_SDK_RELEASE,
        request=request,
        requested_at=(received - TICK).isoformat(),
        received_at=received.strftime("%Y-%m-%dT%H:%M:%S.%f") + "719Z",
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(frame).decode(),
        source_projection=dict(Count=2, List=projected),
    ), records


def proof(capture, raw):
    return dict(
        request_index=0,
        received_at=capture["received_at"],
        line_sha256=digest(raw),
        request_sha256=digest(b64decode(capture["request_wire"])),
        wire_sha256=digest(b64decode(capture["response_wire"])),
        projection_sha256=projection_digest(capture["source_projection"]),
    )


class ProductFixture:
    """Serve synthetic SQL rows while retaining real PgStore roster selection.

    SQL shape assertions pin the shared PIT query and complete evidence keys.
    This simulates results, and does not claim PostgreSQL execution coverage.
    """

    def __init__(self, root, *, market=1, compressed=False, setup=False, roster=True):
        self.market, self.calls, self.transactions = market, [], 0
        self.roster = roster
        self.rows, self.publications, self.details, self.files, self.records = (
            [],
            [],
            {},
            {},
            {},
        )
        for ordinal, (batch, values) in enumerate(
            ((FIRST, VALUES), (CONFIRM, VALUES), (SECOND, UPDATED))
        ):
            received = RECEIVED + timedelta(days=ordinal)
            available = received + timedelta(seconds=1)
            self.publications.append(
                dict(
                    source=lineage.PRIMARY_SOURCE,
                    batch_id=batch,
                    available_at=available,
                )
            )
            if batch != CONFIRM:
                self.rows.append(
                    dict(
                        market=market,
                        instrument=CODES[market],
                        trading_day=DAY,
                        **dict(zip(lineage._FIELDS, values, strict=True)),
                        received_at=received,
                        available_at=available,
                        source=lineage.PRIMARY_SOURCE,
                        batch_id=batch,
                        archive_choices=1,
                    )
                )
            capture, records = receipt(
                batch, received, values, market, compressed=compressed, setup=setup
            )
            raw = json.dumps(capture, indent=2).encode()
            path = root / "synthetic-job" / (batch[3:] + ".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            self.files[batch], self.records[batch] = path, records
            self.details[batch] = dict(
                evidence=[proof(capture, raw)],
                confirmed_days=[DAY],
                last_confirmed_at=received,
                admitted_at=received + TICK,
                batch_digest=digest(batch.encode()),
                value_digest=Bar(market, CODES[market], DAY, values).value_digest,
            )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    @contextmanager
    def transaction(self):
        self.transactions += 1
        yield

    def cursor(self, *, row_factory):
        assert row_factory is lineage.dict_row
        return self

    def execute(self, query, params=None):
        self.calls.append((query, params))
        rows = []
        if params is None:
            assert query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        elif "SELECT source,batch_id,available_at FROM" in query:
            assert "available_at<=%(cutoff)s" in query
            assert "source || '/' || batch_id=%(revision)s" in query
            rows = [
                p
                for p in self.publications
                if p["available_at"] <= params["cutoff"]
                and params["revision"]
                in (p["batch_id"], p["source"] + "/" + p["batch_id"])
            ]
        elif "SELECT * FROM mdf_tdx_daily.p0_universes" in query:
            assert "available_at <= %s" in query and "bool_and" in query
            assert params[-1] == DAY.isoformat()
            if self.roster:
                rows = [dict(snapshot_id="synthetic-roster")]
        elif "SELECT market,instrument,name,evidence FROM" in query:
            assert params == ("synthetic-roster",)
            rows = [dict(market=self.market, instrument=CODES[self.market])]
        elif "FROM versions v LIMIT 2" in query:
            scope = (
                "b.trading_day=%(start)s AND b.market=%(market)s "
                "AND b.instrument=%(instrument)s AND "
                + lineage.member_scope(self.roster)
            )
            assert query.startswith(lineage.visible_versions(scope))
            assert "count(DISTINCT (a.source,a.batch_id" in query
            assert params["start"] == params["end"] == DAY
            assert params["snapshot"] == ("synthetic-roster" if self.roster else None)
            eligible = [
                r
                for r in self.rows
                if r["available_at"] <= params["cutoff"]
                and (r["market"], r["instrument"])
                == (params["market"], params["instrument"])
            ]
            rows = eligible[-1:]
        else:
            assert "LEFT JOIN LATERAL" in query and "UNION" in query
            assert (
                "SELECT old_digest FROM mdf_tdx_daily.bars_daily_corrections" in query
            )
            assert (
                "value_source,batch_id,market,instrument,trading_day,period,basis"
                in query
            )
            assert (
                "old_source,old_batch_id,market,instrument,trading_day,period,basis"
                in query
            )
            assert "r.source,r.batch_id,r.market,r.instrument,r.period,r.basis" in query
            assert params["source"] == self.rows[-1]["source"]
            detail = self.details.get(params["batch"])
            rows = detail if isinstance(detail, list) else [detail] if detail else []
        self.result = rows
        return self

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


def run_cli(
    monkeypatch,
    capsys,
    fixture,
    *,
    cutoff=None,
    revision=None,
    roots=(),
    verify=True,
    extra=(),
):
    monkeypatch.setattr(cli, "connect", lambda: fixture)
    args = ["--as-of", (cutoff or fixture.publications[-1]["available_at"]).isoformat()]
    if verify:
        args += ["--verify-originals"]
    for root in roots:
        args += ["--archive-root", str(root)]
    args += [
        "stock-bars",
        {0: "sz", 1: "sh", 2: "bj"}[fixture.market],
        CODES[fixture.market],
        str(DAY),
        *extra,
    ]
    if revision is not None:
        args += ["--revision", revision]
    code = cli.main(args)
    report = json.loads(capsys.readouterr().out)
    assert fixture.transactions == 1
    assert fixture.calls[0] == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        None,
    )
    return code, report


@pytest.mark.parametrize("market", [0, 1, 2])
@pytest.mark.parametrize(
    "compressed,setup", [(False, False), (True, False), (True, True)]
)
def test_cli_latest_binds_request_native_row_six_values_and_digests(
    tmp_path, monkeypatch, capsys, market, compressed, setup
):
    fixture = ProductFixture(
        tmp_path, market=market, compressed=compressed, setup=setup
    )
    code, result = run_cli(
        monkeypatch, capsys, fixture, roots=[tmp_path], extra=["--period", "1d"]
    )
    assert code == 0 and result["state"] == "found" and result["evidence_gaps"] == []
    assert result["revision"] == lineage.PRIMARY_SOURCE + "/" + SECOND
    assert result["publication_id"] == dict(
        source=lineage.PRIMARY_SOURCE, batch_id=SECOND
    )
    assert tuple(result["business_row"][k] for k in lineage._FIELDS) == UPDATED
    assert (
        result["value_digest"] == Bar(market, CODES[market], DAY, UPDATED).value_digest
    )
    assert result["batch_digest"] == fixture.details[SECOND]["batch_digest"]
    assert result["units"] == dict(price="0.001 CNY", amount="0.001 CNY", volume="hand")
    original = result["originals"][0]
    raw = fixture.files[SECOND].read_bytes()
    assert (
        original["verification"] == "verified"
        and original["record_binding"] == "matched"
    )
    assert original["sha256"] == digest(raw) and original["verified_bytes"] == len(raw)
    selector = original["selector"]
    assert selector["request"] == dict(
        id=SECOND[3:],
        operation="GetKline",
        market=market,
        code=CODES[market],
        start=17,
        count=32,
    )
    assert selector["json_pointer"] == "/source_projection/List/1"
    assert selector["value_digest"] == result["value_digest"]
    assert selector["receipt_file_byte_range"] == [0, len(raw)]
    assert selector["receipt_received_at"].endswith("719Z")
    assert result["received_at_raw"] == selector["receipt_received_at"]
    for field in ("request_wire", "response_wire"):
        a, b = selector[field]["file_byte_range"]
        assert digest(b64decode(raw[a:b])) == selector[field]["sha256"]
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
    assert a == 2 + len(fixture.records[SECOND][0])
    assert body[a:b] == fixture.records[SECOND][1]


@pytest.mark.parametrize(
    "at,selected",
    [
        ("first_before", None),
        ("first_at", FIRST),
        ("second_before", FIRST),
        ("second_at", SECOND),
    ],
)
@pytest.mark.parametrize("pin", [False, True, "qualified"])
def test_cli_publication_microsecond_boundary_and_exact_value_pin(
    tmp_path, monkeypatch, capsys, at, selected, pin
):
    fixture = ProductFixture(tmp_path)
    target = FIRST if at.startswith("first") else SECOND
    publication = next(p for p in fixture.publications if p["batch_id"] == target)
    cutoff = publication["available_at"] - (
        TICK if at.endswith("before") else timedelta()
    )
    revision = (
        (lineage.PRIMARY_SOURCE + "/" if pin == "qualified" else "") + target
        if pin
        else None
    )
    expected = None if pin and at.endswith("before") else selected
    code, result = run_cli(
        monkeypatch, capsys, fixture, cutoff=cutoff, revision=revision, roots=[tmp_path]
    )
    assert code == (1 if expected is None else 0)
    if expected is None:
        assert result == dict(state="not_available")
    else:
        assert result["batch_id"] == expected
        assert tuple(result["business_row"][k] for k in lineage._FIELDS) == (
            VALUES if expected == FIRST else UPDATED
        )


@pytest.mark.parametrize("revision", [FIRST, lineage.PRIMARY_SOURCE + "/" + FIRST])
def test_cli_historical_pin_uses_original_publication_not_latest_values(
    tmp_path, monkeypatch, capsys, revision
):
    fixture = ProductFixture(tmp_path)
    code, result = run_cli(
        monkeypatch, capsys, fixture, revision=revision, roots=[tmp_path]
    )
    assert code == 0 and result["batch_id"] == FIRST
    assert result["available_at"] == fixture.publications[0]["available_at"].isoformat(
        sep=" "
    )
    assert tuple(result["business_row"][k] for k in lineage._FIELDS) == VALUES
    query_params = next(p for q, p in fixture.calls if "FROM versions v LIMIT 2" in q)
    assert query_params["cutoff"] == fixture.publications[0]["available_at"]


@pytest.mark.parametrize(
    "revision", [CONFIRM, lineage.PRIMARY_SOURCE + "/" + CONFIRM, "absent"]
)
def test_cli_confirming_batch_is_not_a_value_version(
    tmp_path, monkeypatch, capsys, revision
):
    fixture = ProductFixture(tmp_path)
    code, result = run_cli(
        monkeypatch, capsys, fixture, revision=revision, roots=[tmp_path]
    )
    assert code == 1 and result == dict(state="not_available")


@pytest.mark.parametrize(
    "case,expected",
    [
        ("no_roots", "archive_roots_required"),
        ("missing", "original_unavailable"),
        ("sha", "digest_mismatch"),
        ("proof", "request_evidence_missing"),
        ("ambiguous_proof", "request_evidence_missing"),
        ("detail", "request_evidence_missing"),
        ("ambiguous_detail", "request_evidence_missing"),
        ("escape", "locator_not_admitted"),
        ("provider", "provider_binding_not_supported"),
    ],
)
def test_cli_missing_evidence_preserves_published_fact_without_verified_claim(
    tmp_path, monkeypatch, capsys, case, expected
):
    root = tmp_path / "admitted"
    fixture = ProductFixture(root)
    roots = [] if case == "no_roots" else [root]
    if case == "missing":
        fixture.files[SECOND].unlink()
    elif case == "sha":
        fixture.files[SECOND].write_bytes(b"damaged")
    elif case == "proof":
        fixture.details[SECOND]["evidence"] = None
    elif case == "ambiguous_proof":
        fixture.details[SECOND]["evidence"] *= 2
    elif case == "detail":
        fixture.details.pop(SECOND)
    elif case == "ambiguous_detail":
        fixture.details[SECOND] = [fixture.details[SECOND]] * 2
    elif case == "escape":
        outside = tmp_path / "outside.json"
        fixture.files[SECOND].rename(outside)
        fixture.files[SECOND].symlink_to(outside)
    elif case == "provider":
        for row in fixture.rows:
            row["source"] = "controlled-secondary"
    code, result = run_cli(monkeypatch, capsys, fixture, roots=roots)
    assert code == 3 and result["state"] == "found" and result["batch_id"] == SECOND
    assert tuple(result["business_row"][k] for k in lineage._FIELDS) == UPDATED
    assert expected in result["evidence_gaps"]
    assert result["originals"][0]["record_binding"] == expected
    assert result["originals"][0]["verification"] != "verified"
    assert result["received_at_raw"] is None


@pytest.mark.parametrize(
    "case",
    [
        "code",
        "market",
        "batch",
        "operation",
        "request_type",
        "request_range",
        "response_identity",
        "wire_value",
        "projection",
        "value",
        "value_digest",
        "request_sha",
        "wire_sha",
        "projection_sha",
        "received",
        "admission",
        "confirmed_day",
        "duplicate_day",
        "absent_day",
        "invalid_json",
    ],
)
def test_cli_hash_matching_bytes_require_full_record_binding(
    tmp_path, monkeypatch, capsys, case
):
    fixture = ProductFixture(tmp_path)
    path, detail = fixture.files[SECOND], fixture.details[SECOND]
    capture = json.loads(path.read_bytes())
    if case in ("code", "market", "batch", "operation"):
        key = "id" if case == "batch" else case
        capture["request"][key] = dict(
            code="605998", market=0, id="0" * 32, operation="GetCode"
        )[key]
    elif case in ("request_type", "request_range"):
        wire = bytearray(b64decode(capture["request_wire"]))
        wire[20 if case == "request_type" else 24] ^= 1
        capture["request_wire"] = b64encode(wire).decode()
    elif case in ("response_identity", "wire_value"):
        wire = bytearray(b64decode(capture["response_wire"]))
        wire[5 if case == "response_identity" else -1] ^= 1
        capture["response_wire"] = b64encode(wire).decode()
    elif case == "projection":
        capture["source_projection"]["List"][1]["Volume"] += 1
    elif case == "value":
        fixture.rows[-1]["volume"] += 1
    elif case == "value_digest":
        detail["value_digest"] = "0" * 64
    elif case == "received":
        capture["received_at"] = (RECEIVED + timedelta(days=3)).isoformat()
    elif case == "admission":
        detail["admitted_at"] = fixture.publications[-1]["available_at"] + TICK
    elif case == "confirmed_day":
        detail["confirmed_days"] = []
    elif case in ("duplicate_day", "absent_day"):
        # Rebuild both wire and projection so rejection is about the target day.
        wire = bytearray(b64decode(capture["response_wire"]))
        offset = 18 if case == "duplicate_day" else 18 + len(fixture.records[SECOND][0])
        day = DAY if case == "duplicate_day" else DAY + timedelta(days=1)
        struct.pack_into("<I", wire, offset, int(day.strftime("%Y%m%d")))
        capture["response_wire"] = b64encode(wire).decode()
        capture["source_projection"]["List"][0 if case == "duplicate_day" else 1][
            "Time"
        ] = f"{day}T15:00:00+08:00"
    raw = encoded(capture) if case != "invalid_json" else b"null"
    path.write_bytes(raw)
    detail["evidence"] = [proof(capture, raw)]
    if case in ("request_sha", "wire_sha", "projection_sha"):
        detail["evidence"][0][case + "256"] = "0" * 64
    code, result = run_cli(monkeypatch, capsys, fixture, roots=[tmp_path])
    original = result["originals"][0]
    assert code == 3 and result["state"] == "found" and result["evidence_gaps"]
    assert original["sha256"] == digest(path.read_bytes())
    assert original["verification"] == "record_binding_unverified"
    assert original["record_binding"] != "matched"
    assert "json_pointer" not in original["selector"]


def test_cli_without_verification_and_without_roster_keeps_pit_contract(
    tmp_path, monkeypatch, capsys
):
    fixture = ProductFixture(tmp_path, roster=False)
    code, result = run_cli(monkeypatch, capsys, fixture, verify=False)
    assert code == 0 and result["roster_revision"] is None
    assert result["originals"][0]["verification"] == "not_checked"
    assert result["evidence_gaps"] == ["archive_roots_required"]


@pytest.mark.parametrize(
    "case,error",
    [
        ("publication", "stock_daily_revision_ambiguous"),
        ("history", "stock_daily_history_ambiguous"),
    ],
)
def test_cli_refuses_ambiguous_publication_or_history(
    tmp_path, monkeypatch, capsys, case, error
):
    fixture = ProductFixture(tmp_path)
    if case == "publication":
        fixture.publications.append(
            dict(fixture.publications[-1], source="controlled-peer")
        )
    else:
        fixture.rows[-1]["archive_choices"] = 2
    with pytest.raises(ContractError, match=error):
        run_cli(
            monkeypatch,
            capsys,
            fixture,
            revision=SECOND if case == "publication" else None,
        )


@pytest.mark.parametrize(
    "args",
    [
        ["SH", "999999", str(DAY)],
        ["SZ", CODES[1], str(DAY)],
        ["SH", "６05999", str(DAY)],
        ["SH", CODES[1], "20420609"],
        ["SH", CODES[1], "1989-12-31"],
        ["SH", CODES[1], str(DAY), "--period", "1m"],
    ],
)
def test_cli_bad_keys_or_period_fail_before_connect(args):
    with pytest.raises(SystemExit) as error:
        cli.main(["--as-of", RECEIVED.isoformat(), "stock-bars", *args])
    assert error.value.code == 2
