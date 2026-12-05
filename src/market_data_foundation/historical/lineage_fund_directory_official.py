"""Bind official fund fields and independent trading-rule list membership.

Only retained HTTP payloads are read. A primary row never establishes absence
from a trading-rule list, and a matching payload digest never proves a row.
"""

import re
import zlib
from datetime import date, datetime
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import (
    ContractError,
    digest,
    instant,
    require,
)
from market_data_foundation.historical.lineage_market_fund import _json
from market_data_foundation.historical.lineage_stock_weekly_wire import exact_time
from market_data_foundation.historical.record_lineage import bounded_archive_bytes
from market_data_foundation.historical.tdx_p0_roster import xlsx_rows

_BUDGET = 4 * 1024**2
_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_SHEET = "xl/worksheets/sheet1.xml"
_SHA = re.compile(r"[0-9a-f]{64}")
_COMPLEMENT = "COMPLETE_OFFICIAL_CODE_LIST_AND_DIRECTORY_COMPLEMENT"
_DERIVED_MENU = "QUALIFIED_OFFICIAL_MENU_PREDICATE_ON_COMPLETE_RAW_DIRECTORY"
_ROLES = {
    "primary": (
        "official_directory",
        ["full_name", "fund_type", "raw_exchange_type", "raw_exchange_subtype"],
    ),
    "limit_20pct": ("official_limit_20pct", ["limit_20pct", "limit_20pct_status"]),
    "t0": ("official_t0", ["turnaround_status"]),
}
_SHEETS = {
    "primary": "基金列表",
    "limit_20pct": "20%涨跌幅限制基金列表",
    "t0": "日内回转交易基金列表",
}


def _clock(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    instant(value)
    return value


def _url(proof, exchange, purpose):
    url = urlsplit(proof["source_url"])
    query = parse_qs(url.query, keep_blank_values=True)
    require(
        url.scheme == "https"
        and not url.fragment
        and not url.username
        and not url.password,
        "fund_directory_official_source_identity",
    )
    if exchange == "SH":
        expected = dict(
            sqlId=["FUND_LIST"],
            isPagination=["true"],
            **{
                "pageHelp.pageSize": ["2000"],
                "pageHelp.pageNo": ["1"],
                "pageHelp.beginPage": ["1"],
                "pageHelp.endPage": ["1"],
                "pageHelp.cacheSize": ["1"],
            },
        )
        if purpose == "limit_20pct":
            expected.update(
                fundType=[""],
                subClass=["09,15,31"],
                etfApType=[""],
                order=["fundType|asc,subClass|asc,fundCode|asc"],
            )
        elif purpose == "t0":
            expected["swingTrade"] = ["是"]
        expected_host, expected_path = "query.sse.com.cn", "/commonSoaQuery.do"
        identity = {"primary": "sse-full", "limit_20pct": "sse-20", "t0": "sse-t0"}[
            purpose
        ]
    else:
        random = query.pop("random", [])
        require(
            not random
            or len(random) == 1
            and re.fullmatch(r"0\.[0-9]{1,20}", random[0]),
            "fund_directory_official_source_identity",
        )
        expected = dict(
            SHOWTYPE=["xlsx"],
            CATALOGID=["1000_lf" if purpose == "t0" else "1105"],
            TABKEY=[{"primary": "tab1", "limit_20pct": "tab2", "t0": "tab3"}[purpose]],
        )
        expected_host = "fund.szse.cn" if purpose == "t0" else "www.szse.cn"
        expected_path = "/api/report/ShowReport"
        identity = {
            "primary": "szse-directory",
            "limit_20pct": "szse-20",
            "t0": "szse-t0",
        }[purpose]
    require(
        (url.netloc, url.path) == (expected_host, expected_path)
        and query == expected
        and proof["source_id"] == identity,
        "fund_directory_official_source_identity",
    )


def _xml(raw):
    text = raw.decode("utf-8-sig")
    upper = text.upper()
    require(
        "\0" not in text and "<!DOCTYPE" not in upper and "<!ENTITY" not in upper,
        "fund_directory_xlsx_declaration",
    )
    return ET.fromstring(text)


def _xlsx(raw, purpose):
    # Bound decompression before handing values to the existing public reader.
    with ZipFile(BytesIO(raw)) as archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        require(
            len(names) <= 64 and len(set(names)) == len(names),
            "fund_directory_xlsx_entries",
        )
        require(
            sum(i.file_size for i in infos) <= 16 * 1024**2,
            "fund_directory_xlsx_budget",
        )
        for info in infos:
            require(
                0 <= info.file_size <= 8 * 1024**2
                and not info.flag_bits & 1
                and info.compress_type in (ZIP_STORED, ZIP_DEFLATED)
                and not info.filename.startswith(("/", "\\"))
                and "\\" not in info.filename
                and ".." not in info.filename.split("/")
                and "vba" not in info.filename.lower(),
                "fund_directory_xlsx_member_invalid",
            )

        def read(name):
            with archive.open(name) as stream:
                value = stream.read(8 * 1024**2 + 1)
            require(len(value) <= 8 * 1024**2, "fund_directory_xlsx_budget")
            return value

        content_types = read("[Content_Types].xml")
        _xml(content_types)
        require(
            b"macroEnabled" not in content_types, "fund_directory_xlsx_active_content"
        )
        for name in names:
            if name.endswith(".rels"):
                require(
                    all(
                        r.get("TargetMode", "Internal") == "Internal"
                        for r in _xml(read(name))
                    ),
                    "fund_directory_xlsx_external_reference",
                )
        sheets = _xml(read("xl/workbook.xml")).findall("s:sheets/s:sheet", _NS)
        require(
            len(sheets) == 1 and sheets[0].get("name") == _SHEETS[purpose],
            "fund_directory_xlsx_sheet_identity",
        )
        rid = sheets[0].get(
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        )
        targets = [
            r.get("Target")
            for r in _xml(read("xl/_rels/workbook.xml.rels"))
            if r.get("Id") == rid
        ]
        require(
            targets == ["worksheets/sheet1.xml"], "fund_directory_xlsx_sheet_target"
        )
        strings = (
            [
                "".join(node.itertext())
                for node in _xml(read("xl/sharedStrings.xml")).findall("s:si", _NS)
            ]
            if "xl/sharedStrings.xml" in names
            else []
        )
        native_rows = _xml(read(_SHEET)).findall("s:sheetData/s:row", _NS)
        require(1 <= len(native_rows) <= 10001, "fund_directory_xlsx_row_budget")
        headers = {}
        for number, native in enumerate(native_rows, 1):
            require(native.get("r") == str(number), "fund_directory_xlsx_row_identity")
            columns = set()
            for cell in native:
                match = re.fullmatch(r"([A-Z]{1,2})([0-9]+)", cell.get("r", ""))
                require(
                    match and int(match[2]) == number and match[1] not in columns,
                    "fund_directory_xlsx_cell_identity",
                )
                columns.add(match[1])
                require(
                    cell.find("s:f", _NS) is None
                    and cell.get("t", "n") in {"s", "inlineStr", "n", "str"},
                    "fund_directory_xlsx_cell_type",
                )
                kind = cell.get("t", "n")
                value = cell.findtext("s:v", default="", namespaces=_NS)
                if kind == "s":
                    require(
                        value.isascii()
                        and value.isdigit()
                        and int(value) < len(strings),
                        "fund_directory_xlsx_string_index",
                    )
                    value = strings[int(value)]
                elif kind == "inlineStr":
                    inline = cell.find("s:is", _NS)
                    require(inline is not None, "fund_directory_xlsx_inline_string")
                    value = "".join(inline.itertext())
                if number == 1:
                    headers[match[1]] = value.strip()
            if number > 1:
                require(columns <= set(headers), "fund_directory_xlsx_unknown_column")
        require(
            all(headers.values()) and len(set(headers.values())) == len(headers),
            "fund_directory_xlsx_header_duplicate",
        )
        required = {"基金代码", "基金简称", "基金类别", "投资类别"}
        if purpose == "limit_20pct":
            required.add("涨跌幅限制")
        elif purpose == "t0":
            required.add("上市日期")
        require(set(headers.values()) >= required, "fund_directory_xlsx_columns")
    rows = xlsx_rows(raw)
    # The shared reader reads only sheet1 and its strings. Row numbers above
    # are contiguous, so its zero-based data index maps to native row index+2.
    return [
        {header: row.get(header, "") for header in headers.values()} for row in rows
    ], {header: column for column, header in headers.items()}


def _rows(raw, exchange, purpose):
    if exchange == "SZ":
        rows, columns = _xlsx(raw, purpose)
        return rows, "基金代码", columns
    doc = _json(raw)
    require(
        doc["sqlId"] == "FUND_LIST"
        and not doc.get("actionErrors")
        and not doc.get("fieldErrors"),
        "fund_directory_official_document_identity",
    )
    rows, page = doc["result"], doc["pageHelp"]
    require(
        type(rows) is list
        and type(page["total"]) is int
        and 0 <= page["total"] <= 2000
        and page["pageNo"] == 1
        and page["pageSize"] == 2000
        and page["pageCount"] == (1 if page["total"] else 0)
        and len(rows) == page["total"]
        and page["data"] == rows,
        "fund_directory_official_list_incomplete",
    )
    require(
        all(
            type(r) is dict
            and all(
                type(r.get(k)) is str
                for k in (
                    "fundCode",
                    "fundType",
                    "subClass",
                    "etfApType",
                    "fundAbbr",
                    "secNameFull",
                )
            )
            for r in rows
        ),
        "fund_directory_official_row_fields",
    )
    return rows, "fundCode", None


def _primary(row, source, native):
    if row["exchange"] == "SH":
        kind, subtype = native["fundType"], native["subClass"]
        fund_type = None
        if kind == "00" and subtype in {
            "01",
            "02",
            "03",
            "04",
            "05",
            "06",
            "07",
            "08",
            "09",
            "31",
            "32",
            "33",
            "34",
            "35",
            "36",
            "37",
            "38",
        }:
            fund_type = "交易型货币基金" if subtype in {"05", "07"} else "ETF"
        elif kind == "10" and subtype in {"11", "12", "13", "14", "15"}:
            fund_type = "分级LOF" if subtype in {"12", "13"} else "LOF"
        else:
            fund_type = {
                "30": "实时申赎货币基金",
                "40": "封闭式基金",
                "50": "公募REITs",
            }.get(kind)
        full = native["secNameFull"] or native["fundAbbr"]
        fields = {
            k: native[k]
            for k in (
                "fundCode",
                "secNameFull",
                "fundAbbr",
                "fundType",
                "subClass",
                "etfApType",
            )
        }
    else:
        kind, subtype = native["基金类别"], native["投资类别"]
        full, fund_type = native["基金简称"], kind
        fields = {
            k: native[k] for k in ("基金代码", "基金简称", "基金类别", "投资类别")
        }
    require(
        bool(full)
        and full == row["full_name"]
        and fund_type is not None
        and fund_type == row["fund_type"]
        and (kind, subtype)
        == (source["raw_exchange_type"], source["raw_exchange_subtype"]),
        "fund_directory_official_primary_fields_mismatch",
    )
    return fields


def _bind(raw, fact, source, proof, purpose):
    row = fact["directory_row"]
    rows, code_field, columns = _rows(raw, row["exchange"], purpose)
    codes = [r[code_field] for r in rows]
    require(
        all(type(c) is str and re.fullmatch(r"[0-9]{6}", c) for c in codes)
        and len(codes) == len(set(codes)),
        "fund_directory_official_code_ambiguous",
    )
    matches = [i for i, code in enumerate(codes) if code == row["instrument"]]
    if purpose == "primary":
        require(len(matches) == 1, "fund_directory_official_member_missing")
        fields = _primary(row, source, rows[matches[0]])
    else:
        present = bool(matches)
        require(
            type(proof["present"]) is bool and proof["present"] == present,
            "fund_directory_official_membership_mismatch",
        )
        status = row.get(
            "limit_20pct_status" if purpose == "limit_20pct" else "turnaround_status"
        )
        asserted = {
            "yes": True,
            "eligible": True,
            "no": False,
            "ineligible": False,
        }.get(status)
        require(
            asserted is None or asserted == present,
            "fund_directory_official_rule_mismatch",
        )
        if purpose == "limit_20pct" and row.get("limit_20pct") is not None:
            require(
                type(row["limit_20pct"]) is bool and row["limit_20pct"] == present,
                "fund_directory_official_rule_mismatch",
            )
        fields = {code_field: row["instrument"]} if present else {}
    selector = dict(
        code_field=code_field,
        fields=fields,
        present=bool(matches),
        list_rows=len(rows),
        target_absent_from_complete_list=not matches,
    )
    if row["exchange"] == "SH":
        selector["json_pointer"] = f"/result/{matches[0]}" if matches else "/result"
    else:
        selector.update(
            worksheet=_SHEET,
            worksheet_name=_SHEETS[purpose],
            worksheet_row=matches[0] + 2 if matches else None,
            field_cells={field: f"{columns[field]}{matches[0] + 2}" for field in fields}
            if matches
            else {},
            code_column=columns[code_field],
        )
    return selector


def _negative_scope(exchange, purpose, proof, observed, primary_sha):
    require(primary_sha is not None, "fund_directory_official_primary_unverified")
    result = {"primary_directory_sha256": primary_sha}
    if purpose == "limit_20pct" or exchange == "SZ":
        require(
            proof.get("basis") == _COMPLEMENT,
            "fund_directory_official_completeness_missing",
        )
    if exchange == "SZ":
        result["completeness_scope"] = "published_completeness_evidence"
        if purpose == "t0":
            business_day = date.fromisoformat(proof.get("business_date") or "")
            require(
                proof.get("complete") is True
                and proof["business_date"] == business_day.isoformat()
                and business_day
                <= observed.astimezone(ZoneInfo("Asia/Shanghai")).date()
                and proof.get("directory_raw_sha256") == primary_sha
                and all(
                    _SHA.fullmatch(str(proof.get(key, "")))
                    for key in ("metadata_raw_sha256", "directory_metadata_raw_sha256")
                ),
                "fund_directory_official_completeness_mismatch",
            )
            result.update(
                business_date=proof["business_date"],
                metadata_raw_sha256=proof["metadata_raw_sha256"],
                directory_metadata_raw_sha256=proof["directory_metadata_raw_sha256"],
            )
    else:
        result["completeness_scope"] = "verified_provider_pagination"
    return result


def official_originals(fact, source, *, roots=(), verify=False):
    proofs = (source.get("original") or {}).get("classification_evidence") or {}
    if not isinstance(proofs, dict):
        proofs = {}
    originals, supporting, gaps = [], [], []
    primary_sha = None
    exchange = fact["key"]["exchange"]
    for purpose, (role, fields) in _ROLES.items():
        proof = proofs.get(purpose) or {}
        if not isinstance(proof, dict) or not proof:
            gaps.append(
                dict(role=role, state="fund_directory_official_metadata_missing")
            )
            continue
        original = dict(
            backend="local",
            representation="bytes",
            role=role,
            proves_fields=fields,
            locator=proof.get("path"),
            sha256=proof.get("raw_sha256"),
            max_bytes=_BUDGET,
            record_binding="not_checked",
            selector=dict(
                purpose=purpose,
                exchange=fact["key"]["exchange"],
                instrument=fact["key"]["instrument"],
                source_id=proof.get("source_id"),
                source_url=proof.get("source_url"),
                observed_at=proof.get("observed_at"),
                received_at=proof.get("received_at"),
            ),
        )
        originals.append(original)
        supporting.append(
            dict(
                representation="exchange_evidence",
                reported_sha256=proof.get("raw_sha256"),
                raw_exchange_type=source["raw_exchange_type"]
                if purpose == "primary"
                else None,
                raw_exchange_subtype=source["raw_exchange_subtype"]
                if purpose == "primary"
                else None,
                **original["selector"],
            )
        )
        try:
            require(
                proof.get("http_status") == 200
                and isinstance(proof.get("path"), str)
                and bool(proof["path"])
                and isinstance(proof.get("raw_sha256"), str)
                and _SHA.fullmatch(proof["raw_sha256"]),
                "fund_directory_official_metadata_missing",
            )
            require(
                proof.get("basis") != _DERIVED_MENU,
                "fund_directory_official_derived_menu_not_supported",
            )
            _url(proof, exchange, purpose)
            observed = _clock(proof["observed_at"])
            observed_exact = exact_time(proof["observed_at"])
            published_exact = exact_time(fact["available_at"].isoformat())
            require(
                observed_exact <= published_exact,
                "fund_directory_official_after_publication",
            )
            if proof.get("requested_at") is not None:
                require(
                    exact_time(proof["requested_at"]) <= observed_exact,
                    "fund_directory_official_clock_mismatch",
                )
            if proof.get("received_at") is not None:
                require(
                    observed_exact
                    <= exact_time(proof["received_at"])
                    <= published_exact,
                    "fund_directory_official_clock_mismatch",
                )
            if purpose == "primary":
                require(
                    (
                        proof["source_id"],
                        proof["source_url"],
                        proof["raw_sha256"],
                        observed,
                    )
                    == (
                        source["source_id"],
                        source["source_url"],
                        source["raw_sha256"],
                        source["source_observed_at"],
                    )
                    and (
                        source["received_at"] is None
                        or _clock(proof["received_at"]) == source["received_at"]
                    ),
                    "fund_directory_official_provenance_mismatch",
                )
            if verify:
                state, raw = bounded_archive_bytes(proof["path"], roots, _BUDGET)
                require(raw is not None, state)
                require(digest(raw) == proof["raw_sha256"], "digest_mismatch")
                selected = _bind(raw, fact, source, proof, purpose)
                if selected["target_absent_from_complete_list"]:
                    selected.update(
                        _negative_scope(exchange, purpose, proof, observed, primary_sha)
                    )
                original["selector"].update(selected)
                original["record_binding"] = "matched"
                if purpose == "primary":
                    primary_sha = proof["raw_sha256"]
        except ContractError as error:
            original["record_binding"] = error.args[0]
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OverflowError,
            RecursionError,
            BadZipFile,
            ET.ParseError,
            zlib.error,
        ):
            original["record_binding"] = "fund_directory_official_original_invalid"
        if original["record_binding"] not in ("not_checked", "matched"):
            gaps.append(dict(role=role, state=original["record_binding"]))
    return originals, supporting, gaps
