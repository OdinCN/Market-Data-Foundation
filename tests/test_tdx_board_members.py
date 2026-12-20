"""Synthetic board membership: real router and complete retained wire evidence."""

import json
from contextlib import contextmanager
from hashlib import sha256
from types import SimpleNamespace

import pytest

from tests.test_readonly_host import no_external_io  # noqa: F401
from tests.test_tdx_board_identity import identities_input
from tests.test_tdx_board_identity_api import (
    AT,
    EARLIER,
    PREFIX,
    SNAPSHOT,
    _client,
    _retain,
)

PATH = PREFIX + "/members"
BASKETS = (
    "#其他\r\n2000001\r\n#含可转债\r\n0000001\r\n1000001\r\n2920123\r\n"
    "#科创成长层\r\n0000002"
)


def _sample(tmp_path, *, baskets=BASKETS, collision=False):
    # Deliberately synthetic alias. A real acquisition may have none.
    base = "含可转债|880524|4|2|0|含转债\n"
    style = "科创成长层|880979|5|2|0|科成长层\n"
    files = {
        "tdxzs3.cfg": base + "锂电池|881263|12|1|1|X300201\n" + style,
        "tdxzs.cfg": base + style,
        "tdxbk.cfg": "1|含转债|含可转债|0\n2|科成长层|科创成长层|\n3|未核|未核全称|0\n",
    }
    if baskets is not None:
        files["spblock.dat"] = baskets
    data = identities_input(**files)
    data["archive_members"].pop("spblock.dat", None)
    data["rows"][0].update(
        name="含可转债",
        directory_name="转债概念",
        native_code="880524",
        quote_code="sh880524",
        sector_id="tdx:board:sh:880524",
        legacy_id="tdx:concept:tdx:880524",
        source_ref="含转债",
    )
    if collision:
        data["rows"][1]["directory_name"] = "含可转债"
    return _retain(tmp_path, data)


def _get(client, job, status=200, **params):
    r = client.get(PATH, params={"source_version": job.name, **params})
    assert r.status_code == status, r.text[:240]
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["provider_requests"] == 0 and str(job) not in r.text
    if status != 200:
        assert "rows" not in r.json()
    return r.json()


def test_named_header_bound_to_one_snapshot_before_paging(tmp_path):
    job = _sample(tmp_path)
    with _client(job) as client:
        assert client.get(PREFIX + "/help").json()["endpoints"]["members"] == PATH
        assert client.post(PATH).status_code == 405
        page = _get(client, job, search="含转债", as_of=AT, limit=1)
        assert page["board"]["matched_by"] == ["aliases"]
        assert page["board"]["native_code"] == "880524"
        assert page["header"] == {"name": "含可转债", "line": 3}
        assert page["coverage"]["headers"] == 3
        assert page["coverage"]["mapped_headers"] == 1
        assert [h["name"] for h in page["unmapped"]] == ["其他", "科创成长层"]
        assert page["source_version"] == job.name and page["snapshot_id"] == SNAPSHOT
        assert (
            page["archive_members"]["spblock.dat"]
            == sha256(BASKETS.encode("gb18030")).hexdigest()
        )
        assert page["state"] == "MEMBERS" and page["observation_only"] is True
        assert page["member_count"] == page["total"] == 3
        assert page["next_offset"] == 1
        assert page["available_at"] == page["finished_at"] == AT
        tail = _get(
            client,
            job,
            as_of=page["search_as_of"],
            offset=page["next_offset"],
            snapshot_id=SNAPSHOT,
            archive_sha256=page["archive_sha256"],
        )
        assert tail["next_offset"] is None
        rows = page["rows"] + tail["rows"]
        assert [(r["raw_key"], r["market"], r["line"]) for r in rows] == [
            ("0000001", "SZ", 4),
            ("1000001", "SH", 5),
            ("2920123", "BJ", 6),
        ]
        for row in rows:
            rev = _get(
                client,
                job,
                search="转债概念",
                market=row["raw_market"],
                code=row["code"],
            )
            assert rev["state"] == "MEMBER" and rev["rows"] == [row]
            assert rev["member_count"] == 3 and rev["total"] == 1
        missing = _get(client, job, market="2", code="000001")
        assert missing["state"] == "NON_MEMBER" and missing["member_count"] == 3
        assert missing["total"] == 0 and missing["rows"] == []
        assert _get(client, job, market="0", code="000002")["state"] == "NON_MEMBER"


def test_not_covered_is_not_nonmembership(tmp_path):
    job = _sample(tmp_path)
    with _client(job) as client:
        for term, state in [
            ("科创成长层", "UNCOVERED"),
            ("未核", "UNVERIFIED"),
            ("完全未知", "NO_MATCH"),
        ]:
            doc = _get(client, job, search=term, market="0", code="000002")
            assert doc["state"] == state and not doc["rows"]
            assert doc["member_count"] is None
    conflict = _sample(tmp_path / "collision", collision=True)
    with _client(conflict) as client:
        reply = _get(client, conflict, search="含可转债")
        assert reply["state"] == "AMBIGUOUS" and reply["board_matches"] == 2
        # Asking by exact code cannot disambiguate a header with no code.
        assert _get(client, conflict, market="0", code="000001")["state"] == "UNCOVERED"


def test_missing_concept_view_cannot_prove_membership(tmp_path):
    job = _sample(tmp_path)
    staged = job / "staged.json"
    original = staged.read_bytes()
    data = json.loads(original)
    data[0]["board_catalog"]["views"]["concept"] = []
    staged.write_text(json.dumps(data))
    with _client(job) as client:
        doc = _get(client, job, 400, market="1", code="000001")
        assert doc["classification"] == "sector_identity_views_mismatch"
        staged.write_bytes(original)
        assert _get(client, job, market="1", code="000001")["state"] == "MEMBER"


def test_preserve_unmapped_market_without_guessing_from_code(tmp_path):
    job = _sample(tmp_path, baskets="#含可转债\n9000001")
    with _client(job) as client:
        result = _get(client, job)
        assert result["coverage"]["unmapped_markets"] == 1
        (row,) = result["rows"]
        assert row["market"] is None and row["raw_market"] == "9"


@pytest.mark.parametrize(
    "baskets",
    [
        None,
        "#其他\n0000001",
        "#含可转债",
        "#含可转债\n0000001\n#含可转债\n1000001",
        "#含可转债\n0000001\n0000001",
        "#含可转债\n0000001\n0ABCDEF",
        "#含可转债\n000001",
        "#含可转债\n0000001\n0０００００２",
    ],
)
def test_missing_or_invalid_section_never_returns_a_partial_page(tmp_path, baskets):
    job = _sample(tmp_path, baskets=baskets)
    with _client(job) as client:
        _get(client, job, 400, limit=1)


def test_bad_parameters_cutoff_hidden_publication_and_restoration(tmp_path):
    job = _sample(tmp_path)
    with _client() as client:
        _get(client, job, 503)
    with _client(job) as client:
        assert client.get(PATH).status_code == 400
        assert (
            client.get(PATH + "?code=x&code=y&source_version=" + job.name).status_code
            == 400
        )
        for bad in [
            dict(search=""),
            dict(market="0"),
            dict(code="000001"),
            dict(code="12345", market="1"),
            dict(market="3", code="000001"),
            dict(offset=-1),
            dict(limit=0),
            dict(as_of=EARLIER),
            dict(day="2026-01-07"),
            dict(snapshot_id="other"),
            dict(archive_sha256="0" * 64),
        ]:
            _get(client, job, 400, **bad)
        for name in [
            "receipt.json",
            "zhb.zip",
            "raw-batch.json",
            "staged.json",
            "provenance.json",
        ]:
            path = job / name
            original = path.read_bytes()
            path.write_bytes(b"wrong")
            _get(client, job, 400)
            path.write_bytes(original)
            assert _get(client, job, as_of=AT)["total"] == 3

    @contextmanager
    def hidden():
        yield SimpleNamespace(release=lambda *args: (None, None))

    with _client(job, hidden) as client:
        assert _get(client, job, 400)["classification"] == "sector_snapshot_not_visible"
