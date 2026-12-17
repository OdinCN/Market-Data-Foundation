"""Keep retained bytes and visibility pinned while altering only staged evidence."""

import json

import pytest

from market_data_foundation.historical.tdx_board_roster_contract import INDUSTRY
from tests.test_readonly_host import no_external_io  # noqa: F401
from tests.test_tdx_board_identity import identities_input
from tests.test_tdx_board_identity_api import AT, PREFIX, _client, _retain
from tests.test_tdx_board_members import BASKETS

_STATS = (
    "#FUNC_TDXStatZS,统计指数\n"
    "总市值：示例总量\n流通市值：示例流通量\n"
    "其它为细分统计指数，按主板、创业板、科创板、北证等进行细分。"
)


def _ordinary(code, name, category, namespace, ref, line, *, level=None):
    taxonomy = (
        {"tdxhy.tdx": "ordinary", "tdxhy.sw": "research"}[namespace]
        if category == "industry"
        else "tdx"
    )
    source_type = {"ordinary": "2", "research": "12", "tdx": "4"}[taxonomy]
    return dict(
        native_code=code,
        name=name,
        directory_name=name,
        category=category,
        taxonomy=taxonomy,
        level=level,
        source_type=source_type,
        source_subtype="1",
        source_flag="0",
        source_ref=ref,
        config_line=line,
        legacy_id=f"tdx:{category}:{namespace}:{code}",
        sector_id=f"tdx:board:sh:{code}",
        quote_code=f"sh{code}",
        quote_state="NATIVE_CODE",
    )


def _statistic(code, name, line, definition, *, context=None):
    evidence = dict(file="ihelp.dat", line=line, definition=definition)
    if context:
        evidence.update(context_line=4, context_definition=context)
    return dict(
        sector_id=f"tdx:board:sh:{code}",
        legacy_id=None,
        native_code=code,
        name=name,
        directory_name=name,
        category="statistics",
        taxonomy="statistics",
        level=None,
        source_ref=None,
        quote_code=None,
        quote_state="STATISTICS_NATIVE_FIELDS",
        statistics_evidence=evidence,
    )


@pytest.fixture
def joint_retained(tmp_path):
    ordinary_cfg = (
        "煤炭|880301|2|1|0|T0101\n含可转债|880524|4|1|0|含可转债\n"
        "TDX 能源|880981|2|1|0|T01\n科创成长层|880979|5|2|0|科成长层\n"
    )
    data = identities_input(
        **{
            "ihelp.dat": _STATS,
            "tdxzs3.cfg": ordinary_cfg + "煤炭|881001|12|1|0|X10\n",
            "tdxzs.cfg": ordinary_cfg,
            "tdxbk.cfg": "2|科成长层|科创成长层|\n",
            "incon.dat": "#TDXNHY\nT01|能源\nT0101|煤炭\n#TDXRSHY\nX10|煤炭\n",
            "spblock.dat": BASKETS,
        }
    )
    data["archive_members"].pop("spblock.dat")
    data["rows"] = [
        _ordinary("880301", "煤炭", "industry", "tdxhy.tdx", "T0101", 1, level=2),
        _ordinary("880524", "含可转债", "concept", "tdx", "含可转债", 2),
        _ordinary("880981", "TDX 能源", "industry", "tdxhy.tdx", "T01", 3, level=1),
        dict(data["rows"][2], config_line=4),
        _ordinary("881001", "煤炭", "industry", "tdxhy.sw", "X10", 5, level=1),
        _statistic("880001", "总市值", 2, "示例总量"),
        _statistic("880002", "流通市值", 3, "示例流通量"),
        _statistic(
            "880011", "主板总值", 2, "示例总量", context=_STATS.splitlines()[-1]
        ),
    ]
    data["nodes"] = [
        dict(taxonomy="ordinary", ref="T01", name="能源", line=2, parent=None, level=1),
        dict(
            taxonomy="ordinary", ref="T0101", name="煤炭", line=3, parent="T01", level=2
        ),
        dict(taxonomy="research", ref="X10", name="煤炭", line=5, parent=None, level=1),
    ]
    # Native ALL deliberately puts its industry last. Synthesized all views
    # place the alternative industry first without changing source memberships.
    views = {
        "concept": ["880524"],
        "style": ["880979"],
        "region": [],
        "industry:ordinary_l2": ["880301"],
        "industry:ordinary_detail": ["880301"],
        "industry:research_l1": ["881001"],
        "industry:research_l2": [],
        "industry:research_l3": [],
        "statistics": ["880001", "880002", "880011"],
    }
    for scope in INDUSTRY:
        views[f"all:{scope}"] = (
            ["880524", "880979", "881001"]
            if scope == "research_l1"
            else [*views[f"industry:{scope}"], "880524", "880979"]
        )
    return _retain(tmp_path, data, views=views, industry="research_l1")


def _read(client, job, method, code):
    return client.get(
        f"{PREFIX}/{method}",
        params=dict(source_version=job.name, search=code, as_of=AT),
    )


@pytest.mark.parametrize(
    "case,queries,classification",
    [
        (
            "swap_industry_and_all",
            [("identity", "880301"), ("identity", "881001")],
            "sector_identity_views_mismatch",
        ),
        (
            "remove_concept_only",
            [("identity", "880524"), ("members", "880524")],
            "sector_identity_views_mismatch",
        ),
        (
            "swap_complete_statistic_evidence",
            [("identity", "880001"), ("identity", "880002")],
            "sector_identity_statistic_definition",
        ),
    ],
)
def test_staged_counterexample_refused_and_same_collection_recovers(
    joint_retained, case, queries, classification
):
    job = joint_retained
    path = job / "staged.json"
    original = path.read_bytes()
    payload = json.loads(original)
    catalog = payload[0]["board_catalog"]
    views, rows = catalog["views"], catalog["items"]
    if case == "swap_industry_and_all":
        for view in ("industry", "all"):
            for scope, old, other in [
                ("ordinary_l2", "880301", "881001"),
                ("research_l1", "881001", "880301"),
            ]:
                target = views[f"{view}:{scope}"]
                target[target.index(old)] = other
    elif case == "remove_concept_only":
        views["concept"].remove("880524")
        assert all("880524" in views[f"all:{k}"] for k in INDUSTRY)
    else:
        one, two = rows["880001"], rows["880002"]
        one["statistics_evidence"], two["statistics_evidence"] = (
            two["statistics_evidence"],
            one["statistics_evidence"],
        )
    with _client(job) as client:
        before = [_read(client, job, *q) for q in queries]
        assert all(r.status_code == 200 for r in before)
        path.write_bytes(json.dumps(payload).encode())
        rejected = [_read(client, job, *q) for q in queries]
        path.write_bytes(original)
        for response, good, query in zip(rejected, before, queries, strict=True):
            assert response.status_code == 400, response.text[:250]
            assert response.json() == {
                "classification": classification,
                "provider_requests": 0,
            }
            assert _read(client, job, *query).json() == good.json()


def test_legitimate_no_view_and_shared_definition_can_still_be_read(joint_retained):
    with _client(joint_retained) as client:
        response = _read(client, joint_retained, "identity", "880981")
        assert response.status_code == 200
        assert response.json()["rows"][0]["memberships"] == []
        for code in ("880001", "880011"):
            statistic = _read(client, joint_retained, "identity", code)
            assert statistic.status_code == 200
            (row,) = statistic.json()["rows"]
            assert row["quote_code"] is None
            assert row["identity_evidence"] == {
                "statistics_file": "ihelp.dat",
                "statistics_line": 2,
            }


def test_reordering_an_original_native_view_is_rejected(joint_retained):
    path = joint_retained / "staged.json"
    data = json.loads(path.read_bytes())
    data[0]["board_catalog"]["views"]["all:research_l1"].reverse()
    path.write_text(json.dumps(data))
    with _client(joint_retained) as client:
        result = _read(client, joint_retained, "members", "880524")
        assert result.status_code == 400
        assert result.json()["classification"] == "sector_identity_views_mismatch"
