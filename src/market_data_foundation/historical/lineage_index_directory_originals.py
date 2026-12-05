"""Bind supported retained official JSON rows; a file digest alone is insufficient."""

import json
import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from market_data_foundation.canonical.model import ContractError, digest, require
from market_data_foundation.historical.record_lineage import bounded_archive_bytes

_BUDGET = 32 * 1024**2
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_SERIES = {
    "上证系列指数": "sse",
    "深证系列指数": "szse",
    "北证系列指数": "bse",
    "中证系列指数": "csi",
    "国证系列指数": "cni",
}
_SLOTS = {
    "indexCode": ("indexName", "indexFullName", "价格"),
    "tIndexCode": ("tIndexName", "tIndexFullName", "全收益"),
    "nIndexCode": ("nIndexName", "nIndexFullName", "净收益"),
}


def _clock(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    require(
        isinstance(value, datetime) and value.utcoffset() is not None,
        "index_directory_original_clock_missing",
    )
    return value


def _text(value):
    require(type(value) is str and bool(value.strip()), "index_directory_original_text")
    return value


def _source_binding(row, source):
    record = source["record"]
    require(
        source["source_kind"] == "evidence_records"
        and source["source_official_id"] in (None, row["official_id"])
        and source["series"] == record["series"] == row["series"]
        and source["source_code"] == record["code"] == row["official_code"]
        and source["source_name"] == record["name"] == row["official_name"]
        and source["source_category"] == record.get("category") == row["index_category"]
        and record.get("return_type") == row["return_type"]
        and source["source_url"] == record["source_url"]
        and source["row_locator"] == record["row_locator"]
        and source["reported_sha256"] == record["raw_sha256"]
        and source["source_observed_at"] == _clock(record["observed_at"]),
        "index_directory_source_identity_mismatch",
    )


def _metadata_binding(original, receipt, requests, available_at):
    require(
        isinstance(original["sha256"], str) and _SHA.fullmatch(original["sha256"]),
        "index_directory_original_metadata_missing",
    )
    observed = _clock(receipt["observed_at"])
    require(observed <= available_at, "index_directory_original_after_publication")
    related = [
        request
        for request in requests
        if (request["source_url"], request["raw_sha256"])
        == (receipt["source_url"], receipt["sha256"])
    ]
    matches = [request for request in related if request["received_at"] == observed]
    paths = {r["artifact_ref"] for r in matches if r["artifact_ref"]}
    if not original["locator"] and len(paths) == 1:
        original["locator"] = next(iter(paths))
    require(
        isinstance(original["locator"], str) and original["locator"],
        "index_directory_original_path_missing",
    )
    require(not related or matches, "index_directory_original_clock_mismatch")
    require(
        not paths or paths == {original["locator"]},
        "index_directory_original_provenance_mismatch",
    )
    if receipt.get("received_at") is not None:
        require(
            _clock(receipt["received_at"]) == observed,
            "index_directory_original_clock_mismatch",
        )
    original["selector"].update(
        row_locator=_text(receipt["locator"]),
        observed_at=observed,
        received_at=observed if matches or receipt.get("received_at") else None,
    )


def _row_binding(row, receipt, raw):
    url = urlparse(_text(receipt["source_url"]))
    require(
        url.scheme == "https" and not url.fragment and not url.params,
        "index_directory_original_source_unsupported",
    )
    locator = _text(receipt["locator"])
    fields = receipt["fields"]
    require(type(fields) is dict, "index_directory_original_fields_missing")
    doc = json.loads(raw)
    require(type(doc) is dict, "index_directory_original_document_type")
    branch = None
    if (url.netloc, url.path) == (
        "www.csindex.com.cn",
        "/csindex-home/index-list/query-index-item",
    ):
        match = re.fullmatch(r"data\[(0|[1-9][0-9]*)\]", locator)
        require(match is not None, "index_directory_original_locator")
        key, index, code_field = "data", int(match[1]), "indexCode"
        require(type(doc[key]) is list, "index_directory_original_rows_type")
        item = doc[key][index]
        require(type(item) is dict, "index_directory_original_row_type")
        require(
            _text(item[code_field]) == row["official_code"]
            and _SERIES.get(item["indexSeries"]) == row["series"],
            "index_directory_original_identity_mismatch",
        )
        name = _text(item["indexName"])
        require(
            name == fields["short_name"]
            and (fields.get("series_label") in (None, item["indexSeries"])),
            "index_directory_original_name_mismatch",
        )
        require(
            item.get("indexClassify") == fields.get("category"),
            "index_directory_original_category_mismatch",
        )
        # CSI's unlabeled short names do not establish a return branch. Another
        # retained receipt of this same official source record must prove it.
        english = name.casefold()
        branch = (
            "净收益"
            if "净收益" in name or "net total return" in english
            else "全收益"
            if "全收益" in name or "total return" in english
            else None
        )
    elif (url.netloc, url.path) == ("query.sse.com.cn", "/commonSoaQuery.do"):
        require(
            parse_qs(url.query).get("sqlId") == ["DB_SZZSLB_ZSLB"],
            "index_directory_original_source_unsupported",
        )
        match = re.fullmatch(
            r"result\[(0|[1-9][0-9]*)\]\.(indexCode|tIndexCode|nIndexCode)", locator
        )
        require(match is not None, "index_directory_original_locator")
        key, index, code_field = "result", int(match[1]), match[2]
        require(type(doc[key]) is list, "index_directory_original_rows_type")
        item = doc[key][index]
        require(type(item) is dict, "index_directory_original_row_type")
        populated = [field for field in _SLOTS if item.get(field)]
        require(
            populated
            and code_field == populated[0]
            and (populated[0] == "indexCode" or len(populated) == 1),
            "index_directory_original_not_primary_branch",
        )
        short, full, branch = _SLOTS[code_field]
        require(
            row["series"] == "sse" and _text(item[code_field]) == row["official_code"],
            "index_directory_original_identity_mismatch",
        )
        require(
            _text(item.get(full) or item.get(short)) == row["official_name"]
            and fields.get("short_name") == item.get(short)
            and fields.get("full_name") == (item.get(full) or None),
            "index_directory_original_name_mismatch",
        )
        require(
            item["indicsSeqDesc"] == fields["category"] == row["index_category"],
            "index_directory_original_category_mismatch",
        )
        if "publisher_slots" in fields:
            slots = fields["publisher_slots"]
            require(
                type(slots) is dict
                and all(item.get(k) == v for k, v in slots.items())
                and all(k in slots for k in _SLOTS),
                "index_directory_original_publisher_slots_mismatch",
            )
    else:
        require(False, "index_directory_original_source_unsupported")
    require(
        fields.get("return_type") in (None, row["return_type"])
        and branch in (None, row["return_type"]),
        "index_directory_original_return_type_mismatch",
    )
    return dict(
        json_pointer=f"/{key}/{index}",
        code_json_pointer=f"/{key}/{index}/{code_field}",
        native_row_index=index,
        code_field=code_field,
    ), branch


def retained_originals(
    row, sources, requests, *, version, available_at, archive_roots=(), verify=False
):
    originals, supporting, gaps = [], [], []
    for source in sources:
        supporting.append({k: v for k, v in source.items() if k != "record"})
        record = source.get("record") or {}
        receipts = record.get("evidence")
        if not isinstance(receipts, list) or not receipts:
            gaps.append("index_directory_original_metadata_missing")
            continue
        group, branches = [], set()
        for receipt in receipts:
            if type(receipt) is not dict:
                gaps.append("index_directory_original_metadata_invalid")
                continue
            original = dict(
                backend="local",
                representation="bytes",
                role="provider_response",
                locator=receipt.get("path"),
                sha256=receipt.get("sha256"),
                max_bytes=_BUDGET,
                record_binding="not_checked",
                selector=dict(
                    version_identity=version,
                    official_id=row["official_id"],
                    official_code=row["official_code"],
                    return_type=row["return_type"],
                    source_kind=source.get("source_kind"),
                    source_ordinal=source.get("source_ordinal"),
                    source_url=receipt.get("source_url"),
                    row_locator=receipt.get("locator"),
                    provenance_row_locator=source.get("row_locator"),
                ),
            )
            originals.append(original)
            try:
                _source_binding(row, source)
                _metadata_binding(original, receipt, requests, available_at)
                if not verify:
                    continue
                state, raw = bounded_archive_bytes(
                    original["locator"], archive_roots, _BUDGET
                )
                require(raw is not None, state)
                require(digest(raw) == original["sha256"], "digest_mismatch")
                selector, branch = _row_binding(row, receipt, raw)
                original["selector"].update(selector)
                group.append(original)
                if branch is not None:
                    branches.add(branch)
                    original["selector"]["explicit_return_type"] = branch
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
            ):
                original["record_binding"] = "index_directory_original_invalid"
            if original["record_binding"] != "not_checked":
                gaps.append(original["record_binding"])
        for original in group:
            binding = (
                "matched"
                if row["return_type"] is None or branches == {row["return_type"]}
                else "index_directory_original_return_branch_unverified"
            )
            original["record_binding"] = binding
            original["selector"]["return_branch_evidence"] = [
                dict(
                    locator=item["locator"],
                    sha256=item["sha256"],
                    code_json_pointer=item["selector"]["code_json_pointer"],
                    return_type=item["selector"]["explicit_return_type"],
                )
                for item in group
                if "explicit_return_type" in item["selector"]
            ]
            if binding != "matched":
                gaps.append(binding)
    return originals, supporting, list(dict.fromkeys(gaps))
