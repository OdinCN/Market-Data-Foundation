"""Invented ETF publications and retained frames; no database or provider I/O.

The cursor checks SQL identities against the existing public fixture contract.
It models selection, not PostgreSQL execution or real archive qualification.
"""

import copy
import json
import os
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege, RaiseException, UndefinedFunction

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_market_fund as fund
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    postgres_receipt_time,
)
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli
from tests.test_lineage_stock_daily import delta

MONDAY = date(2042, 6, 9)
DAY = MONDAY + timedelta(days=4)
RECEIVED_RAW = f"{DAY}T08:00:00.123456789Z"
AVAILABLE = datetime.fromisoformat(RECEIVED_RAW) + timedelta(minutes=1)
TICK = timedelta(microseconds=1)
VALUES = (3200, 3204, 3199, 3203, 321, 34567000)
UPDATED = (3210, 3214, 3209, 3213, 322, 34568000)
CODES = {0: "159990", 1: "519990"}
FIRST, SECOND = "synthetic-etf-first", "synthetic-etf-second"


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("external I/O is forbidden in ETF lineage fixtures")

    monkeypatch.setattr(cli, "connect", forbidden)
    monkeypatch.setattr(cli, "garage_reader", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("subprocess.run", forbidden)


def encoded(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def capture(
    period,
    market=1,
    *,
    source_day=DAY,
    values=VALUES,
    compressed=False,
    setup=False,
    received=RECEIVED_RAW,
    duplicate=False,
):
    sent = bytearray(
        request_wire(
            SimpleNamespace(
                operation="GetKline",
                market=market,
                code=CODES[market],
                start=17,
                count=32,
            ),
            7,
        )
    )
    struct.pack_into("<H", sent, 20, 9 if period == "daily" else 5)
    projected, records, last = [], [], 0
    for day in (
        source_day if duplicate else source_day - timedelta(days=7),
        source_day,
    ):
        op, hi, lo, cl, volume, amount = values
        record = struct.pack("<I", int(day.strftime("%Y%m%d")))
        record += b"".join(delta(v) for v in (op - last, cl - op, hi - op, lo - op))
        record += struct.pack("<ff", volume, amount / 1000)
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
                UpCount=0,
                DownCount=0,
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
        operation="GetKline",
        market=market,
        code=("sz", "sh")[market] + CODES[market],
        period=9 if period == "daily" else 5,
        start=17,
        count=32,
        request_wire_writes=1,
        requested_at=f"{DAY}T08:00:00.000000001Z",
        received_at=received,
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=dict(Count=2, List=projected),
    ), records


class ProductFixture:
    def __init__(
        self,
        root,
        period="daily",
        market=1,
        *,
        compressed=False,
        setup=False,
        source_day=DAY,
        final=True,
    ):
        self.root, self.period, self.market = root, period, market
        self.calls, self.rows, self.details, self.files, self.captures = (
            [],
            {},
            {},
            {},
            {},
        )
        self.native, self.events, self.records = {}, {}, {}
        self.public_error = self.metadata_error = self.source_error = None
        self.duplicate = False
        self.depth, self.rollbacks = 0, 0
        for i, identity in enumerate((FIRST, SECOND)):
            available = AVAILABLE + timedelta(minutes=i)
            cap, native = capture(
                period,
                market,
                source_day=source_day,
                values=VALUES if i == 0 else UPDATED,
                compressed=compressed,
                setup=setup,
            )
            self.captures[identity], self.native[identity] = cap, native
            self.events[identity] = [
                dict(
                    identity="pub-" + identity,
                    decision="publish",
                    decision_at=available,
                    usable_at=available,
                    effective_at=None,
                )
            ]
            self.records[identity] = dict(
                batch_id="run-" + identity, frozen_at=available.isoformat()
            )
            row = dict(
                version_identity=identity,
                available_at=available,
                market=market,
                instrument=CODES[market],
                trading_day=DAY,
                content_digest=digest(identity.encode()),
                native_price_unit="0.001 CNY",
                native_volume_unit="lot",
                native_amount_unit="0.001 CNY",
                **dict(
                    zip(
                        (k + "_native" for k in fund._VALUES),
                        VALUES if i == 0 else UPDATED,
                        strict=True,
                    )
                ),
            )
            if period == "daily":
                row.update(
                    security_id="etf:" + cap["code"],
                    source="TDX",
                    sdk="go-v1.0.0",
                    source_event_time=cap["source_projection"]["List"][-1]["Time"],
                )
                extra = {}
            else:
                row.update(
                    publication_id="pub-" + identity,
                    week_start=MONDAY,
                    week_end=DAY,
                    source_native_day=source_day,
                    received_at=postgres_receipt_time(cap["received_at"]),
                    received_at_raw=cap["received_at"],
                    is_final=final,
                    first_available_at=available,
                )
                extra = dict(
                    raw_sha256=digest(encoded(cap)),
                    received_at=cap["received_at"],
                    source_request_offset=17,
                    source_count=32,
                )
            self.rows[identity] = row
            self.details[identity] = dict(
                row,
                ordinal=i + 3,
                extra=extra,
                **dict(zip(fund._VALUES, VALUES if i == 0 else UPDATED, strict=True)),
                selected_volume=row["volume_native"],
                selected_amount=row["amount_native"],
                provenance=dict(artifact=str(root / identity)),
            )
            self.write(identity)

    def write(self, identity, *, pretty=False, captures=None):
        cap = self.captures[identity]
        detail = self.details[identity]
        artifact = Path(detail["provenance"]["artifact"])
        artifact.mkdir(parents=True, exist_ok=True)
        if self.period == "daily":
            data = captures if captures is not None else [cap]
            raw = (
                json.dumps(data, indent=2, ensure_ascii=False).encode()
                if pretty
                else encoded(data)
            )
            path = artifact / "raw-batch.json"
            detail["provenance"].update(
                raw_sha256=digest(raw),
                requests=[
                    {
                        **{
                            k: v
                            for k, v in item.items()
                            if k
                            not in (
                                "request_wire",
                                "response_wire",
                                "source_projection",
                            )
                        },
                        "raw_sha256": digest(encoded(item)),
                    }
                    for item in data
                ],
            )
        else:
            path = (
                artifact
                / f"{('sz', 'sh')[self.market]}{CODES[self.market]}-17-main"
                / "capture.jsonl"
            )
            path.parent.mkdir(exist_ok=True)
            data = (
                captures if captures is not None else [dict(operation="connect"), cap]
            )
            raw = b"".join(
                json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()
                + b"\n"
                for item in data
            )
            path.with_name("complete.json").write_bytes(
                encoded(
                    dict(
                        mode="etf-week-scope",
                        arguments=[
                            "17",
                            "32",
                            ("sz", "sh")[self.market] + CODES[self.market],
                        ],
                        raw_sha256=digest(raw),
                    )
                )
            )
            detail["extra"].update(
                raw_sha256=digest(encoded(cap)), received_at=cap["received_at"]
            )
        path.write_bytes(raw)
        self.files[identity] = path

    def decision(self, version, cutoff):
        eligible = [
            e
            for e in self.events[version]
            if e["decision_at"] <= cutoff
            and e["usable_at"] <= cutoff
            and (e["effective_at"] is None or e["effective_at"] <= cutoff)
        ]
        return (
            max(eligible, key=lambda e: (e["decision_at"], e["identity"]))
            if eligible
            else None
        )

    def select(self, params):
        versions = [
            r
            for r in self.rows.values()
            if r["available_at"] <= params["cutoff"]
            and (
                params["revision"] is None
                or r["version_identity"] == params["revision"]
            )
        ]
        # Existing daily fixture: DISTINCT ON per security/day. Weekly fixture:
        # choose one whole release before filtering by the requested week/key.
        if self.period == "daily":
            versions = [
                r
                for r in versions
                if self.decision(r["version_identity"], params["cutoff"])["decision"]
                in ("publish", "restore")
            ]
        elif versions:
            versions = [
                max(versions, key=lambda r: (r["available_at"], r["version_identity"]))
            ]
        versions = [
            r
            for r in versions
            if r["market"] == params["market"]
            and r["instrument"] == params["code"]
            and (
                r["trading_day"] == params["day"]
                if self.period == "daily"
                else r["week_start"]
                == params["day"] - timedelta(days=params["day"].weekday())
            )
        ]
        if not versions:
            return []
        return [
            max(versions, key=lambda r: (r["available_at"], r["version_identity"]))
        ] * (2 if self.duplicate else 1)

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

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, statement, params=None):
        assert self.depth > 0
        assert statement == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        self.calls.append((statement, params))

    def cursor(self, **kwargs):
        return Cursor(self)


class Cursor:
    def __init__(self, store):
        self.store, self.result = store, []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, statement, params=None):
        s = self.store
        assert s.depth > 0
        query = statement if isinstance(statement, str) else statement.as_string()
        s.calls.append((query, params))
        if 'FROM mdf_fund."etf_' in query:
            assert f'"etf_{s.period}_at"' in query and "JOIN" not in query
            assert "pinned=>%(revision)s" in query and "LIMIT 2" in query
            if s.public_error:
                raise s.public_error
            self.result = copy.deepcopy(s.select(params))
        elif query == "SELECT canonical_schema FROM mdf_fund.binding":
            if s.metadata_error:
                raise s.metadata_error
            self.result = [
                dict(canonical_schema="mdf_p3_canonical_kernel_r1_etf_fixture")
            ]
        elif ".publications" in query and "min(" not in query:
            assert "decision_at<=%(cutoff)s" in query and "effective_at,value" in query
            if params.get("available_at") is not None:
                eligible = [
                    e
                    for e in s.events[params["version"]]
                    if e["usable_at"] == params["available_at"]
                    and e["decision_at"] <= params["cutoff"]
                    and e["decision"] in ("publish", "restore")
                    and (
                        e["effective_at"] is None
                        or e["effective_at"] <= params["cutoff"]
                    )
                    and (
                        params.get("publication_id") is None
                        or e["identity"] == params["publication_id"]
                    )
                ]
                decision = (
                    max(eligible, key=lambda e: (e["decision_at"], e["identity"]))
                    if eligible
                    else None
                )
            else:
                decision = s.decision(params["version"], params["cutoff"])
            self.result = [decision] if decision else []
        elif "p.usable_at=%(first_available_at)s" in query:
            if s.source_error:
                raise s.source_error
            assert (
                "b.extra::jsonb=%(extra)s::jsonb" in query
                and "source_native_day=%(source_day)s" in query
                and "LIMIT 2" in query
            )
            self.result = []
            for version, detail in s.details.items():
                if (
                    detail["extra"] != json.loads(params["extra"])
                    or any(detail[k] != params[k] for k in fund._VALUES)
                    or detail["source_native_day"] != params["source_day"]
                ):
                    continue
                for event in s.events[version]:
                    if (
                        event["decision"] == "publish"
                        and event["usable_at"] == params["first_available_at"]
                    ):
                        self.result.append(
                            dict(
                                version_identity=version,
                                ordinal=detail["ordinal"],
                                content_digest=detail["content_digest"],
                                provenance=detail["provenance"],
                                available_at=event["usable_at"],
                                publication_id=event["identity"],
                            )
                        )
            self.result = self.result[:2]
        elif ".etf_daily_bar" in query or ".weekly_bar" in query:
            assert "b.version_identity=%(version)s" in query
            assert "b.market=%(market)s" in query and "b.trading_day=%(day)s" in query
            if s.period == "daily":
                assert (
                    "b.security_id=%(security)s" in query
                    and "ORDER BY b.ordinal DESC" in query
                )
            else:
                assert "b.family='etf'" in query
            detail = s.details.get(params["version"])
            self.result = [copy.deepcopy(detail)] if detail else []
        elif ".records" in query:
            self.result = [s.records[params[0]]] if params[0] in s.records else []
        else:
            raise AssertionError(query)
        return self

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0] if self.result else None


def arguments(root, period="daily", market=1, **changes):
    return SimpleNamespace(
        **(
            dict(
                asset="fund-bars",
                period=period,
                exchange=("SZ", "SH")[market],
                code=CODES[market],
                day=DAY,
                as_of=AVAILABLE,
                revision=None,
                archive_root=[root],
                verify_originals=True,
            )
            | changes
        )
    )


def verify(store, **changes):
    fact = fund.lookup(
        store, arguments(store.root, store.period, store.market, **changes)
    )
    return evidence_report(fact, verify=True, local_roots=[store.root])


def assert_gap(result):
    assert (
        result["state"] == "found"
        and result["business_row"]["close_native"] is not None
    )
    assert result["evidence_gaps"]
    assert all(o["verification"] != "verified" for o in result["originals"])


@pytest.mark.parametrize("period", ["daily", "weekly"])
@pytest.mark.parametrize("market", [0, 1])
@pytest.mark.parametrize(
    "compressed,setup", [(False, False), (True, False), (True, True)]
)
def test_cli_native_row_and_exact_half_open_locations(
    tmp_path, monkeypatch, capsys, period, market, compressed, setup
):
    store = ProductFixture(tmp_path, period, market, compressed=compressed, setup=setup)
    monkeypatch.setattr(cli, "connect", lambda: store)
    assert (
        cli.main(
            [
                "--as-of",
                AVAILABLE.isoformat(),
                "--verify-originals",
                "--archive-root",
                str(tmp_path),
                "fund-bars",
                period,
                ("SZ", "SH")[market],
                CODES[market],
                DAY.isoformat(),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["evidence_gaps"] == []
    assert result["revision"] == result["evidence_revision"] == FIRST
    assert result["batch_id"] == "run-" + FIRST
    assert result["business_row"]["volume_native"] == VALUES[-2]
    assert result["business_row"]["amount_native"] == VALUES[-1]
    assert result["received_at_raw"] == RECEIVED_RAW
    (original,) = result["originals"]
    assert original["verification"] == "verified"
    assert original["sha256"] != result["snapshot_summary"]["sha256"]
    selector = original["selector"]
    raw = store.files[FIRST].read_bytes()
    a, b = selector["receipt_file_byte_range"]
    assert digest(encoded(json.loads(raw[a:b]))) == selector["receipt_sha256"]
    a, b = selector["response_wire"]["file_byte_range"]
    wire = b64decode(raw[a:b], validate=True)
    a, b = selector["response_wire"]["frame_byte_range"]
    body = wire[a + 16 : b]
    if compressed:
        body = zlib.decompress(body)
    a, b = selector["response_wire"]["decoded_body_byte_range"]
    assert body[a:b] == store.native[FIRST][-1]
    assert store.depth == 0


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_public_boundary_pins_and_not_found_exit(tmp_path, monkeypatch, capsys, period):
    s = ProductFixture(tmp_path, period)
    assert verify(s, as_of=AVAILABLE - TICK)["state"] == "not_available"
    assert verify(s)["revision"] == FIRST
    assert verify(s, as_of=AVAILABLE + timedelta(minutes=1) - TICK)["revision"] == FIRST
    assert verify(s, as_of=AVAILABLE + timedelta(minutes=1))["revision"] == SECOND
    assert verify(s, as_of=AVAILABLE, revision=SECOND)["state"] == "not_available"
    assert (
        verify(s, as_of=AVAILABLE + timedelta(minutes=1), revision=FIRST)["revision"]
        == FIRST
    )
    monkeypatch.setattr(cli, "connect", lambda: s)
    assert (
        cli.main(
            [
                "--as-of",
                (AVAILABLE - TICK).isoformat(),
                "fund-bars",
                period,
                "SH",
                CODES[1],
                DAY.isoformat(),
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out) == dict(state="not_available")


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_withdraw_restore_and_effective_clock(tmp_path, period):
    s = ProductFixture(tmp_path, period)
    withdraw, restore = (
        AVAILABLE + timedelta(seconds=1),
        AVAILABLE + timedelta(seconds=2),
    )
    s.events[FIRST].extend(
        [
            dict(
                identity="withdraw",
                decision="withdraw",
                decision_at=AVAILABLE,
                usable_at=AVAILABLE,
                effective_at=withdraw,
            ),
            dict(
                identity="restore",
                decision="restore",
                decision_at=restore,
                usable_at=restore,
                effective_at=restore,
            ),
        ]
    )
    assert verify(s, as_of=withdraw - TICK, revision=FIRST)["revision"] == FIRST
    assert verify(s, as_of=withdraw, revision=FIRST)["state"] == "not_available"
    restored = verify(s, as_of=restore, revision=FIRST)
    assert restored["revision"] == FIRST
    assert restored["publication_state"]["decision"] == "restore"
    assert (
        restored["publication_id"]
        == restored["publication"]["identity"]
        == "pub-" + FIRST
    )


def test_weekly_restore_row_keeps_exact_release_and_same_version_first_evidence(
    tmp_path,
):
    store = ProductFixture(tmp_path, "weekly")
    restored = AVAILABLE + timedelta(seconds=2)
    store.events[FIRST].append(
        dict(
            identity="restore",
            decision="restore",
            decision_at=restored,
            usable_at=restored,
            effective_at=restored,
        )
    )
    store.rows[FIRST].update(publication_id="restore", available_at=restored)
    report = verify(store, as_of=restored, revision=FIRST)
    assert report["evidence_gaps"] == []
    assert report["publication_id"] == report["publication"]["identity"] == "restore"
    assert report["revision"] == report["evidence_revision"] == FIRST
    assert report["evidence_publication"]["identity"] == "pub-" + FIRST
    assert report["first_available_at"] == report["evidence_available_at"] == AVAILABLE
    assert report["version_available_at"] == restored


def test_weekly_mismatched_publication_preserves_public_fact(tmp_path):
    store = ProductFixture(tmp_path, "weekly")
    store.rows[FIRST]["publication_id"] = "not-the-canonical-publication"
    report = verify(store)
    assert report["revision"] == FIRST
    assert report["publication_id"] == "not-the-canonical-publication"
    assert report["evidence_gaps"] == ["fund_lineage_selected_publication_missing"]
    assert report["originals"] == []


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_locator_only_does_not_open_archive(tmp_path, monkeypatch, period):
    store = ProductFixture(tmp_path, period)

    def forbidden(*args):
        raise AssertionError("lookup-only request opened an archive")

    monkeypatch.setattr(fund, "_read", forbidden)
    report = fund.lookup(
        store, arguments(tmp_path, period, verify_originals=False, archive_root=[])
    )
    assert report["evidence_gaps"] == []
    assert report["originals"][0]["record_binding"] == "not_checked"
    assert report["originals"][0]["locator"] == str(store.files[FIRST])
    assert report["received_at"] is None


def test_daily_exact_day_weekly_same_week_and_whole_snapshot(tmp_path):
    daily = ProductFixture(tmp_path / "daily")
    assert verify(daily, day=DAY - timedelta(days=1))["state"] == "not_available"
    weekly = ProductFixture(tmp_path / "weekly", "weekly")
    results = [verify(weekly, day=MONDAY + timedelta(days=i)) for i in range(7)]
    assert all(r == results[0] for r in results)
    weekly.rows[SECOND]["week_start"] += timedelta(days=7)
    assert (
        verify(weekly, as_of=AVAILABLE + timedelta(minutes=1))["state"]
        == "not_available"
    )
    assert (
        verify(weekly, as_of=AVAILABLE + timedelta(minutes=1), revision=FIRST)["state"]
        == "found"
    )
    daily.rows[SECOND]["trading_day"] -= timedelta(days=1)
    assert verify(daily, as_of=AVAILABLE + timedelta(minutes=1))["revision"] == FIRST


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_restored_publication_clock_and_original_acquisition_are_distinct(
    tmp_path, period
):
    s = ProductFixture(tmp_path, period)
    restored_at = AVAILABLE + timedelta(seconds=2)
    s.events[FIRST].extend(
        [
            dict(
                identity="withdraw",
                decision="withdraw",
                decision_at=AVAILABLE + TICK,
                usable_at=AVAILABLE + TICK,
                effective_at=None,
            ),
            dict(
                identity="restore",
                decision="restore",
                decision_at=restored_at,
                usable_at=restored_at,
                effective_at=restored_at,
            ),
        ]
    )
    s.rows[FIRST]["available_at"] = restored_at
    if period == "weekly":
        s.rows[FIRST]["publication_id"] = "restore"
    result = verify(s, as_of=restored_at, revision=FIRST)
    assert result["evidence_gaps"] == []
    assert result["revision"] == result["evidence_revision"] == FIRST
    assert result["publication_id"] == result["publication"]["identity"] == "restore"
    assert result["version_available_at"] == restored_at
    if period == "weekly":
        assert result["evidence_available_at"] == AVAILABLE
        assert result["evidence_publication"]["identity"] == "pub-" + FIRST


@pytest.mark.parametrize("period", ["daily", "weekly"])
@pytest.mark.parametrize(
    "fault",
    [
        "market",
        "code",
        "period",
        "wire_period",
        "wire_identity",
        "projection",
        "clock",
        "late",
        "duplicate_row",
        "native_day",
        "duplicate_receipt",
        "file_digest",
        "values",
        "units",
    ],
)
def test_invalid_evidence_cannot_be_verified(tmp_path, period, fault):
    s = ProductFixture(tmp_path, period)
    cap = s.captures[FIRST]
    if fault == "market":
        cap["market"] = 0
    elif fault == "code":
        cap["code"] = "sh519991"
    elif fault == "period":
        cap["period"] = 5 if period == "daily" else 9
    elif fault == "wire_period":
        wire = bytearray(b64decode(cap["request_wire"]))
        struct.pack_into("<H", wire, 20, 5 if period == "daily" else 9)
        cap["request_wire"] = b64encode(wire).decode()
    elif fault == "wire_identity":
        wire = bytearray(b64decode(cap["response_wire"]))
        wire[5] ^= 1
        cap["response_wire"] = b64encode(wire).decode()
    elif fault == "projection":
        cap["source_projection"]["List"][-1]["Close"] += 1
    elif fault == "clock":
        cap["requested_at"] = f"{DAY}T08:00:00.123456790Z"
    elif fault == "late":
        cap["received_at"] = (AVAILABLE + TICK).isoformat()
    elif fault == "duplicate_row":
        s.captures[FIRST], _ = capture(period, duplicate=True)
    elif fault == "native_day":
        s.captures[FIRST], _ = capture(period, source_day=DAY - timedelta(days=1))
    s.write(FIRST, captures=[cap, cap] if fault == "duplicate_receipt" else None)
    if fault == "file_digest":
        s.files[FIRST].write_bytes(s.files[FIRST].read_bytes() + b" ")
    elif fault == "values":
        s.rows[FIRST]["close_native"] += 1
        s.details[FIRST]["close"] += 1
    elif fault == "units":
        s.rows[FIRST]["native_volume_unit"] = "share"
    result = verify(s)
    assert_gap(result)
    assert result["batch_id"] is None and result["received_at_raw"] is None


@pytest.mark.parametrize("period", ["daily", "weekly"])
@pytest.mark.parametrize(
    "fault",
    ["missing", "roots", "escape", "fifo", "budget", "metadata", "detail_missing"],
)
def test_missing_or_unsafe_archive_and_metadata_preserve_fact(tmp_path, period, fault):
    s = ProductFixture(tmp_path, period)
    path = s.files[FIRST]
    args = {}
    if fault == "missing":
        path.unlink()
    elif fault == "roots":
        args["archive_root"] = []
    elif fault == "escape":
        admitted = tmp_path / "admitted"
        admitted.mkdir()
        (admitted / "alias").symlink_to(path.parent, target_is_directory=True)
        args["archive_root"] = [admitted]
    elif fault == "fifo":
        path.unlink()
        os.mkfifo(path)
    elif fault == "budget":
        with path.open("wb") as file:
            file.truncate(fund._BUDGET + 1)
    elif fault == "metadata":
        s.metadata_error = InsufficientPrivilege("synthetic denied")
    else:
        del s.details[FIRST]
    result = verify(s, **args)
    assert_gap(result)
    assert result["revision"] == FIRST
    if fault == "metadata":
        assert result["evidence_diagnostics"] == [
            dict(exception_class="InsufficientPrivilege", sqlstate="42501")
        ]
        assert s.rollbacks == 1


@pytest.mark.parametrize(
    "fault",
    [
        "missing_requests",
        "duplicate_proof",
        "proof_clock",
        "proof_digest",
        "raw_digest_missing",
        "persisted_digest",
        "missing_period_ok",
        "pretty_ok",
    ],
)
def test_daily_persisted_proof_and_legacy_json(tmp_path, fault):
    s = ProductFixture(tmp_path)
    if fault == "missing_period_ok":
        del s.captures[FIRST]["period"]
        s.write(FIRST)
    elif fault == "pretty_ok":
        s.captures[FIRST]["note"] = "合成"
        s.write(FIRST, pretty=True)
    proof = s.details[FIRST]["provenance"]
    if fault == "missing_requests":
        proof["requests"] = []
    elif fault == "duplicate_proof":
        proof["requests"] *= 2
    elif fault == "proof_clock":
        proof["requests"][0]["received_at"] = RECEIVED_RAW.replace("789", "788")
    elif fault == "proof_digest":
        proof["requests"][0]["raw_sha256"] = "a" * 64
    elif fault == "raw_digest_missing":
        del proof["raw_sha256"]
    elif fault == "persisted_digest":
        s.details[FIRST]["extra"]["raw_sha256"] = "a" * 64
    result = verify(s)
    if fault.endswith("ok"):
        assert (
            result["evidence_gaps"] == []
            and result["originals"][0]["verification"] == "verified"
        )
    else:
        assert_gap(result)


@pytest.mark.parametrize(
    "fault",
    [
        "receipt_sha",
        "receive_raw",
        "micro_projection",
        "offset",
        "count",
        "source_day",
        "final",
        "checkpoint",
        "checkpoint_sha",
        "checkpoint_fifo",
    ],
)
def test_weekly_persisted_identity_checkpoint_and_completion(tmp_path, fault):
    s = ProductFixture(tmp_path, "weekly")
    extra, row, detail = s.details[FIRST]["extra"], s.rows[FIRST], s.details[FIRST]
    if fault == "receipt_sha":
        extra["raw_sha256"] = "a" * 64
    elif fault == "receive_raw":
        extra["received_at"] = RECEIVED_RAW.replace("789", "788")
    elif fault == "micro_projection":
        row["received_at"] = detail["received_at"] = datetime.fromisoformat(
            RECEIVED_RAW
        )
    elif fault == "offset":
        extra["source_request_offset"] = 18
    elif fault == "count":
        extra["source_count"] = 31
    elif fault == "source_day":
        row["source_native_day"] = detail["source_native_day"] = DAY - timedelta(days=1)
    elif fault == "final":
        row["is_final"] = detail["is_final"] = False
    else:
        path = s.files[FIRST].with_name("complete.json")
        value = json.loads(path.read_bytes())
        if fault == "checkpoint":
            value["mode"] = "stock-week-scope"
        elif fault == "checkpoint_sha":
            value["raw_sha256"] = "a" * 64
        else:
            path.unlink()
            os.mkfifo(path)
        if fault != "checkpoint_fifo":
            path.write_bytes(encoded(value))
    assert_gap(verify(s))


def test_partial_week_uses_real_source_day_and_full_receive_clock(tmp_path):
    s = ProductFixture(
        tmp_path, "weekly", source_day=MONDAY + timedelta(days=2), final=False
    )
    result = verify(s)
    assert result["evidence_gaps"] == []
    assert result["business_row"]["source_native_day"] == MONDAY + timedelta(days=2)
    assert result["business_row"]["is_final"] is False
    assert result["received_at"] == postgres_receipt_time(RECEIVED_RAW)


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_nanosecond_after_publication_is_not_hidden_by_microseconds(tmp_path, period):
    s = ProductFixture(tmp_path, period)
    s.rows[FIRST]["available_at"] = datetime.fromisoformat(RECEIVED_RAW)
    s.events[FIRST][0]["usable_at"] = s.rows[FIRST]["available_at"]
    if period == "weekly":
        s.rows[FIRST]["first_available_at"] = s.rows[FIRST]["available_at"]
    assert_gap(verify(s))


def carry_week(s):
    # A later release carries the earlier row but has its own unrelated capture.
    for key in (
        *[k + "_native" for k in fund._VALUES],
        "received_at",
        "received_at_raw",
        "source_native_day",
        "first_available_at",
    ):
        s.rows[SECOND][key] = s.rows[FIRST][key]
    for key in (
        *fund._VALUES,
        "selected_volume",
        "selected_amount",
        "extra",
        "received_at",
        "received_at_raw",
        "source_native_day",
    ):
        s.details[SECOND][key] = copy.deepcopy(s.details[FIRST][key])


@pytest.mark.parametrize("weak", [False, True])
def test_cumulative_week_source_requires_persisted_receipt_not_equal_values(
    tmp_path, weak
):
    s = ProductFixture(tmp_path, "weekly")
    carry_week(s)
    if weak:
        del s.details[SECOND]["extra"]["raw_sha256"]
    result = verify(s, as_of=AVAILABLE + timedelta(minutes=1))
    if weak:
        assert_gap(result)
        assert result["evidence_revision"] is None
    else:
        assert result["revision"] == SECOND and result["evidence_revision"] == FIRST
        assert (
            result["batch_id"] == "run-" + FIRST
            and result["version_batch_id"] == "run-" + SECOND
        )
        assert result["evidence_gaps"] == []
        assert result["version_available_at"] > result["evidence_available_at"]


def test_copied_receipt_in_current_archive_still_has_earlier_evidence_version(tmp_path):
    s = ProductFixture(tmp_path, "weekly")
    carry_week(s)
    s.captures[SECOND] = copy.deepcopy(s.captures[FIRST])
    s.write(SECOND)
    result = verify(s, as_of=AVAILABLE + timedelta(minutes=1))
    assert result["evidence_gaps"] == []
    assert result["evidence_revision"] == FIRST
    assert result["revision"] == SECOND


def test_ambiguous_first_source_never_opens_an_archive(tmp_path, monkeypatch):
    store = ProductFixture(tmp_path, "weekly")
    carry_week(store)
    store.events[FIRST].append(dict(store.events[FIRST][0], identity="duplicate"))

    def forbidden(*args):
        raise AssertionError("ambiguous proof selected an archive")

    monkeypatch.setattr(fund, "_read", forbidden)
    report = verify(store, as_of=AVAILABLE + timedelta(minutes=1))
    assert report["revision"] == SECOND
    assert report["evidence_gaps"] == ["fund_source_row_ambiguous"]
    assert report["originals"] == []


def test_equal_week_values_with_different_receipt_cannot_establish_old_origin(tmp_path):
    s = ProductFixture(tmp_path, "weekly")
    carry_week(s)
    s.details[FIRST]["extra"]["received_at"] = RECEIVED_RAW.replace("789", "788")
    result = verify(s, as_of=AVAILABLE + timedelta(minutes=1))
    assert_gap(result)
    assert result["evidence_revision"] is None


def test_carried_week_source_permission_failure_does_not_claim_current_acquisition(
    tmp_path,
):
    s = ProductFixture(tmp_path, "weekly")
    carry_week(s)
    s.captures[SECOND] = copy.deepcopy(s.captures[FIRST])
    s.write(SECOND)
    s.source_error = InsufficientPrivilege("synthetic source denied")
    result = verify(s, as_of=AVAILABLE + timedelta(minutes=1))
    assert_gap(result)
    assert result["business_row"]["source_native_day"] == DAY
    assert result["first_available_at"] == AVAILABLE
    assert result["received_at_raw"] is None
    assert result["evidence_revision"] is None and result["batch_id"] is None


@pytest.mark.parametrize("period", ["daily", "weekly"])
@pytest.mark.parametrize("fraction", ["123456", "999999615"])
def test_receive_microseconds_and_rounding_carry_preserve_full_clock(
    tmp_path, period, fraction
):
    s = ProductFixture(tmp_path, period)
    cap = s.captures[FIRST]
    cap["received_at"] = f"{DAY}T08:00:00.{fraction}Z"
    if period == "weekly":
        s.rows[FIRST]["received_at_raw"] = cap["received_at"]
        s.rows[FIRST]["received_at"] = s.details[FIRST]["received_at"] = (
            postgres_receipt_time(cap["received_at"])
        )
    s.write(FIRST)
    result = verify(s)
    assert result["evidence_gaps"] == []
    assert result["received_at_raw"] == cap["received_at"]
    assert result["received_at"] == (
        postgres_receipt_time(cap["received_at"])
        if period == "weekly"
        else datetime.fromisoformat(cap["received_at"])
    )


def test_unknown_week_completion_is_preserved(tmp_path):
    s = ProductFixture(tmp_path, "weekly", final=None)
    result = verify(s)
    assert result["business_row"]["is_final"] is None and result["evidence_gaps"] == []


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_etf_float32_quantities_use_native_integer_units(tmp_path, period):
    s = ProductFixture(tmp_path, period)
    cap = s.captures[FIRST]
    wire = bytearray(b64decode(cap["response_wire"]))
    struct.pack_into("<ff", wire, len(wire) - 8, 321.75, 34567.5)
    cap["response_wire"] = b64encode(wire).decode()
    cap["source_projection"]["List"][-1].update(Volume=321, Amount=34567500)
    s.rows[FIRST]["amount_native"] = 34567500
    s.details[FIRST].update(amount=34567500, selected_amount=34567500)
    s.write(FIRST)
    result = verify(s)
    assert result["evidence_gaps"] == []
    assert result["business_row"]["volume_native"] == 321
    assert result["business_row"]["amount_native"] == 34567500


def test_two_different_native_dates_in_one_week_are_ambiguous(tmp_path):
    s = ProductFixture(tmp_path, "weekly")
    cap = s.captures[FIRST]
    wire = bytearray(b64decode(cap["response_wire"]))
    struct.pack_into("<I", wire, 18, int((DAY - timedelta(days=1)).strftime("%Y%m%d")))
    cap["response_wire"] = b64encode(wire).decode()
    cap["source_projection"]["List"][0]["Time"] = (
        f"{DAY - timedelta(days=1)}T15:00:00+08:00"
    )
    s.write(FIRST)
    result = verify(s)
    assert_gap(result)
    assert "fund_receipt_duplicate_row" in result["evidence_gaps"]


@pytest.mark.parametrize("fault", ["budget", "escape", "arguments"])
def test_checkpoint_has_independent_root_budget_and_request_identity(tmp_path, fault):
    s = ProductFixture(tmp_path / "admitted", "weekly")
    path = s.files[FIRST].with_name("complete.json")
    if fault == "budget":
        with path.open("wb") as file:
            file.truncate(64 * 1024 + 1)
    elif fault == "escape":
        outside = tmp_path / "outside"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(outside)
    else:
        marker = json.loads(path.read_bytes())
        marker["arguments"] = ["17", "32", "sz159990"]
        path.write_bytes(encoded(marker))
    assert_gap(verify(s))


@pytest.mark.parametrize("period", ["daily", "weekly"])
def test_duplicate_json_keys_rejected_even_with_matching_file_digest(tmp_path, period):
    s = ProductFixture(tmp_path, period)
    path = s.files[FIRST]
    raw = path.read_bytes().replace(
        b'"success":true', b'"success":false,"success":true'
    )
    path.write_bytes(raw)
    if period == "daily":
        s.details[FIRST]["provenance"]["raw_sha256"] = digest(raw)
    else:
        marker_path = path.with_name("complete.json")
        marker = json.loads(marker_path.read_bytes())
        marker["raw_sha256"] = digest(raw)
        marker_path.write_bytes(encoded(marker))
    assert_gap(verify(s))


@pytest.mark.parametrize("target", ["archive", "checkpoint"])
def test_directories_are_rejected_as_nonregular_files(tmp_path, target):
    s = ProductFixture(tmp_path, "weekly")
    path = (
        s.files[FIRST]
        if target == "archive"
        else s.files[FIRST].with_name("complete.json")
    )
    path.unlink()
    path.mkdir()
    result = verify(s)
    assert_gap(result)
    assert "original_regular_file_required" in result["evidence_gaps"]


@pytest.mark.parametrize(
    "error",
    [
        InsufficientPrivilege("synthetic"),
        UndefinedFunction("synthetic"),
        RaiseException("synthetic"),
    ],
)
def test_public_api_error_preserves_original_diagnostics(tmp_path, error):
    s = ProductFixture(tmp_path)
    s.public_error = error
    with pytest.raises(type(error)) as caught:
        verify(s)
    assert caught.value is error and caught.value.sqlstate == error.sqlstate
    assert s.rollbacks == 1


def test_exact_version_unavailable_exception_only_maps_known_classification(tmp_path):
    class Unavailable(RaiseException):
        @property
        def diag(self):
            return SimpleNamespace(message_primary="tdx_etf_version_unavailable")

    s = ProductFixture(tmp_path)
    s.public_error = Unavailable()
    assert verify(s, revision=SECOND)["state"] == "not_available"
    with pytest.raises(Unavailable):
        verify(s)


def test_cli_evidence_failure_exit_three_and_lookup_only_exit_zero(
    tmp_path, monkeypatch, capsys
):
    s = ProductFixture(tmp_path)
    s.files[FIRST].unlink()
    monkeypatch.setattr(cli, "connect", lambda: s)
    argv = [
        "--as-of",
        AVAILABLE.isoformat(),
        "--archive-root",
        str(tmp_path),
        "fund-bars",
        "daily",
        "SH",
        CODES[1],
        DAY.isoformat(),
    ]
    assert cli.main(["--verify-originals", *argv]) == 3
    assert json.loads(capsys.readouterr().out)["state"] == "found"
    assert cli.main(argv) == 0
    lookup = json.loads(capsys.readouterr().out)
    assert lookup["evidence_gaps"] == []
    assert lookup["originals"][0]["record_binding"] == "not_checked"


@pytest.mark.parametrize(
    "tail",
    [
        ["weekly", "BJ", "159990", "2042-06-13"],
        ["daily", "SH", "５１９９９０", "2042-06-13"],
        ["daily", "SH", "519990", "2042-6-13"],
        ["daily", "SH", "519990", "2101-01-01"],
    ],
)
def test_cli_rejects_invalid_keys_without_connecting(tail):
    with pytest.raises(SystemExit) as caught:
        cli.main(["--as-of", AVAILABLE.isoformat(), "fund-bars", *tail])
    assert caught.value.code == 2


def test_fixture_public_contract_and_ambiguous_key(tmp_path):
    fixture = (
        Path(__file__).with_name("fixtures") / "etf_kline_reader.sql"
    ).read_text()
    assert "DISTINCT ON (b.security_id,b.trading_day)" in fixture
    assert "ORDER BY p.usable_at DESC" in fixture and "LIMIT 1" in fixture
    s = ProductFixture(tmp_path)
    s.duplicate = True
    with pytest.raises(ContractError, match="fund_lineage_business_key_ambiguous"):
        verify(s)
