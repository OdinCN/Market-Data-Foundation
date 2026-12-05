"""Synthetic public selector and retained official JSON contract; no live I/O."""

import copy
import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest

from market_data_foundation.canonical.model import ContractError, digest
from market_data_foundation.historical import lineage_index_directory as lineage
from market_data_foundation.historical.record_lineage import evidence_report
from scripts import mdf_record_lineage as cli

SCHEMA = "mdf_p3_canonical_kernel_r1_index_fixture"
CODE, ID = "009999", "series:sse:009999"
VERSION, NEWER = "directory-fixed", "directory-newer"
AVAILABLE = datetime(2042, 6, 9, 1, 2, 3, 123456, UTC)
OBSERVED = AVAILABLE - timedelta(minutes=1)
TICK = timedelta(microseconds=1)
CSI = "https://www.csindex.com.cn/csindex-home/index-list/query-index-item"
SSE = (
    "https://query.sse.com.cn/commonSoaQuery.do?sqlId=DB_SZZSLB_ZSLB&isPagination=false"
)


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("directory lineage must remain offline")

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
            "index-directory",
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

    def execute(self, query, params=None, **options):
        text = query if isinstance(query, str) else query.as_string()
        self.conn.queries.append((text, params))
        if "pg_catalog.pg_rewrite" in text:
            rows = [dict(canonical_schema=SCHEMA)]
        elif "index_relational_state WHERE singleton" in text:
            rows = [dict(revision=1)]
        elif "index_eligible_snapshots" in text:
            assert "definition_identity='mdf.market.tdx.index.roster'" in text
            assert "ORDER BY e.available_at DESC" in text
            if self.conn.selection_error:
                raise self.conn.selection_error
            rows = [
                dict(version_identity=v, available_at=at)
                for v, at in self.conn.versions.items()
                if at <= params["cutoff"] and params["snapshot"] in (None, v)
            ]
            rows.sort(
                key=lambda r: (r["available_at"], r["version_identity"]), reverse=True
            )
            rows = rows[:1]
        elif "index_primary" in text:
            assert "official_code=%(code)s" in text
            assert "official_id=%(official_id)s" in text
            assert "index_code_identity" not in text
            rows = [
                copy.deepcopy(r)
                for r in self.conn.members[params["version"]]
                if r["official_code"] == params["code"]
                and params["official_id"] in (None, r["official_id"])
            ][:2]
        else:
            assert self.conn.savepoints >= 2
            if self.conn.metadata_error:
                raise self.conn.metadata_error
            assert params["version"] == VERSION
            if "index_snapshot" in text:
                rows = [
                    dict(
                        run_identity="synthetic-run",
                        frozen_at=OBSERVED,
                        content_sha256="a" * 64,
                        batch_received_at=OBSERVED,
                        artifact_ref="synthetic-retained-directory",
                    )
                ]
            elif "index_publication" in text:
                rows = [
                    dict(
                        identity="synthetic-publication",
                        decision="publish",
                        decision_at=AVAILABLE,
                        usable_at=AVAILABLE,
                        effective_at=None,
                    )
                ]
            elif "index_source_record" in text:
                assert params["official_id"] == ID
                rows = copy.deepcopy(self.conn.sources)
            elif "index_acquisition_request" in text:
                assert "record->>'http_status'='200'" in text
                rows = copy.deepcopy(self.conn.requests)
            else:
                raise AssertionError(text)
        self.rows = rows
        return self

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, row, sources=(), requests=()):
        self.members = {VERSION: [row], NEWER: [dict(row, official_name="较新样本")]}
        self.versions = {VERSION: AVAILABLE, NEWER: AVAILABLE + timedelta(days=1)}
        self.sources, self.requests = list(sources), list(requests)
        self.queries, self.savepoints = [], 0
        self.metadata_error = self.selection_error = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def transaction(self):
        self.savepoints += 1
        return nullcontext()

    def cursor(self, **options):
        return Cursor(self)

    def execute(self, text, params=None):
        self.queries.append((text, params))
        assert text.startswith(("SET TRANSACTION", "SELECT to_reg"))
        return self

    def fetchone(self):
        return ("installed",)


def fixture(tmp_path, *, total=True):
    kind = "全收益" if total else "价格"
    field = "tIndexCode" if total else "indexCode"
    short, full = (
        ("tIndexName", "tIndexFullName") if total else ("indexName", "indexFullName")
    )
    row = dict(
        official_id=ID,
        official_code=CODE,
        official_name="合成基金指数",
        series="sse",
        index_category="基金指数",
        return_type=kind,
        source_url=SSE,
        source_observed_at=OBSERVED,
    )
    documents = [
        dict(
            data=[
                dict(indexCode=CODE, indexSeries="上证系列指数", indexName="合成基金")
            ]
        ),
        dict(
            result=[
                dict(
                    indexCode=CODE, indexName="同码价格项", indexFullName="同码价格项"
                ),
                {
                    field: CODE,
                    short: "合成基金",
                    full: row["official_name"],
                    "indicsSeqDesc": "基金指数",
                },
            ]
        ),
    ]
    paths, receipts, requests = [], [], []
    for n, (url, doc, locator, fields) in enumerate(
        zip(
            (CSI, SSE),
            documents,
            ("data[0]", f"result[1].{field}"),
            (
                dict(short_name="合成基金", series_label="上证系列指数"),
                dict(
                    short_name="合成基金",
                    full_name=row["official_name"],
                    return_type=kind,
                    category="基金指数",
                ),
            ),
            strict=True,
        )
    ):
        path = tmp_path / f"source-{n}.raw"
        raw = json.dumps(doc, ensure_ascii=False).encode()
        path.write_bytes(raw)
        paths.append(path)
        receipts.append(
            dict(
                path=str(path),
                sha256=digest(raw),
                source_url=url,
                locator=locator,
                observed_at=OBSERVED.isoformat(),
                fields=fields,
            )
        )
        requests.append(
            dict(
                source_url=url,
                raw_sha256=digest(raw),
                received_at=OBSERVED,
                artifact_ref=str(path),
            )
        )
    source = dict(
        source_kind="evidence_records",
        source_ordinal=1,
        source_official_id=None,
        series="sse",
        source_code=CODE,
        source_name=row["official_name"],
        source_category="基金指数",
        source_url=SSE,
        reported_sha256="b" * 64,
        row_locator="records[17]",
        received_at=None,
        source_observed_at=OBSERVED,
        record=dict(
            series="sse",
            code=CODE,
            name=row["official_name"],
            return_type=kind,
            category="基金指数",
            source_url=SSE,
            row_locator="records[17]",
            raw_sha256="b" * 64,
            observed_at=OBSERVED.isoformat(),
            evidence=receipts,
        ),
    )
    conn = Connection(row, [source], requests)
    return conn, paths


def lookup(conn, tmp_path, **options):
    parsed = args(**options)
    parsed.archive_root = [tmp_path]
    return lineage.lookup(conn, parsed)


@pytest.mark.parametrize("total", [False, True])
def test_pinned_public_row_and_exact_return_branch(tmp_path, total):
    conn, paths = fixture(tmp_path, total=total)
    fact = lookup(conn, tmp_path, cutoff=AVAILABLE + timedelta(days=2))
    assert fact["revision"] == VERSION
    assert fact["directory_row"]["return_type"] == ("全收益" if total else "价格")
    assert fact["publication_id"] == "synthetic-publication"
    assert fact["evidence_gaps"] == []
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert [r["verification"] for r in report["originals"]] == ["verified"] * 2
    assert all(r["record_binding"] == "matched" for r in report["originals"])
    selected = report["originals"][1]["selector"]
    assert selected["json_pointer"] == "/result/1"
    assert selected["code_field"] == ("tIndexCode" if total else "indexCode")
    assert selected["provenance_row_locator"] == "records[17]"
    assert report["originals"][0]["sha256"] == digest(paths[0].read_bytes())
    assert lookup(conn, tmp_path, cutoff=AVAILABLE - TICK) is None


def test_code_and_official_identity_remain_exact(tmp_path):
    conn, _ = fixture(tmp_path)
    conn.members[VERSION].append(
        dict(conn.members[VERSION][0], official_id="series:csi:009999")
    )
    with pytest.raises(ContractError, match="code_ambiguous"):
        lookup(conn, tmp_path)
    parsed = args("--official-id", ID)
    parsed.archive_root = [tmp_path]
    assert lineage.lookup(conn, parsed)["key"]["official_id"] == ID
    parsed.code = "009998"  # An alias never substitutes for the primary code.
    assert lineage.lookup(conn, parsed) is None
    parsed.code, parsed.official_id = CODE, "series:sse:009998"
    assert lineage.lookup(conn, parsed) is None
    with pytest.raises(SystemExit):
        args("--official-id", "index:1:009999")
    parsed = args("--schema", SCHEMA + "_other")
    with pytest.raises(ContractError, match="product_binding_mismatch"):
        lineage.lookup(conn, parsed)


def test_default_selection_does_not_fall_back_or_use_newer_evidence(tmp_path):
    conn, _ = fixture(tmp_path)
    parsed = args()
    parsed.revision = None
    parsed.archive_root = [tmp_path]
    assert lineage.lookup(conn, parsed)["revision"] == VERSION
    parsed.as_of += timedelta(days=2)
    conn.members[NEWER] = []
    assert lineage.lookup(conn, parsed) is None


@pytest.mark.parametrize(
    "damage",
    [
        "row",
        "branch",
        "code",
        "series",
        "source",
        "digest",
        "incomplete",
        "locator",
        "identity",
        "name",
        "fields",
        "category",
    ],
)
def test_digest_is_insufficient_and_business_fact_survives(tmp_path, damage):
    conn, paths = fixture(tmp_path)
    receipts = conn.sources[0]["record"]["evidence"]
    if damage == "row":
        receipts[1]["locator"] = "result[0].tIndexCode"
    elif damage == "branch":
        receipts[1]["locator"] = "result[0].indexCode"
        doc = json.loads(paths[1].read_bytes())
        doc["result"][0].update(
            indexName="合成基金", indexFullName="合成基金指数", indicsSeqDesc="基金指数"
        )
        raw = json.dumps(doc).encode()
        paths[1].write_bytes(raw)
        receipts[1]["sha256"] = conn.requests[1]["raw_sha256"] = digest(raw)
    elif damage in {"code", "series"}:
        doc = json.loads(paths[0].read_bytes())
        doc["data"][0]["indexCode" if damage == "code" else "indexSeries"] = "wrong"
        raw = json.dumps(doc).encode()
        paths[0].write_bytes(raw)
        receipts[0]["sha256"] = conn.requests[0]["raw_sha256"] = digest(raw)
    elif damage == "source":
        receipts[1]["source_url"] = "https://unrelated.invalid/commonSoaQuery.do"
    elif damage == "digest":
        paths[1].write_bytes(b"modified")
    elif damage == "locator":
        receipts[0]["locator"] = "data[0].indexCode"
    elif damage == "identity":
        conn.sources[0]["source_official_id"] = "series:csi:009999"
    elif damage == "name":
        receipts[1]["fields"]["full_name"] = "另一指数"
    elif damage == "fields":
        receipts[1]["fields"] = []
    elif damage == "category":
        receipts[1]["fields"]["category"] = "另一类别"
    else:
        paths[1].write_bytes(b'{"result":[')
        receipts[1]["sha256"] = conn.requests[1]["raw_sha256"] = digest(
            paths[1].read_bytes()
        )
    fact = lookup(conn, tmp_path)
    assert fact["directory_row"]["official_name"] == "合成基金指数"
    assert fact["revision"] == VERSION
    assert fact["evidence_gaps"]
    if damage == "branch":
        assert "index_directory_original_return_type_mismatch" in fact["evidence_gaps"]
    report = evidence_report(fact, verify=True, local_roots=[tmp_path])
    assert any(r["verification"] != "verified" for r in report["originals"])


def test_locator_mode_opens_zero_files_and_rejected_roots_keep_facts(
    tmp_path, monkeypatch
):
    conn, paths = fixture(tmp_path)
    with monkeypatch.context() as patch:

        def forbidden(*a, **kw):
            pytest.fail("locator mode opened an archive")

        patch.setattr("builtins.open", forbidden)
        patch.setattr("os.open", forbidden)
        patch.setattr("pathlib.Path.open", forbidden)
        fact = lookup(conn, tmp_path, verify=False)
        report = evidence_report(fact)
    assert len(report["originals"]) == 2
    assert all(r["verification"] == "not_checked" for r in report["originals"])
    assert not fact["evidence_gaps"]
    rejected = lineage.lookup(conn, args())
    assert rejected["directory_row"] == fact["directory_row"]
    assert "locator_not_admitted" in rejected["evidence_gaps"]
    paths[1].unlink()
    missing = lookup(conn, tmp_path)
    assert "original_unavailable" in missing["evidence_gaps"]


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "budget"])
def test_ordinary_bounded_files_are_required(tmp_path, kind):
    conn, paths = fixture(tmp_path)
    raw = paths[1].read_bytes()
    paths[1].unlink()
    if kind == "symlink":
        root = tmp_path / "allowed"
        root.mkdir()
        target = tmp_path / "outside.raw"
        target.write_bytes(raw)
        paths[1] = root / "escape.raw"
        paths[1].symlink_to(target)
    else:
        root = tmp_path
        if kind == "fifo":
            os.mkfifo(paths[1])
        elif kind == "directory":
            paths[1].mkdir()
        else:
            with paths[1].open("wb") as stream:
                stream.truncate(32 * 1024**2 + 1)
    conn.sources[0]["record"]["evidence"][1]["path"] = str(paths[1])
    conn.requests[1]["artifact_ref"] = str(paths[1])
    fact = lookup(conn, root)
    assert fact["directory_row"]["official_id"] == ID
    expected = {"symlink": "locator_not_admitted", "budget": "original_budget_exceeded"}
    assert expected.get(kind, "original_regular_file_required") in fact["evidence_gaps"]


def test_path_fallback_requires_exact_provenance_clock(tmp_path):
    conn, paths = fixture(tmp_path)
    receipt = conn.sources[0]["record"]["evidence"][0]
    receipt.pop("path")
    fact = lookup(conn, tmp_path)
    assert fact["originals"][0]["locator"] == str(paths[0])
    assert not fact["evidence_gaps"]
    conn.requests[0]["received_at"] += TICK
    fact = lookup(conn, tmp_path)
    assert "index_directory_original_path_missing" in fact["evidence_gaps"]
    receipt["path"] = str(paths[0])
    conn.requests[0]["received_at"] -= TICK
    conn.requests[0]["artifact_ref"] = str(tmp_path / "another.raw")
    assert (
        "index_directory_original_provenance_mismatch"
        in lookup(conn, tmp_path)["evidence_gaps"]
    )


def test_explicit_path_does_not_override_conflicting_request_clock(tmp_path):
    conn, paths = fixture(tmp_path)
    conn.requests[0]["received_at"] += TICK
    fact = lookup(conn, tmp_path)
    assert fact["directory_row"]["official_id"] == ID
    assert fact["originals"][0]["locator"] == str(paths[0])
    assert fact["originals"][0]["record_binding"] == (
        "index_directory_original_clock_mismatch"
    )
    assert "index_directory_original_clock_mismatch" in fact["evidence_gaps"]


def test_optional_metadata_failure_and_selection_faults_stay_distinct(tmp_path):
    conn, _ = fixture(tmp_path)
    conn.metadata_error = psycopg.errors.InsufficientPrivilege("private message")
    fact = lookup(conn, tmp_path)
    assert fact["directory_row"]["official_id"] == ID
    assert fact["evidence_gaps"] == ["index_directory_metadata_unavailable"]
    assert fact["evidence_diagnostics"] == [
        dict(exception_class="InsufficientPrivilege", sqlstate="42501")
    ]
    assert "private message" not in json.dumps(fact, default=str)
    conn.selection_error = psycopg.errors.QueryCanceled("private message")
    with pytest.raises(psycopg.errors.QueryCanceled):
        lookup(conn, tmp_path)
    conn.selection_error = ContractError("index_relational_not_ready")
    with pytest.raises(ContractError, match="index_relational_not_ready"):
        lookup(conn, tmp_path)

    class DeclaredUnavailable(psycopg.errors.RaiseException):
        @property
        def diag(self):
            return SimpleNamespace(
                message_primary="tdx_index_directory_snapshot_unavailable"
            )

    conn.selection_error = DeclaredUnavailable()
    assert lookup(conn, tmp_path) is None


def test_cli_exit_codes_and_read_only_transaction(tmp_path, monkeypatch, capsys):
    conn, _ = fixture(tmp_path)
    monkeypatch.setattr(cli, "connect", lambda: conn)
    argv = [
        "--as-of",
        AVAILABLE.isoformat(),
        "--verify-originals",
        "--archive-root",
        str(tmp_path),
        "index-directory",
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
    argv[1] = AVAILABLE.isoformat()
    argv[4] = str(tmp_path / "unadmitted")
    assert cli.main(argv) == 3
    assert json.loads(capsys.readouterr().out)["directory_row"]["official_id"] == ID
    conn.metadata_error = psycopg.errors.UndefinedTable("private message")
    assert cli.main(argv) == 3
    assert (
        json.loads(capsys.readouterr().out)["evidence_diagnostics"][0]["sqlstate"]
        == "42P01"
    )
