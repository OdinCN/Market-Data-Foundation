"""Synthetic public releases and originals; never open a database or upstream."""

import copy
import json
import os
import struct
import zlib
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlencode
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_fund_directory as lineage
from market_data_foundation.historical import (
    lineage_fund_directory_official as official,
)
from market_data_foundation.historical.lineage_market_fund import _encoded
from market_data_foundation.historical.record_lineage import evidence_report
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from scripts import mdf_record_lineage as cli

AVAILABLE = datetime(2044, 5, 6, 1, 2, 3, 456789, UTC)
OBSERVED = AVAILABLE - timedelta(seconds=2)
RECEIVED = "2044-05-06T01:02:00.123456789Z"
JOB = "00000000-0000-0000-0000-000000000042"
VERSION = "tdx-live-etf-list-" + JOB
NEWER = "synthetic-newer-version"
SCHEMA = "mdf_p3_canonical_kernel_r1_fund_lineage_fixture"
TICK = timedelta(microseconds=1)
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("fund directory lineage must remain offline")

    monkeypatch.setattr(cli, "connect", forbidden)
    monkeypatch.setattr(cli, "garage_reader", forbidden)
    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)


def url(exchange, purpose):
    if exchange == "SH":
        query = dict(
            sqlId="FUND_LIST",
            isPagination="true",
            **{
                "pageHelp.pageSize": "2000",
                "pageHelp.pageNo": "1",
                "pageHelp.beginPage": "1",
                "pageHelp.endPage": "1",
                "pageHelp.cacheSize": "1",
            },
        )
        if purpose == "limit_20pct":
            query.update(
                fundType="",
                subClass="09,15,31",
                etfApType="",
                order="fundType|asc,subClass|asc,fundCode|asc",
            )
        elif purpose == "t0":
            query["swingTrade"] = "是"
        return "https://query.sse.com.cn/commonSoaQuery.do?" + urlencode(query)
    query = dict(
        SHOWTYPE="xlsx",
        CATALOGID="1000_lf" if purpose == "t0" else "1105",
        TABKEY={"primary": "tab1", "limit_20pct": "tab2", "t0": "tab3"}[purpose],
    )
    return (
        ("https://fund.szse.cn" if purpose == "t0" else "https://www.szse.cn")
        + "/api/report/ShowReport?"
        + urlencode(query)
    )


def xlsx(
    rows, purpose, *, sheet_name=None, target="worksheets/sheet1.xml", formula=False
):
    sheet = ET.Element(f"{{{NS}}}worksheet")
    data = ET.SubElement(sheet, f"{{{NS}}}sheetData")
    headers = list(rows[0])
    for number, values in enumerate([headers, *[list(r.values()) for r in rows]], 1):
        row = ET.SubElement(data, f"{{{NS}}}row", r=str(number))
        for column, value in enumerate(values):
            cell = ET.SubElement(
                row, f"{{{NS}}}c", r=f"{chr(65 + column)}{number}", t="inlineStr"
            )
            inline = ET.SubElement(cell, f"{{{NS}}}is")
            ET.SubElement(inline, f"{{{NS}}}t").text = value
            if formula and number == 2:
                ET.SubElement(cell, f"{{{NS}}}f").text = "1+1"
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{NS}" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{sheet_name or official._SHEETS[purpose]}" '
            'r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships><Relationship Id="rId1" Target="{target}"/>'
            "</Relationships>",
        )
        archive.writestr("xl/worksheets/sheet1.xml", ET.tostring(sheet))
    return output.getvalue()


def sse(rows):
    return json.dumps(
        dict(
            sqlId="FUND_LIST",
            result=rows,
            pageHelp=dict(
                total=len(rows),
                pageNo=1,
                pageSize=2000,
                pageCount=1 if rows else 0,
                data=rows,
            ),
        ),
        ensure_ascii=False,
    ).encode()


class Fixture:
    def __init__(
        self, root, exchange="SH", *, positive=False, compressed=True, setup=True
    ):
        self.root, self.exchange = root, exchange
        self.market = {"SH": 1, "SZ": 0}[exchange]
        self.code = "519990" if self.market else "159990"
        self.depth, self.rollbacks = 0, 0
        self.queries = []
        self.selection_error = self.metadata_error = None
        self.metadata_error_at = None
        self.publication = dict(
            identity="synthetic-publication",
            decision="publish",
            decision_at=AVAILABLE,
            usable_at=AVAILABLE,
            effective_at=None,
            first_published_at=AVAILABLE,
        )
        self.bindings = [dict(canonical_schema=SCHEMA)]
        self.classified = True
        self.row = dict(
            version_identity=VERSION,
            market=self.market,
            instrument=self.code,
            exchange=exchange,
            fund_id=f"fund:{exchange}:{self.code}",
            name="沪例" if self.market else "深例",
            full_name="合成官方基金",
            fund_type="ETF",
            access_scope="listed",
            security_id="synthetic-quotation-route",
            limit_20pct=positive,
            limit_20pct_status="yes" if positive else "no",
            turnaround_status="yes" if positive else "no",
            available_at=AVAILABLE,
        )
        self.members = {
            VERSION: [self.row],
            NEWER: [
                dict(
                    self.row,
                    version_identity=NEWER,
                    name="较新样本",
                    available_at=AVAILABLE + timedelta(days=1),
                )
            ],
        }
        self.versions = {VERSION: AVAILABLE, NEWER: AVAILABLE + timedelta(days=1)}
        self.provenance = dict(
            peer="synthetic-peer:7709",
            job_url="/api/r5/tdx/live-workbench/etf-list/jobs/" + JOB,
        )
        self.source = dict(
            version_identity=VERSION,
            market=self.market,
            instrument=self.code,
            source_id="sse-full" if self.market else "szse-directory",
            source_url=url(exchange, "primary"),
            raw_sha256=None,
            source_observed_at=OBSERVED,
            received_at=None,
            raw_exchange_type="00" if self.market else "ETF",
            raw_exchange_subtype="03" if self.market else "股票基金",
            directory_material="a" * 64,
            directory_sha256=None,
            directory_observed_at=datetime.fromisoformat(RECEIVED),
            row_locator="a" * 64 + ":/List/1",
            original=dict(classification_evidence={}),
        )
        self.directory = root / "etf-list" / JOB
        self.official = self.directory / "official-fund"
        self.official.mkdir(parents=True)
        self.paths, self.documents = {}, {}
        for purpose in ("primary", "limit_20pct", "t0"):
            if self.market:
                native = dict(
                    fundCode=self.code,
                    fundType="00",
                    subClass="03",
                    etfApType="0",
                    fundAbbr="官方短名",
                    secNameFull=self.row["full_name"],
                )
                neighbor = dict(native, fundCode="519991", secNameFull="官方邻行")
            else:
                native = dict(
                    基金代码=self.code,
                    基金简称=self.row["full_name"],
                    基金类别="ETF",
                    投资类别="股票基金",
                )
                if purpose == "limit_20pct":
                    native["涨跌幅限制"] = "20%"
                elif purpose == "t0":
                    native["上市日期"] = "2044-05-05"
                neighbor = dict(native, 基金代码="159991", 基金简称="官方邻行")
            rows = (
                [neighbor, native]
                if purpose == "primary"
                else [native if positive else neighbor]
            )
            self.documents[purpose] = rows
            path = self.official / f"synthetic-{purpose}.raw"
            self.paths[purpose] = path
            self.write_official(purpose)
        self.make_capture(compressed, setup)
        self.write_wire()

    def write_official(self, purpose, *, raw=None):
        if raw is None:
            raw = (
                sse(self.documents[purpose])
                if self.market
                else xlsx(self.documents[purpose], purpose)
            )
        self.paths[purpose].write_bytes(raw)
        proof = dict(
            source_id=(
                {"primary": "sse-full", "limit_20pct": "sse-20", "t0": "sse-t0"}
                if self.market
                else {
                    "primary": "szse-directory",
                    "limit_20pct": "szse-20",
                    "t0": "szse-t0",
                }
            )[purpose],
            source_url=url(self.exchange, purpose),
            path=str(self.paths[purpose]),
            raw_sha256=digest(raw),
            http_status=200,
            requested_at=(OBSERVED - TICK).isoformat(),
            observed_at=OBSERVED.isoformat(),
        )
        if purpose != "primary":
            proof["present"] = self.row["limit_20pct"]
        if purpose == "limit_20pct":
            proof["basis"] = official._COMPLEMENT
        elif purpose == "t0" and not self.market:
            proof.update(
                basis=official._COMPLEMENT,
                complete=True,
                business_date=OBSERVED.date().isoformat(),
                directory_raw_sha256=self.source["raw_sha256"],
                metadata_raw_sha256="c" * 64,
                directory_metadata_raw_sha256="d" * 64,
            )
        self.source["original"]["classification_evidence"][purpose] = proof
        if purpose == "primary":
            self.source["raw_sha256"] = digest(raw)

    def make_capture(self, compressed, setup):
        entries = [
            dict(Code="519991" if self.market else "159991", Name="邻行"),
            dict(Code=self.code, Name=self.row["name"]),
        ]
        records = []
        for entry in entries:
            records.append(
                entry["Code"].encode()
                + b"\0\0"
                + entry["Name"].encode("gbk").ljust(8, b"\0")
                + bytes(13)
            )
        body = struct.pack("<H", len(records)) + b"".join(records)
        sent = request_wire(
            SimpleNamespace(operation="GetCode", market=self.market, start=7000), 7
        )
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
        self.capture = dict(
            operation="GetCode",
            market=self.market,
            start=7000,
            count=1000,
            peer=self.provenance["peer"],
            success=True,
            request_wire_writes=1,
            requested_at="2044-05-06T01:02:00.000000001Z",
            received_at=RECEIVED,
            request_wire=b64encode(sent).decode(),
            response_wire=b64encode(response).decode(),
            source_projection=dict(Count=2, List=entries),
        )

    def write_wire(self):
        raw = json.dumps(
            [dict(operation="GetCount"), self.capture], ensure_ascii=False, indent=2
        ).encode()
        self.raw_path = self.directory / "raw-batch.json"
        self.raw_path.write_bytes(raw)
        self.provenance["raw_sha256"] = digest(raw)
        self.source["directory_sha256"] = digest(
            _encoded(self.capture["source_projection"])
        )

    def args(self, *, verify=True, cutoff=AVAILABLE, roots=None, revision=VERSION):
        parsed = cli.parser().parse_args(
            [
                "--as-of",
                cutoff.isoformat(),
                *(["--verify-originals"] if verify else []),
                "fund-directory",
                self.exchange,
                self.code,
                *(["--revision", revision] if revision else []),
            ]
        )
        parsed.archive_root = [self.root] if roots is None else roots
        return parsed

    def lookup(self, **kw):
        return lineage.lookup(self, self.args(**kw))

    def report(self, **kw):
        return evidence_report(
            self.lookup(**kw), verify=True, local_roots=kw.get("roots", [self.root])
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    @contextmanager
    def transaction(self):
        self.depth += 1
        try:
            yield
        except Exception:
            self.rollbacks += 1
            raise
        finally:
            self.depth -= 1

    def cursor(self, **kw):
        return Cursor(self)

    def execute(self, query, params=None):
        if query.startswith("SET TRANSACTION"):
            self.queries.append((query, params))
            return self
        assert query == "SELECT to_regprocedure(%s)"
        self.queries.append((query, params))
        return SimpleNamespace(
            fetchone=lambda: ("installed" if self.classified else None,)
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
        c = self.conn
        assert c.depth >= 1
        c.queries.append((text, params))
        if "mdf_fund.release_at" in text:
            if c.selection_error:
                raise c.selection_error
            cutoff, fixed = params
            releases = [
                dict(version_identity=v, available_at=t)
                for v, t in c.versions.items()
                if t <= cutoff and fixed in (None, v)
            ]
            self.rows = sorted(releases, key=lambda r: r["available_at"], reverse=True)[
                :1
            ]
        elif "members_at" in text:
            assert "WHERE market=%s AND instrument=%s LIMIT 2" in text
            cutoff, version, market, code = params
            self.rows = [
                r
                for r in c.members[version]
                if (r["market"], r["instrument"]) == (market, code)
            ]
        else:
            assert any("members_at" in q for q, _ in c.queries)
            if c.metadata_error and (
                c.metadata_error_at is None or c.metadata_error_at in text
            ):
                raise c.metadata_error
            if "mdf_fund.binding" in text:
                self.rows = c.bindings
            else:
                assert f'"{SCHEMA}"' in text
                assert params["version"] == VERSION
                if "fund_publication" in text:
                    self.rows = [c.publication]
                elif "mdf_fund.releases" in text:
                    self.rows = [
                        dict(
                            run_identity=VERSION + "-run",
                            frozen_at=OBSERVED,
                            content_sha256="c" * 64,
                            batch_received_at=OBSERVED,
                            provenance=c.provenance,
                        )
                    ]
                elif "fund_member_evidence" in text:
                    assert "market=%(market)s AND instrument=%(code)s" in text
                    assert (params["market"], params["code"]) == (c.market, c.code)
                    self.rows = [c.source]
                else:
                    raise AssertionError(text)
        self.rows = copy.deepcopy(self.rows)
        return self

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize("exchange", ["SH", "SZ"])
@pytest.mark.parametrize("positive", [False, True])
def test_pinned_boundary_markets_and_independent_roles(tmp_path, exchange, positive):
    f = Fixture(tmp_path, exchange, positive=positive)
    report = f.report(cutoff=AVAILABLE + timedelta(days=2))
    assert report["revision"] == VERSION
    assert report["key"]["fund_id"] == f"fund:{exchange}:{f.code}"
    assert report["directory_row"]["security_id"] == "synthetic-quotation-route"
    assert report["publication_id"] == "synthetic-publication"
    assert report["evidence_gaps"] == []
    assert [r["verification"] for r in report["originals"]] == ["verified"] * 4
    by_role = {r["role"]: r for r in report["originals"]}
    primary = by_role["official_directory"]["selector"]
    assert (
        primary["fields"]["secNameFull" if f.market else "基金简称"]
        == f.row["full_name"]
    )
    if f.market:
        assert primary["json_pointer"] == "/result/1"
    else:
        assert primary["worksheet"] == "xl/worksheets/sheet1.xml"
        assert primary["worksheet_row"] == 3
    for role in ("official_t0", "official_limit_20pct"):
        assert by_role[role]["selector"]["target_absent_from_complete_list"] is (
            not positive
        )
    if not positive:
        for role in ("official_t0", "official_limit_20pct"):
            selector = by_role[role]["selector"]
            assert selector["primary_directory_sha256"] == f.source["raw_sha256"]
            assert selector["completeness_scope"] == (
                "verified_provider_pagination"
                if f.market
                else "published_completeness_evidence"
            )
        if not f.market:
            assert by_role["official_t0"]["selector"]["business_date"] == "2044-05-06"
    wire = by_role["tdx_directory_response"]["selector"]
    assert wire["json_pointer"] == "/1/source_projection/List/1"
    assert wire["receipt_received_at"] == RECEIVED
    assert wire["market"] == f.market and wire["page_offset"] == 7000
    assert wire["decoded_body_byte_range"] == [31, 60]
    assert f.lookup(cutoff=AVAILABLE - TICK) is None
    parsed = f.args()
    parsed.exchange = "SZ" if exchange == "SH" else "SH"
    assert lineage.lookup(f, parsed) is None


def test_default_release_and_legacy_compatibility_do_not_fall_back(tmp_path):
    f = Fixture(tmp_path)
    f.classified = False
    assert f.lookup()["compatibility"] == "members_at"
    assert f.lookup(revision=None)["revision"] == VERSION
    f.members[NEWER] = []
    assert f.lookup(revision=None, cutoff=AVAILABLE + timedelta(days=2)) is None


def test_official_only_published_member_needs_no_getcode_proof(tmp_path):
    f = Fixture(tmp_path)
    f.row["tdx_matched"] = False
    for key in (
        "directory_material",
        "directory_sha256",
        "directory_observed_at",
        "row_locator",
    ):
        f.source[key] = None
    report = f.report()
    assert [item["verification"] for item in report["originals"]] == ["verified"] * 3
    assert {item["role"] for item in report["originals"]} == {
        "official_directory",
        "official_limit_20pct",
        "official_t0",
    }
    assert not report["evidence_gaps"]
    assert any(
        item.get("purpose") == "tdx_directory_match"
        and item["original_state"] == "not_claimed"
        for item in report["supporting_evidence"]
    )


@pytest.mark.parametrize(
    "damage",
    [
        "basis",
        "complete",
        "date",
        "primary_sha",
        "metadata_sha",
        "directory_metadata_sha",
        "limit_basis",
        "unverified_primary",
        "t0_column",
        "limit_column",
    ],
)
def test_negative_rule_cannot_outlive_its_completeness_evidence(tmp_path, damage):
    f = Fixture(tmp_path, "SZ")
    proofs = f.source["original"]["classification_evidence"]
    role = "official_t0"
    if damage == "unverified_primary":
        f.paths["primary"].unlink()
    elif damage == "t0_column":
        f.documents["t0"][0].pop("上市日期")
        f.write_official("t0")
    elif damage == "limit_column":
        f.documents["limit_20pct"][0].pop("涨跌幅限制")
        f.write_official("limit_20pct")
        role = "official_limit_20pct"
    else:
        purpose, key, value = {
            "basis": ("t0", "basis", None),
            "complete": ("t0", "complete", False),
            "date": ("t0", "business_date", "2044-05-07"),
            "primary_sha": ("t0", "directory_raw_sha256", "f" * 64),
            "metadata_sha": ("t0", "metadata_raw_sha256", None),
            "directory_metadata_sha": ("t0", "directory_metadata_raw_sha256", None),
            "limit_basis": ("limit_20pct", "basis", None),
        }[damage]
        proofs[purpose][key] = value
        if purpose == "limit_20pct":
            role = "official_limit_20pct"
    report = f.report()
    original = next(item for item in report["originals"] if item["role"] == role)
    assert report["state"] == "found"
    assert not original["selector"].get("target_absent_from_complete_list")
    assert original["verification"] != "verified"
    assert any(gap["role"] == role for gap in report["evidence_gaps"])


@pytest.mark.parametrize(
    "field, expected",
    [
        ("observed_at", "fund_directory_official_after_publication"),
        ("received_at", "fund_directory_official_clock_mismatch"),
        ("requested_at", "fund_directory_official_clock_mismatch"),
    ],
)
def test_official_clocks_use_all_source_fractional_digits(tmp_path, field, expected):
    f = Fixture(tmp_path)
    proof = f.source["original"]["classification_evidence"]["t0"]
    stamp = proof["observed_at"] if field == "requested_at" else AVAILABLE.isoformat()
    proof[field] = stamp.replace("+00:00", "001+00:00")
    report = f.report()
    original = next(
        item for item in report["originals"] if item["role"] == "official_t0"
    )
    assert report["state"] == "found"
    assert original["record_binding"] == expected
    assert original["verification"] == "record_binding_unverified"


def test_derived_menu_proof_does_not_claim_a_separate_official_response(tmp_path):
    f = Fixture(tmp_path)
    proofs = f.source["original"]["classification_evidence"]
    proofs["t0"] = dict(
        proofs["primary"],
        basis=official._DERIVED_MENU,
        predicate_source_id="sse-t0",
        present=False,
    )
    report = f.report()
    original = next(
        item for item in report["originals"] if item["role"] == "official_t0"
    )
    assert report["state"] == "found"
    assert (
        original["record_binding"]
        == "fund_directory_official_derived_menu_not_supported"
    )
    assert original["verification"] != "verified"


def test_location_mode_never_opens_archives(tmp_path, monkeypatch):
    f = Fixture(tmp_path)

    def forbidden(*a, **kw):
        pytest.fail("location mode must not open archives")

    monkeypatch.setattr("builtins.open", forbidden)
    monkeypatch.setattr("os.open", forbidden)
    monkeypatch.setattr("pathlib.Path.open", forbidden)
    report = evidence_report(f.lookup(verify=False))
    assert not report["evidence_gaps"]
    assert len(report["originals"]) == 4
    assert {r["verification"] for r in report["originals"]} == {"not_checked"}


@pytest.mark.parametrize("roots", ["none", "official"])
def test_admission_gaps_keep_published_fact_and_each_role(tmp_path, roots):
    f = Fixture(tmp_path)
    report = f.report(roots=[] if roots == "none" else [f.official])
    assert (
        report["state"] == "found"
        and report["directory_row"] == f.lookup(verify=False)["directory_row"]
    )
    assert report["evidence_gaps"]
    assert report["originals"][-1]["record_binding"] == "locator_not_admitted"
    if roots == "official":
        assert [r["verification"] for r in report["originals"][:3]] == ["verified"] * 3


@pytest.mark.parametrize(
    "damage",
    [
        "neighbor",
        "name",
        "offset",
        "market",
        "peer",
        "wire",
        "late",
        "nanosecond",
        "duplicate",
        "digest",
        "clock",
        "projection",
    ],
)
def test_getcode_binding_rejects_authentic_neighbor_and_receipt_drift(tmp_path, damage):
    f = Fixture(tmp_path)
    if damage == "neighbor":
        f.source["row_locator"] = "a" * 64 + ":/List/0"
    elif damage == "name":
        f.capture["source_projection"]["List"][1]["Name"] = "错名"
    elif damage == "offset":
        f.capture["start"] += 1000
    elif damage == "market":
        f.capture["market"] = 0
    elif damage == "peer":
        f.capture["peer"] = "another-synthetic-peer"
    elif damage == "wire":
        wire = bytearray(b64decode(f.capture["response_wire"]))
        wire[21] ^= 1
        f.capture["response_wire"] = b64encode(wire).decode()
    elif damage in {"late", "nanosecond"}:
        f.capture["received_at"] = (
            AVAILABLE.isoformat()
            if damage == "late"
            else "2044-05-06T01:02:03.456789001Z"
        )
        f.source["directory_observed_at"] = AVAILABLE
        if damage == "late":
            f.capture["received_at"] = (AVAILABLE + TICK).isoformat()
            f.source["directory_observed_at"] = AVAILABLE + TICK
    elif damage == "duplicate":
        f.capture["source_projection"]["List"][0]["Code"] = f.code
    elif damage == "clock":
        f.source["directory_observed_at"] += TICK
    if damage != "digest":
        f.write_wire()
    if damage == "digest":
        f.raw_path.write_bytes(b"changed")
    if damage == "projection":
        f.source["directory_sha256"] = "b" * 64
    report = f.report()
    assert report["directory_row"]["name"] == f.row["name"]
    assert report["originals"][-1]["verification"] != "verified"
    assert report["evidence_gaps"]
    assert all(r["verification"] == "verified" for r in report["originals"][:3])


@pytest.mark.parametrize("exchange", ["SH", "SZ"])
@pytest.mark.parametrize(
    "damage",
    [
        "full_name",
        "type",
        "raw_category",
        "rule_absence",
        "rule_status",
        "wrong_role",
        "clock",
        "sha",
        "incomplete",
        "duplicate",
    ],
)
def test_official_fields_and_list_absence_are_independent(tmp_path, exchange, damage):
    f = Fixture(tmp_path, exchange)
    proofs = f.source["original"]["classification_evidence"]
    if damage in {"full_name", "type"}:
        key = (
            ("secNameFull" if f.market else "基金简称")
            if damage == "full_name"
            else ("fundType" if f.market else "基金类别")
        )
        f.documents["primary"][1][key] = "错误字段"
        f.write_official("primary")
    elif damage == "raw_category":
        f.source["raw_exchange_subtype"] = "错误类别"
    elif damage == "rule_absence":
        f.documents["t0"][0]["fundCode" if f.market else "基金代码"] = f.code
        f.write_official("t0")
    elif damage == "rule_status":
        f.row["limit_20pct_status"] = "yes"
    elif damage == "wrong_role":
        proofs["t0"]["source_url"] = proofs["primary"]["source_url"]
    elif damage == "clock":
        proofs["primary"]["observed_at"] = (OBSERVED + TICK).isoformat()
    elif damage == "sha":
        f.source["raw_sha256"] = "d" * 64
    elif damage == "duplicate":
        f.documents["primary"].append(f.documents["primary"][1])
        f.write_official("primary")
    elif f.market:
        doc = json.loads(sse(f.documents["primary"]))
        doc["pageHelp"]["total"] += 1
        f.write_official("primary", raw=json.dumps(doc).encode())
    else:
        f.write_official("primary", raw=b"PK truncated")
    report = f.report()
    assert (
        report["state"] == "found"
        and report["publication_id"] == "synthetic-publication"
    )
    assert report["evidence_gaps"]
    assert any(r["verification"] != "verified" for r in report["originals"][:3])
    assert report["originals"][-1]["verification"] == "verified"


@pytest.mark.parametrize(
    "damage", ["sheet", "target", "formula", "bomb", "xml_entity", "xml_utf16"]
)
def test_xlsx_is_bounded_and_correct_worksheet_only(tmp_path, damage):
    f = Fixture(tmp_path, "SZ")
    raw = xlsx(
        f.documents["primary"],
        "primary",
        **{
            "sheet": dict(sheet_name="另一工作表"),
            "target": dict(target="worksheets/sheet2.xml"),
            "formula": dict(formula=True),
        }.get(damage, {}),
    )
    if damage in {"bomb", "xml_entity", "xml_utf16"}:
        buf = BytesIO()
        with (
            ZipFile(BytesIO(raw)) as source,
            ZipFile(buf, "w", compression=ZIP_DEFLATED) as out,
        ):
            for name in source.namelist():
                value = source.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    if damage == "bomb":
                        value = b"x" * (8 * 1024**2 + 1)
                    else:
                        encoding = "utf-16-le" if damage == "xml_utf16" else "utf-8"
                        value = '<!DOCTYPE x [<!ENTITY y "z">]><x/>'.encode(encoding)
                out.writestr(name, value)
        raw = buf.getvalue()
    f.write_official("primary", raw=raw)
    report = f.report()
    assert report["originals"][0]["verification"] == "record_binding_unverified"
    assert report["evidence_gaps"]


def test_metadata_permissions_mapping_and_selection_faults_are_distinct(tmp_path):
    f = Fixture(tmp_path)
    f.metadata_error = psycopg.errors.InsufficientPrivilege("private raw message")
    fact = f.lookup()
    assert fact["directory_row"]["full_name"] == f.row["full_name"]
    assert fact["evidence_gaps"] == ["fund_directory_metadata_unavailable"]
    assert fact["evidence_diagnostics"] == [
        dict(exception_class="InsufficientPrivilege", sqlstate="42501")
    ]
    assert "private raw message" not in json.dumps(fact, default=str)
    assert f.rollbacks == 1 and f.depth == 0
    f.metadata_error = None
    f.bindings = []
    assert f.lookup()["evidence_gaps"] == ["fund_directory_binding_not_unique"]
    for error in (
        psycopg.errors.QueryCanceled(),
        psycopg.errors.InsufficientPrivilege(),
        ContractError("fund_relational_not_ready"),
    ):
        f.selection_error = error
        with pytest.raises(type(error)):
            f.lookup()

    class Unavailable(psycopg.errors.RaiseException):
        @property
        def diag(self):
            return SimpleNamespace(message_primary="tdx_etf_version_unavailable")

    f.selection_error = Unavailable()
    assert f.lookup() is None
    f.selection_error = psycopg.errors.RaiseException("another server failure")
    with pytest.raises(psycopg.errors.RaiseException):
        f.lookup()


@pytest.mark.parametrize("kind", ["missing", "symlink", "fifo", "directory", "budget"])
def test_archive_files_are_admitted_regular_and_bounded(tmp_path, kind):
    f = Fixture(tmp_path)
    path = f.paths["primary"]
    raw = path.read_bytes()
    path.unlink()
    if kind == "symlink":
        target = tmp_path / "outside.raw"
        target.write_bytes(raw)
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "budget":
        with path.open("wb") as stream:
            stream.truncate(4 * 1024**2 + 1)
    report = f.report(roots=[f.directory])
    assert report["state"] == "found" and report["evidence_gaps"]
    assert report["originals"][0]["verification"] != "verified"


def test_cli_codes_and_read_only_snapshot(tmp_path, monkeypatch, capsys):
    f = Fixture(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda: f)
    argv = [
        "--as-of",
        AVAILABLE.isoformat(),
        "--verify-originals",
        "--archive-root",
        str(f.root),
        "fund-directory",
        f.exchange,
        f.code,
        "--revision",
        VERSION,
    ]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "found"
    assert (
        f.queries[0][0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    argv[1] = (AVAILABLE - TICK).isoformat()
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == dict(state="not_available")
    argv[1], argv[4] = AVAILABLE.isoformat(), str(f.official)
    assert cli.main(argv) == 3
    result = json.loads(capsys.readouterr().out)
    assert [r["verification"] for r in result["originals"][:3]] == ["verified"] * 3
    assert result["evidence_gaps"]
    f.metadata_error = psycopg.errors.InsufficientPrivilege("private raw message")
    assert cli.main(argv) == 3
    assert json.loads(capsys.readouterr().out)["state"] == "found"


@pytest.mark.parametrize(
    "route", [["fund-directory", "BJ", "519990"], ["fund-directory", "SH", "bad-code"]]
)
def test_cli_argument_errors(route):
    with pytest.raises(SystemExit) as error:
        cli.parser().parse_args(["--as-of", AVAILABLE.isoformat(), *route])
    assert error.value.code == 2


@pytest.mark.parametrize("compressed,setup", [(False, False), (True, True)])
def test_wire_selectors_reference_actual_file_and_native_bytes(
    tmp_path, compressed, setup
):
    f = Fixture(tmp_path, compressed=compressed, setup=setup)
    result = f.report()["originals"][-1]
    assert result["verification"] == "verified"
    selector = result["selector"]
    raw = f.raw_path.read_bytes()
    start, end = selector["receipt_file_byte_range"]
    assert json.loads(raw[start:end]) == f.capture
    for key in ("request_wire", "response_wire"):
        start, end = selector[key]["file_byte_range"]
        assert b64decode(raw[start:end]) == b64decode(f.capture[key])
    wire = b64decode(f.capture["response_wire"])
    start, end = selector["response_frame_byte_range"]
    frame = wire[start:end]
    assert digest(frame) == selector["response_frame_sha256"]
    body = zlib.decompress(frame[16:]) if compressed else frame[16:]
    start, end = selector["decoded_body_byte_range"]
    native = body[start:end]
    assert native[:6].decode() == f.code
    assert native[8:16].split(b"\0")[0].decode("gbk") == f.row["name"]
    assert digest(native) == selector["native_record_sha256"]


def test_missing_roles_are_reported_without_aggregating_a_verified_row(tmp_path):
    f = Fixture(tmp_path)
    del f.source["original"]["classification_evidence"]["t0"]
    f.source["directory_material"] = None
    report = f.report()
    assert report["directory_row"]["turnaround_status"] == "no"
    assert {
        r["role"] for r in report["originals"] if r["verification"] == "verified"
    } == {"official_directory", "official_limit_20pct"}
    assert {gap["role"] for gap in report["evidence_gaps"]} == {
        "official_t0",
        "tdx_directory_response",
    }
    assert all(
        "turnaround_status" not in r["proves_fields"]
        for r in report["originals"]
        if r["verification"] == "verified"
    )
    f.source["original"]["classification_evidence"] = []
    assert len(f.lookup()["evidence_gaps"]) == 4


@pytest.mark.parametrize(
    "damage",
    [
        "duplicate_receipt",
        "duplicate_key",
        "native_name",
        "material",
        "job",
        "sha_missing",
    ],
)
def test_wire_archive_and_persisted_mapping_failures_keep_official_evidence(
    tmp_path, damage
):
    f = Fixture(tmp_path, compressed=False, setup=False)
    if damage == "duplicate_receipt":
        raw = json.dumps([f.capture, f.capture], ensure_ascii=False).encode()
        f.raw_path.write_bytes(raw)
        f.provenance["raw_sha256"] = digest(raw)
    elif damage == "duplicate_key":
        raw = f.raw_path.read_bytes().replace(
            b'"operation": "GetCode"', b'"operation": "GetCode", "operation": "GetCode"'
        )
        f.raw_path.write_bytes(raw)
        f.provenance["raw_sha256"] = digest(raw)
    elif damage == "native_name":
        wire = bytearray(b64decode(f.capture["response_wire"]))
        wire[16 + 31 + 8 : 16 + 31 + 16] = "异名".encode("gbk").ljust(8, b"\0")
        f.capture["response_wire"] = b64encode(wire).decode()
        f.write_wire()
    elif damage == "material":
        f.source["directory_material"] = "b" * 64
    elif damage == "job":
        f.provenance["job_url"] += "-wrong"
    else:
        del f.provenance["raw_sha256"]
    report = f.report()
    assert report["evidence_gaps"]
    assert [r["verification"] for r in report["originals"][:3]] == ["verified"] * 3
    assert not any(
        r["verification"] == "verified" and r["role"] == "tdx_directory_response"
        for r in report["originals"]
    )


def test_restoration_keeps_first_publication_time_and_latest_decision(tmp_path):
    f = Fixture(tmp_path)
    later = AVAILABLE + timedelta(days=2)
    f.publication.update(
        identity="synthetic-restore",
        decision="restore",
        decision_at=later,
        usable_at=later,
    )
    report = f.report(cutoff=later)
    assert report["available_at"] == AVAILABLE
    assert report["publication"]["decision"] == "restore"
    assert report["publication_id"] == "synthetic-restore"
    assert not report["evidence_gaps"]


def test_supplementary_failure_after_publication_keeps_selected_metadata(tmp_path):
    f = Fixture(tmp_path)
    f.metadata_error_at = "fund_member_evidence"
    f.metadata_error = psycopg.errors.UndefinedTable("private exception message")
    fact = f.lookup()
    assert fact["publication_id"] == "synthetic-publication"
    assert fact["snapshot_summary"]["digest_basis"] == "canonical_directory_content"
    assert fact["evidence_diagnostics"] == [
        dict(exception_class="UndefinedTable", sqlstate="42P01")
    ]
    assert f.depth == 0 and f.rollbacks == 1


def test_official_nanosecond_clock_is_not_truncated_at_publication(tmp_path):
    f = Fixture(tmp_path)
    f.source["source_observed_at"] = AVAILABLE
    f.source["original"]["classification_evidence"]["primary"]["observed_at"] = (
        "2044-05-06T01:02:03.456789001Z"
    )
    report = f.report()
    assert (
        report["originals"][0]["record_binding"]
        == "fund_directory_official_after_publication"
    )
    assert report["originals"][-1]["verification"] == "verified"
