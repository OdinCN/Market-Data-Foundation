"""Deterministic examples of a single 11C catalog and its version 20 archive."""

from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile, ZipInfo

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_board_identity import (
    board_identities,
    resolve_board,
)


def identities_input(**replace_files):
    files = {
        "tdxzs3.cfg": (
            "锂电池概念|880534|4|2|0|锂电池\r\n"
            "锂电池|881263|12|1|1|X300201\r\n"
            "科创成长层|880979|5|2|0|科成长层\r\n"
        ),
        "tdxzs.cfg": (
            "锂电池概念|880534|4|1|0|锂电池\r\n科创成长层|880979|5|2|0|科成长层\r\n"
        ),
        "tdxbk.cfg": (
            "1|锂电池|锂电池概念|0\r\n"
            "2|科成长层|科创成长层|\r\n"
            "3|MSCIA50|MSCI中国A50|0\r\n"
        ),
        "incon.dat": "#TDXRSHY\nX30|电力设备\nX3002|电池\nX300201|锂电池\n######",
        "ihelp.dat": "#FUNC_TDXStatZS,统计指数\n总市值：示例定义\n",
        "ilong.dat": "1|880096|||ETF统计指数\n",
    }
    stream = BytesIO()
    members = {}
    with ZipFile(stream, "w") as archive:
        for name, value in (files | replace_files).items():
            payload = value.encode("gb18030")
            archive.writestr(ZipInfo(name), payload)
            if name != "tdxbk.cfg":
                members[name] = sha256(payload).hexdigest()
    raw = stream.getvalue()
    rows = [
        dict(
            native_code="880534",
            name="锂电池概念",
            directory_name="锂电池概",
            category="concept",
            taxonomy="tdx",
            level=None,
            source_type="4",
            source_subtype="2",
            source_flag="0",
            source_ref="锂电池",
            config_line=1,
            legacy_id="tdx:concept:tdx:880534",
        ),
        dict(
            native_code="881263",
            name="锂电池",
            directory_name="锂电池",
            category="industry",
            taxonomy="research",
            level=3,
            source_type="12",
            source_subtype="1",
            source_flag="1",
            source_ref="X300201",
            config_line=2,
            legacy_id="tdx:industry:tdxhy.sw:881263",
        ),
        dict(
            native_code="880979",
            name="科创成长层",
            directory_name="科创成长",
            category="style",
            taxonomy="tdx",
            level=None,
            source_type="5",
            source_subtype="2",
            source_flag="0",
            source_ref="科成长层",
            config_line=3,
            legacy_id="tdx:style:tdx:880979",
        ),
        dict(
            native_code="880001",
            name="总市值",
            directory_name="总市值",
            category="statistics",
            taxonomy="statistics",
            level=None,
            statistics_evidence=dict(file="ihelp.dat", line=2, definition="示例定义"),
            source_ref=None,
            legacy_id=None,
        ),
    ]
    for row in rows:
        code = row["native_code"]
        stat = row["category"] == "statistics"
        row.update(
            sector_id=f"tdx:board:sh:{code}",
            quote_state="STATISTICS_NATIVE_FIELDS" if stat else "NATIVE_CODE",
            quote_code=None if stat else f"sh{code}",
        )
    nodes = [
        dict(
            taxonomy="research",
            level=i,
            ref=ref,
            name=name,
            line=i + 1,
            parent=ref[:-2] if i > 1 else None,
        )
        for i, (ref, name) in enumerate(
            [("X30", "电力设备"), ("X3002", "电池"), ("X300201", "锂电池")], 1
        )
    ]
    return dict(
        source_version="00000000-0000-4000-8000-000000000021",
        raw=raw,
        archive_sha256=sha256(raw).hexdigest(),
        archive_members=members,
        rows=rows,
        nodes=nodes,
    )


def test_alias_and_industry_homonym_are_two_candidates_before_paging():
    doc = identities_input()
    catalog = board_identities(**doc)
    assert catalog.source_version == doc["source_version"]
    first = resolve_board(catalog, "锂 电 池", limit=1)
    assert first["state"] == "AMBIGUOUS"
    assert first["total"] == 2 and first["next_offset"] == 1
    row = first["rows"][0]
    assert (row["native_code"], row["category"]) == ("880534", "concept")
    assert row["matched_by"] == ["aliases"]
    assert row["aliases"] == ["锂电池"]
    evidence = row["identity_evidence"]
    assert evidence["tdxbk_lines"] == [1]
    assert evidence["tdxzs_line"] == evidence["tdxzs3_line"] == 1
    assert (evidence["tdxzs_subtype"], evidence["source_subtype"]) == ("1", "2")
    second = resolve_board(catalog, "锂电池", offset=first["next_offset"], limit=1)
    assert second["state"] == "AMBIGUOUS" and second["next_offset"] is None
    row = second["rows"][0]
    assert row["native_code"] == "881263" and row["aliases"] == []
    assert row["matched_by"] == ["name", "directory_name", "node_name"]
    assert row["identity_evidence"]["node_line"] == 4
    assert row["identity_evidence"]["tdxzs_line"] is None
    assert resolve_board(catalog, "锂电池", offset=2)["state"] == "AMBIGUOUS"
    assert resolve_board(catalog, "X300201")["total"] == 0
    assert not any("aliases" in row for row in doc["rows"])


def test_each_locator_returns_the_same_identity():
    doc = identities_input()
    catalog = board_identities(**doc)
    for key in (
        "科创成长层",
        "科创成长",
        "科成长层",
        "880979",
        "ＳＨ880979",
        "tdx:board:sh:880979",
        "tdx:style:tdx:880979",
    ):
        page = resolve_board(catalog, key)
        assert page["state"] == "UNIQUE" and page["total"] == 1
        assert page["rows"][0]["quote_code"] == "sh880979"
        assert page["archive_sha256"] == doc["archive_sha256"]
        assert len(page["archive_members"]) == 6
        assert "tdxbk.cfg" in page["archive_members"]
    assert resolve_board(catalog, "科创")["state"] == "NO_MATCH"


def test_statistics_is_a_directory_identity_not_a_quote():
    catalog = board_identities(**identities_input())
    for term in ["880001", "总市值"]:
        (row,) = resolve_board(catalog, term)["rows"]
        assert row["quote_code"] is None
        assert row["quote_state"] == "STATISTICS_NATIVE_FIELDS"
        assert row["identity_evidence"] == {
            "statistics_file": "ihelp.dat",
            "statistics_line": 2,
        }
    assert resolve_board(catalog, "sh880001")["state"] == "NO_MATCH"


def test_unverified_alias_is_not_a_code_or_a_negative_match():
    catalog = board_identities(**identities_input())
    page = resolve_board(catalog, "")
    assert page["state"] == "LIST" and page["total"] == 4
    assert page["coverage"] == dict(
        directory=4,
        ordinary=3,
        statistics=1,
        tdxzs=2,
        tdxzs3=3,
        tdxbk=3,
        linked_aliases=2,
        unverified_aliases=1,
    )
    for term in ["MSCIA50", "msci中国A50"]:
        page = resolve_board(catalog, term)
        assert page["state"] == "UNVERIFIED" and page["total"] == 0
        assert page["unverified_aliases"] == [
            dict(line=3, kind="3", short="MSCIA50", full="MSCI中国A50", flag="0")
        ]
    assert resolve_board(catalog, "不存在")["state"] == "NO_MATCH"


def test_full_name_alone_does_not_prove_alias_link():
    catalog = board_identities(
        **identities_input(
            **{"tdxbk.cfg": "2|锂电池|锂电池概念|0\n1|新简称|锂电池概念|0\n"}
        )
    )
    page = resolve_board(catalog, "锂电池")
    assert page["state"] == "UNVERIFIED"
    assert [r["native_code"] for r in page["rows"]] == ["881263"]
    assert page["coverage"]["linked_aliases"] == 0
    assert resolve_board(catalog, "新简称")["rows"] == []


def test_short_directory_name_must_not_erase_full_name_or_hide_duplicates():
    doc = identities_input()
    doc["rows"][0]["directory_name"] = "科创成长"
    catalog = board_identities(**doc)
    page = resolve_board(catalog, "科创成长")
    assert page["state"] == "AMBIGUOUS"
    assert [r["name"] for r in page["rows"]] == ["锂电池概念", "科创成长层"]
    assert [r["matched_by"] for r in page["rows"]] == [["directory_name"]] * 2


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda d: d["rows"].append(d["rows"][0]), "directory_code"),
        (lambda d: d["rows"].pop(0), "directory_incomplete"),
        (lambda d: d["rows"][0].update(source_ref="不同"), "catalog_mismatch"),
        (lambda d: d["rows"][0].update(quote_code="sh881263"), "catalog_mismatch"),
        (lambda d: d["rows"][0].update(config_line=2), "catalog_mismatch"),
        (lambda d: d["rows"][0].update(config_line=True), "catalog_mismatch"),
        (lambda d: d["nodes"][0].update(level=True), "nodes_mismatch"),
        (lambda d: d["rows"][1].update(level=2), "catalog_mismatch"),
        (lambda d: d["nodes"][2].update(name="不同"), "nodes_mismatch"),
        (lambda d: d["rows"][3].update(quote_code="sh880001"), "statistic_identity"),
        (
            lambda d: d["rows"][3]["statistics_evidence"].update(line=0),
            "statistic_evidence",
        ),
        (
            lambda d: d["rows"][3]["statistics_evidence"].update(definition="旧"),
            "statistic_definition",
        ),
        (
            lambda d: d["archive_members"].update({"ihelp.dat": "0" * 64}),
            "members_mismatch",
        ),
        (
            lambda d: d["archive_members"].update({"tdxbk.cfg": "0" * 64}),
            "members_mismatch",
        ),
        (
            lambda d: d.update(
                raw=identities_input(**{"tdxbk.cfg": "1|短|全|0"})["raw"]
            ),
            "archive_digest",
        ),
    ],
)
def test_reject_conflicting_directory_or_different_package_and_recover(change, reason):
    doc = identities_input()
    change(doc)
    with pytest.raises(ContractError, match=reason):
        board_identities(**doc)
    assert resolve_board(board_identities(**identities_input()), "880534")["total"] == 1


@pytest.mark.parametrize(
    ("file", "body", "reason"),
    [
        ("tdxzs.cfg", "科创成长层|880979|5|2|0|科成长层", "secondary_coverage"),
        (
            "tdxzs.cfg",
            "不同|880534|4|2|0|锂电池\n科创成长层|880979|5|2|0|科成长层",
            "secondary_mismatch",
        ),
        ("tdxzs3.cfg", "重复|880534|4|2|0|重复\n重复|880534|4|2|0|重复", "config_code"),
        ("tdxzs3.cfg", "缺字段|880534|4|2|0", "config_format"),
        ("tdxbk.cfg", "1|短|全", "alias_format"),
        ("incon.dat", "#TDXRSHY\nX30|甲\nX30|乙", "node_format"),
    ],
)
def test_malformed_named_members_are_rejected(file, body, reason):
    with pytest.raises(ContractError, match=reason):
        board_identities(**identities_input(**{file: body}))


@pytest.mark.parametrize(
    ("search", "offset", "limit"),
    [
        (" ", 0, 100),
        ("a" * 129, 0, 100),
        ("", True, 100),
        ("", 0, 101),
        ("", -1, 1),
        ("", 1, 0),
    ],
)
def test_bounds(search, offset, limit):
    with pytest.raises(ContractError):
        resolve_board(
            board_identities(**identities_input()), search, offset=offset, limit=limit
        )


def test_stats_definition_in_long_name_file_is_tied_to_native_id():
    doc = identities_input()
    stat = doc["rows"][3]
    stat.update(
        native_code="880096",
        sector_id="tdx:board:sh:880096",
        name="ETF等权",
        directory_name="ETF等权",
        statistics_evidence=dict(file="ilong.dat", line=1, definition="ETF统计指数"),
    )
    page = resolve_board(board_identities(**doc), "ETF等权")
    assert page["rows"][0]["quote_code"] is None
    assert page["rows"][0]["identity_evidence"]["statistics_file"] == "ilong.dat"
    stat.update(native_code="880097", sector_id="tdx:board:sh:880097")
    with pytest.raises(ContractError, match="statistic_definition"):
        board_identities(**doc)


def test_homonymous_full_names_and_alias_remain_distinct_identities():
    doc = identities_input(
        **{
            "tdxzs3.cfg": (
                "锂电池概念|880534|4|2|0|锂电池\n锂电池|881263|12|1|1|X300201\n"
                "科创成长层|880979|5|2|0|科成长层\n锂电池概念|880444|4|2|0|锂电池\n"
            ),
            "tdxzs.cfg": (
                "锂电池概念|880534|4|1|0|锂电池\n科创成长层|880979|5|2|0|科成长层\n"
                "锂电池概念|880444|4|2|0|锂电池\n"
            ),
        }
    )
    doc["rows"].append(
        dict(
            doc["rows"][0],
            native_code="880444",
            config_line=4,
            sector_id="tdx:board:sh:880444",
            quote_code="sh880444",
            legacy_id="tdx:concept:tdx:880444",
        )
    )
    catalog = board_identities(**doc)
    page = resolve_board(catalog, "锂电池概念")
    assert page["state"] == "AMBIGUOUS"
    assert [r["native_code"] for r in page["rows"]] == ["880444", "880534"]
    assert resolve_board(catalog, "锂电池")["total"] == 3
    assert page["coverage"]["linked_aliases"] == 2
