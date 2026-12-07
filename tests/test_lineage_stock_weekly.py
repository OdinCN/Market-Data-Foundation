"""Synthetic public-week selection and full retained Type5 evidence via the CLI."""

import json
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta

import psycopg
import pytest

from market_data_foundation.canonical.codec import dumps, loads
from market_data_foundation.canonical.model import (
    AcquisitionOccurrence,
    ContractError,
    DatasetVersion,
    Decision,
    FiniteScope,
    Key,
    Kind,
    Publication,
    PublicationRequest,
    Scope,
    digest,
)
from market_data_foundation.canonical.rules import eligible_as_of
from market_data_foundation.historical import lineage_stock_weekly as lineage
from market_data_foundation.historical import tdx_stock_weekly_publish as producer
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    exact_time,
    postgres_receipt_time,
)
from scripts import mdf_record_lineage as cli
from tests.test_lineage_stock_daily import CODES, DAY, RECEIVED, TICK, UPDATED, VALUES
from tests.test_lineage_stock_daily import receipt as daily_receipt

FIRST, SNAPSHOT, SECOND = (
    "synthetic-week-" + suffix for suffix in ("first", "copy", "new")
)
MONDAY = DAY - timedelta(days=DAY.weekday())
FRIDAY = MONDAY + timedelta(days=4)


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("external I/O is forbidden in weekly lineage fixtures")

    monkeypatch.setattr(cli, "connect", forbidden)
    monkeypatch.setattr(cli, "garage_reader", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr(
        "market_data_foundation.historical.tdx_etf_weekly_source.GoEtfWeeklySource.fetch",
        forbidden,
    )


def capture_for(market, values, received, compressed, setup):
    daily, records = daily_receipt(
        "p0-" + "1" * 32, received, values, market, compressed=False, setup=False
    )
    sent = bytearray(b64decode(daily["request_wire"]))
    struct.pack_into("<H", sent, 20, 5)
    wire = b64decode(daily["response_wire"])
    body = bytearray(wire[16:])
    struct.pack_into("<I", body, 2, int((DAY - timedelta(days=7)).strftime("%Y%m%d")))
    daily["source_projection"]["List"][0]["Time"] = (
        f"{DAY - timedelta(days=7)}T15:00:00+08:00"
    )
    records[0] = bytes(body[2 : 2 + len(records[0])])
    payload = zlib.compress(body) if compressed else body
    response = wire[:12] + struct.pack("<HH", len(payload), len(body)) + payload
    if setup:
        response = (
            bytes.fromhex("b1cb7400") + bytes(6) + b"\x0d\0" + bytes(4) + response
        )
    return dict(
        success=True,
        operation="GetKline",
        market=market,
        code=("sz", "sh", "bj")[market] + CODES[market],
        period=5,
        start=17,
        count=32,
        request_wire_writes=1,
        requested_at=daily["requested_at"],
        received_at=daily["received_at"],
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(response).decode(),
        source_projection=daily["source_projection"],
    ), records


class ProductFixture:
    """Execute the real public adapter against synthetic SQL results, offline.

    Composable SQL assertions pin the public function and metadata identities;
    they do not claim actual PostgreSQL execution coverage.
    """

    def __init__(self, root, market=1, *, compressed=False, setup=False):
        self.market, self.root = market, root
        self.calls, self.rows, self.details, self.sources, self.records = (
            [],
            {},
            {},
            {},
            {},
        )
        self.captures, self.files, self.native, self.checkpoints = {}, {}, {}, {}
        self.transactions = 0
        self.definition = 'SELECT r.* FROM "mdf_weekly_fixture".weekly_facts_at() r'
        self.metadata_error = None
        self.public_error = None
        self.total = 1
        self.publications = {}
        for i, identity in enumerate((FIRST, SNAPSHOT, SECOND)):
            available = RECEIVED + timedelta(seconds=i + 1)
            self.publications[identity] = available
            evidence = FIRST if identity == SNAPSHOT else identity
            if identity != SNAPSHOT:
                capture, native = capture_for(
                    market,
                    VALUES if identity == FIRST else UPDATED,
                    RECEIVED + timedelta(seconds=i),
                    compressed,
                    setup,
                )
                self.captures[identity], self.native[identity] = capture, native
                folder = root / evidence / f"{capture['code']}-17-main"
                folder.mkdir(parents=True)
                self.files[identity], self.checkpoints[identity] = (
                    folder / "capture.jsonl",
                    folder / "complete.json",
                )
            capture = self.captures[evidence]
            values = VALUES if evidence == FIRST else UPDATED
            extra = dict(
                raw_sha256=digest(lineage._encoded(capture)),
                source_request_offset=17,
                source_count=32,
                received_at=capture["received_at"],
            )
            content_digest = digest(identity.encode())
            self.rows[identity] = dict(
                version_identity=identity,
                ordinal=11 + i,
                market=market,
                instrument=CODES[market],
                trading_day=FRIDAY,
                week_start=MONDAY,
                week_end=FRIDAY,
                source_trading_day=DAY,
                received_at=postgres_receipt_time(capture["received_at"]),
                received_at_raw=capture["received_at"],
                is_final=False,
                first_available_at=self.publications[evidence],
                snapshot_available_at=available,
                raw_sha256=extra["raw_sha256"],
                content_digest=content_digest,
                native_price_unit="0.001 CNY",
                native_volume_unit="lot",
                native_amount_unit="0.001 CNY",
                **dict(
                    zip((k + "_native" for k in lineage._FIELDS), values, strict=True)
                ),
            )
            self.details[identity] = dict(
                family="stock",
                version_identity=identity,
                ordinal=11 + i,
                market=market,
                instrument=CODES[market],
                trading_day=FRIDAY,
                week_start=MONDAY,
                week_end=FRIDAY,
                source_native_day=DAY,
                received_at=self.rows[identity]["received_at"],
                extra=extra,
                **dict(zip(lineage._FIELDS, values, strict=True)),
                publication_id="pub-" + identity,
                decision_at=available - TICK,
                usable_at=available,
                publication_payload=dumps(
                    Publication(
                        request=PublicationRequest(
                            identity="pub-" + identity,
                            occurrence="occurrence-" + identity,
                            version=Key(Kind.VERSION, identity),
                            rule_revision="r1",
                            decision=Decision.PUBLISH,
                            scope=Scope(),
                            evidence=(),
                            claimed_grades=frozenset(),
                            reason="synthetic publication",
                            effective_at=available,
                        ),
                        decision_at=available - TICK,
                        usable_at=available,
                    )
                ),
            )
            self.sources[identity] = dict(
                version_identity=evidence,
                ordinal=self.rows[evidence]["ordinal"],
                publication_id="pub-" + evidence,
                usable_at=self.publications[evidence],
                content_digest=digest(evidence.encode()),
                row_choices=1,
            )
            run, binding = (
                Key(Kind.RUN, "run-" + identity),
                Key(Kind.BINDING, "stock-fixture", "r1"),
            )
            acquisition = AcquisitionOccurrence(
                identity="acq-" + identity,
                run=run,
                request_identity="request-" + identity,
                source=Key(Kind.SOURCE, "stock-fixture", "r1"),
                binding=binding,
                mapping="stock-weekly",
                scope=Scope(),
                parameters=(),
                requested_at=RECEIVED,
                obtained_at=RECEIVED,
                source_observed_at=None,
                source_frame_identity=None,
                result_mode="native",
                completeness="bounded",
                freshness="retained",
                terminal_result="success",
                external_receipt=str(root / identity),
            )
            version = DatasetVersion(
                identity=identity,
                definition=Key(Kind.DEFINITION, lineage.ASSET, "r1"),
                finite_scope=FiniteScope(("stock:synthetic",)),
                scope=Scope(),
                frozen_at=available - TICK,
                run=run,
                content_digest=content_digest,
                binding=binding,
                mapping="stock-weekly",
                acquisitions=(acquisition.key,),
            )
            self.records[version.key], self.records[acquisition.key] = (
                version,
                acquisition,
            )
        for identity in (FIRST, SECOND):
            self.retain(identity)

    def retain(self, identity=SECOND, *, lines=None):
        capture = self.captures[identity]
        # An unrelated setup receipt makes file/line offsets observable.
        raw = b'{"operation":"MConnect","note":"synthetic"}\n' + (
            b"\n".join(lines or [lineage._encoded(capture)]) + b"\n"
        )
        self.files[identity].write_bytes(raw)
        self.checkpoints[identity].write_bytes(
            lineage._encoded(
                dict(
                    mode="stock-week-scope",
                    arguments=["17", "32", capture["code"]],
                    raw_sha256=digest(raw),
                )
            )
        )
        for version in (FIRST, SNAPSHOT) if identity == FIRST else (SECOND,):
            sha = digest(lineage._encoded(capture))
            self.rows[version]["raw_sha256"] = sha
            self.details[version]["extra"]["raw_sha256"] = sha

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

    def execute(self, statement, params=None):
        query = statement if isinstance(statement, str) else statement.as_string()
        self.calls.append((query, params))
        if self.public_error and '"mdf_stock".weekly_at' in query:
            raise self.public_error
        rows = []
        if params is None and query.startswith("SET TRANSACTION"):
            assert query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        elif 'SELECT version_identity FROM "mdf_stock".weekly_at' in query:
            cutoff, pin = params
            candidates = [
                v
                for v, at in self.publications.items()
                if at <= cutoff and pin in (None, v)
            ]
            rows = [dict(version_identity=candidates[-1])] if candidates else []
        elif 'FROM "mdf_stock".weekly_at' in query:
            assert (
                params["market"] == self.market
                and params["instrument"] == CODES[self.market]
            )
            assert params["start"] == params["end"]
            assert params["version"] in self.rows
            # jsonb_agg from the public adapter returns ISO strings.
            rows = [
                dict(
                    total=self.total,
                    rows=[
                        json.loads(
                            json.dumps(self.rows[params["version"]], default=str)
                        )
                    ],
                )
            ]
        elif "pg_get_functiondef" in query:
            if self.metadata_error:
                raise self.metadata_error
            rows = [dict(definition=self.definition)]
        elif "has_table_privilege" in query:
            rows = [dict(admitted=True)]
        elif "CROSS JOIN LATERAL" in query:
            assert '"mdf_weekly_fixture".weekly_bar' in query
            assert "b.version_identity=%(version)s AND b.ordinal=%(ordinal)s" in query
            detail = self.details.get(params["version"])
            rows = [detail] if detail else []
        elif "FROM" in query and ".weekly_bar earlier" in query:
            assert "earlier.extra::jsonb=%(extra)s::jsonb" in query
            assert "p.usable_at<=%(selected_at)s" in query
            selected = next(
                v for v, at in self.publications.items() if at == params["selected_at"]
            )
            source = self.sources.get(selected)
            rows = [source] if source else []
        else:
            assert '"mdf_weekly_fixture".records' in query
            record = self.records.get(Key(Kind(params[0]), params[1], params[2]))
            rows = [dict(payload=dumps(record))] if record else []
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
    day=DAY,
    roots=None,
    verify=True,
):
    monkeypatch.setattr(cli, "connect", lambda: fixture)
    args = ["--as-of", (cutoff or fixture.publications[SECOND]).isoformat()]
    if verify:
        args += ["--verify-originals"]
    for root in [fixture.root] if roots is None else roots:
        args += ["--archive-root", str(root)]
    args += [
        "stock-bars",
        ("SZ", "SH", "BJ")[fixture.market],
        CODES[fixture.market],
        str(day),
        "--period",
        "1w",
    ]
    if revision:
        args += ["--revision", revision]
    exit_code = cli.main(args)
    report = json.loads(capsys.readouterr().out)
    assert fixture.calls[0] == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        None,
    )
    assert sum(q.startswith("SET TRANSACTION") for q, _ in fixture.calls) == 1
    return exit_code, report


def test_marked_publication_lineage_preserves_logical_and_checked_clocks(
    monkeypatch, capsys, tmp_path
):
    product = ProductFixture(tmp_path)
    product.definition = product.definition.replace(
        ".weekly_facts_at", ".stock_weekly_facts_at"
    )
    detail = product.details[SECOND]
    checked = product.publications[SECOND]
    logical = checked - TICK
    publication = loads(detail["publication_payload"])
    marked = replace(publication, usable_at=logical, stock_weekly_commit_required=True)
    detail.update(
        commit_required=True,
        logical_usable_at=logical,
        publication_payload=dumps(marked),
    )
    assert loads(dumps(marked)) == marked
    assert "stock_weekly_commit_required" not in dumps(publication)
    assert not eligible_as_of((marked,), checked)
    assert not eligible_as_of((marked,), logical, stock_weekly_clock=lambda _: checked)
    assert eligible_as_of((marked,), checked, stock_weekly_clock=lambda _: checked)

    _, report = run_cli(monkeypatch, capsys, product, revision=SECOND, cutoff=checked)
    assert report["evidence_gaps"] == []
    assert report["publication"]["usable_at"] == str(logical)
    assert report["publication"]["checked_available_at"] == str(checked)
    assert report["available_at"] == str(checked)
    assert any(
        "stock_weekly_visible_publication" in query for query, _ in product.calls
    )


def test_publish_input_uses_checkpoint_and_exact_native_stock_values(tmp_path):
    product = ProductFixture(tmp_path, market=0, compressed=True, setup=True)
    path = product.files[SECOND]
    capture, native, archive_hash = producer._receipt(path)
    rows = producer._rows(capture, native, (DAY, FRIDAY))
    assert len(rows) == 1
    row = rows[0]
    assert (row["trading_day"], row["source_trading_day"], row["is_final"]) == (
        FRIDAY.isoformat(),
        DAY.isoformat(),
        False,
    )
    assert tuple(row[k] for k in lineage._FIELDS) == UPDATED
    assert row["raw_sha256"] == product.rows[SECOND]["raw_sha256"]
    assert archive_hash == digest(path.read_bytes())
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ContractError, match="stock_weekly_archive_digest"):
        producer._receipt(path)


@pytest.mark.parametrize("market", [0, 1, 2])
@pytest.mark.parametrize(
    "compressed,setup", [(False, False), (True, False), (True, True)]
)
def test_public_snapshot_carries_original_acquisition_and_exact_wire_locator(
    tmp_path, monkeypatch, capsys, market, compressed, setup
):
    fixture = ProductFixture(tmp_path, market, compressed=compressed, setup=setup)
    code, result = run_cli(
        monkeypatch, capsys, fixture, cutoff=fixture.publications[SNAPSHOT]
    )
    assert code == 0 and result["evidence_gaps"] == []
    assert (
        result["revision"] == SNAPSHOT and result["publication_id"] == "pub-" + SNAPSHOT
    )
    assert (
        result["evidence_revision"] == FIRST
        and result["evidence_publication_id"] == "pub-" + FIRST
    )
    assert result["batch_id"] == "request-" + FIRST
    assert result["available_at"] != result["version_available_at"]
    assert (
        tuple(result["business_row"][k + "_native"] for k in lineage._FIELDS) == VALUES
    )
    original = result["originals"][0]
    assert (
        original["verification"] == "verified"
        and original["record_binding"] == "matched"
    )
    raw = fixture.files[FIRST].read_bytes()
    assert original["sha256"] == digest(raw) and original["verified_bytes"] == len(raw)
    selector = original["selector"]
    assert (
        selector["jsonl_line"] == 1
        and selector["json_pointer"] == "/source_projection/List/1"
    )
    a, b = selector["receipt_file_byte_range"]
    assert json.loads(raw[a:b]) == fixture.captures[FIRST]
    assert selector["receipt_received_at"] == result["received_at_raw"]
    for key in ("request_wire", "response_wire"):
        a, b = selector[key]["file_byte_range"]
        assert digest(b64decode(raw[a:b])) == selector[key]["sha256"]
    response = selector["response_wire"]
    wire = b64decode(fixture.captures[FIRST]["response_wire"])
    a, b = response["frame_byte_range"]
    assert a == (16 if setup else 0) and b == len(wire)
    body = wire[a + 16 : b]
    if compressed:
        body = zlib.decompress(body)
    a, b = response["decoded_body_byte_range"]
    assert body[a:b] == fixture.native[FIRST][1]


@pytest.mark.parametrize("pin", [None, FIRST, SECOND])
@pytest.mark.parametrize("before", [False, True])
def test_first_publication_microsecond_boundary_and_revision_gate(
    tmp_path, monkeypatch, capsys, pin, before
):
    fixture = ProductFixture(tmp_path)
    code, result = run_cli(
        monkeypatch,
        capsys,
        fixture,
        revision=pin,
        cutoff=fixture.publications[FIRST] - (TICK if before else timedelta()),
    )
    found = not before and pin in (None, FIRST)
    assert code == (0 if found else 1)
    assert result["state"] == ("found" if found else "not_available")


@pytest.mark.parametrize("weekday", range(5))
def test_same_week_any_trading_day_and_pinned_old_version(
    tmp_path, monkeypatch, capsys, weekday
):
    fixture = ProductFixture(tmp_path)
    code, result = run_cli(
        monkeypatch,
        capsys,
        fixture,
        day=MONDAY + timedelta(days=weekday),
        revision=FIRST,
    )
    assert code == 0 and result["revision"] == FIRST
    assert result["key"]["day"] == str(FRIDAY)
    assert result["publication"] == {
        "decision": "publish",
        "decision_at": str(fixture.publications[FIRST] - TICK),
        "effective_at": str(fixture.publications[FIRST]),
        "usable_at": str(fixture.publications[FIRST]),
    }
    assert result["business_row"]["source_trading_day"] == str(DAY)
    assert (
        tuple(result["business_row"][k + "_native"] for k in lineage._FIELDS) == VALUES
    )


def test_later_query_day_in_same_incomplete_week(tmp_path, monkeypatch, capsys):
    fixture = ProductFixture(tmp_path)
    fixture.rows[FIRST].update(trading_day=DAY, week_end=DAY)
    fixture.details[FIRST].update(trading_day=DAY, week_end=DAY)
    code, result = run_cli(monkeypatch, capsys, fixture, day=FRIDAY, revision=FIRST)
    assert code == 0 and result["key"]["day"] == str(DAY)
    assert result["business_row"]["is_final"] is False


@pytest.mark.parametrize(
    "case,expected",
    [
        ("roots", "archive_roots_required"),
        ("file", "original_unavailable"),
        ("checkpoint", "original_unavailable"),
        ("sha", "digest_mismatch"),
        ("symlink", "locator_not_admitted"),
        ("checkpoint_symlink", "locator_not_admitted"),
        ("binding", "stock_weekly_binding_not_unique"),
        ("binding_ambiguous", "stock_weekly_binding_not_unique"),
        ("permission", "stock_weekly_metadata_unavailable"),
        ("detail", "stock_weekly_metadata_missing_or_ambiguous"),
        ("source", "stock_weekly_source_publication_missing"),
        ("acquisition", "stock_weekly_canonical_record_missing_or_ambiguous"),
        ("mapping", "stock_weekly_acquisition_identity"),
        ("source_rows", "stock_weekly_source_row_ambiguous"),
        ("source_clock", "stock_weekly_source_publication_clock"),
        ("metadata_clock", "stock_weekly_metadata_receipt_mismatch"),
    ],
)
def test_evidence_failures_preserve_public_fact(
    tmp_path, monkeypatch, capsys, case, expected
):
    fixture = ProductFixture(tmp_path / "admitted")
    roots = [] if case == "roots" else [fixture.root]
    path = fixture.files[SECOND]
    if case == "file":
        path.unlink()
    elif case == "checkpoint":
        fixture.checkpoints[SECOND].unlink()
    elif case == "sha":
        path.write_bytes(b"damaged")
    elif case in ("symlink", "checkpoint_symlink"):
        path = fixture.checkpoints[SECOND] if case == "checkpoint_symlink" else path
        outside = tmp_path / "outside"
        path.rename(outside)
        path.symlink_to(outside)
    elif case == "binding":
        fixture.definition = "SELECT unrelated()"
    elif case == "binding_ambiguous":
        fixture.definition *= 2
    elif case == "permission":
        fixture.metadata_error = psycopg.errors.InsufficientPrivilege(
            "private fixture detail"
        )
    elif case == "detail":
        fixture.details.pop(SECOND)
    elif case == "source":
        fixture.sources.pop(SECOND)
    elif case == "source_rows":
        fixture.sources[SECOND]["row_choices"] = 2
    elif case == "source_clock":
        fixture.sources[SECOND]["usable_at"] += TICK
    elif case == "metadata_clock":
        fixture.details[SECOND]["extra"]["received_at"] = fixture.rows[SECOND][
            "received_at_raw"
        ].replace("719Z", "718Z")
    elif case in ("acquisition", "mapping"):
        key = Key(Kind.ACQUISITION, "acq-" + SECOND)
        if case == "acquisition":
            fixture.records.pop(key)
        else:
            fixture.records[key] = replace(fixture.records[key], mapping="unrelated")
    code, result = run_cli(monkeypatch, capsys, fixture, roots=roots)
    assert code == 3 and result["state"] == "found"
    assert (
        tuple(result["business_row"][k + "_native"] for k in lineage._FIELDS) == UPDATED
    )
    assert result["evidence_gaps"] == [expected]
    assert result["originals"][0]["verification"] != "verified"
    assert "private fixture detail" not in json.dumps(result)
    if case == "acquisition":
        assert (
            result["publication_id"]
            == result["evidence_publication_id"]
            == "pub-" + SECOND
        )


@pytest.mark.parametrize(
    "case",
    [
        "market",
        "code",
        "period",
        "start",
        "count",
        "success",
        "wire_type",
        "wire_offset",
        "wire_market",
        "wire_code",
        "wire_count",
        "response_identity",
        "response_operation",
        "wire_value",
        "projection",
        "native_date",
        "duplicate_week",
        "duplicate_capture",
        "missing_capture",
        "nanosecond",
        "postgres_clock",
        "requested_clock",
        "checkpoint_mode",
        "checkpoint_arguments",
        "invalid_json",
        *lineage._FIELDS,
    ],
)
def test_matching_archive_hash_never_suffices_for_verified(
    tmp_path, monkeypatch, capsys, case
):
    fixture = ProductFixture(tmp_path)
    capture = fixture.captures[SECOND]
    if case in ("market", "code", "period", "start", "count", "success"):
        capture[case] = dict(
            market=0, code="sh605998", period=9, start=18, count=31, success=False
        )[case]
    elif case.startswith(("wire_", "response_")):
        key = (
            "response_wire"
            if case in ("wire_value", "response_identity", "response_operation")
            else "request_wire"
        )
        wire = bytearray(b64decode(capture[key]))
        wire[
            dict(
                wire_type=20,
                wire_offset=24,
                wire_market=12,
                wire_code=14,
                wire_count=26,
                response_identity=5,
                response_operation=10,
                wire_value=-1,
            )[case]
        ] ^= 1
        capture[key] = b64encode(wire).decode()
    elif case == "projection":
        capture["source_projection"]["List"][1]["Volume"] += 1
    elif case in ("native_date", "duplicate_week"):
        wire = bytearray(b64decode(capture["response_wire"]))
        day = DAY + timedelta(days=1)
        index = 0 if case == "duplicate_week" else 1
        offset = 18 + (len(fixture.native[SECOND][0]) if index else 0)
        struct.pack_into("<I", wire, offset, int(day.strftime("%Y%m%d")))
        capture["response_wire"] = b64encode(wire).decode()
        capture["source_projection"]["List"][index]["Time"] = f"{day}T15:00:00+08:00"
    elif case == "nanosecond":
        capture["received_at"] = capture["received_at"].replace("719Z", "718Z")
    elif case == "postgres_clock":
        fixture.rows[SECOND]["received_at"] -= TICK
        fixture.details[SECOND]["received_at"] -= TICK
    elif case == "requested_clock":
        capture["requested_at"] = capture["received_at"].replace("719Z", "720Z")
    elif case in lineage._FIELDS:
        fixture.rows[SECOND][case + "_native"] += 1
        fixture.details[SECOND][case] += 1
    lines = [lineage._encoded(capture)] * 2 if case == "duplicate_capture" else None
    if case == "missing_capture":
        lines = [b'{"success":false}']
    if case == "invalid_json":
        lines = [b"invalid"]
    fixture.retain(lines=lines)
    if case.startswith("checkpoint_"):
        path = fixture.checkpoints[SECOND]
        checkpoint = json.loads(path.read_bytes())
        checkpoint["mode" if case == "checkpoint_mode" else "arguments"] = "wrong"
        path.write_bytes(lineage._encoded(checkpoint))
    code, result = run_cli(monkeypatch, capsys, fixture)
    original = result["originals"][0]
    assert code == 3 and result["state"] == "found" and result["evidence_gaps"]
    assert original["sha256"] == digest(fixture.files[SECOND].read_bytes())
    assert original["verification"] == "record_binding_unverified"
    assert (
        original["record_binding"] != "matched"
        and "json_pointer" not in original["selector"]
    )


def test_no_verify_keeps_fact_and_ambiguous_public_rows_are_refused(
    tmp_path, monkeypatch, capsys
):
    fixture = ProductFixture(tmp_path)
    code, result = run_cli(monkeypatch, capsys, fixture, roots=[], verify=False)
    assert code == 0 and result["evidence_gaps"] == ["archive_roots_required"]
    assert result["originals"][0]["verification"] == "not_checked"
    fixture.total = 2
    with pytest.raises(ContractError, match="stock_weekly_business_row_ambiguous"):
        run_cli(monkeypatch, capsys, fixture)


@pytest.mark.parametrize(
    "case,classification",
    [
        ("query", "stock_weekly_public_read_unavailable"),
        ("parse", "stock_weekly_public_row_invalid"),
    ],
)
def test_public_selection_failure_is_never_treated_as_missing_evidence_or_no_fact(
    tmp_path, monkeypatch, capsys, case, classification
):
    fixture = ProductFixture(tmp_path)
    if case == "query":
        fixture.public_error = psycopg.errors.UndefinedFunction(
            "private fixture detail"
        )
    else:
        fixture.rows[SECOND]["trading_day"] = "invalid"
    with pytest.raises(ContractError, match="^" + classification + "$"):
        run_cli(monkeypatch, capsys, fixture)
    assert not any("pg_get_functiondef" in q for q, _ in fixture.calls)


@pytest.mark.parametrize(
    "fraction,projected",
    [("123456719", "123457"), ("123456500", "123456"), ("999999999", "000000")],
)
def test_nanoseconds_round_like_postgres_without_losing_source_precision(
    fraction, projected
):
    raw = f"2042-06-09T23:59:59.{fraction}Z"
    stamp = postgres_receipt_time(raw)
    assert stamp.strftime("%f") == projected
    assert (stamp.date() == date(2042, 6, 10)) == (fraction == "999999999")
    assert exact_time(raw) != exact_time(stamp.isoformat())
