"""HTTP and real host composition over retained acquisitions, without sockets."""

import json
import struct
from base64 import b64encode
from contextlib import contextmanager
from datetime import date, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from market_data_foundation.historical.tdx_board_roster_contract import INDUSTRY
from market_data_foundation.web.tdx_board_roster_api import board_roster_router
from tests.test_readonly_host import no_external_io  # noqa: F401
from tests.test_tdx_board_identity import identities_input

PREFIX = "/api/r5/tdx/sector"
PATH = PREFIX + "/identity"
PUBLICATION = "00000000-0000-4000-8000-000000000011"
SNAPSHOT = "tdx-live-sector-list-" + PUBLICATION
AT = "2026-01-08T09:02:00+08:00"
EARLIER = "2026-01-08T09:01:59.999999+08:00"


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


@pytest.fixture
def retained(tmp_path):
    return _retain(tmp_path, identities_input())


def _classifications(views, industry):
    ids = {
        (10000, 0): f"all:{industry}",
        (10001, 0): "industry:research_l2",
        (10002, 0): "industry:research_l3",
        (10004, 0): "concept",
        (10005, 0): "style",
        (10006, 0): "region",
        (10008, 0): "industry:research_l1",
        (10009, 0): "industry:research_l2",
        (10010, 0): "industry:research_l3",
        (10000, 1): f"all:{industry}",
    }
    # Fake quote values are zero; use fully framed synthetic identities.
    for (domain, visit), view in ids.items():
        native = views[view]
        for begin in range(0, len(native) + 1, 80):
            page = native[begin : begin + 80]
            yield _classification(domain, visit, begin, page)
        if len(native) % 80:
            yield _classification(domain, visit, len(native), [])


def _classification(domain, visit, offset, codes):
    message = domain * 1024 + visit * 512 + offset
    header = struct.pack("<BIBHHH", 12, message, 1, 20, 20, 0x054B)
    sent = header + struct.pack("<9H", domain, 0, offset, 100, 0, 5, 0, 1, 0)
    raw = struct.pack("<HH", 0, len(codes)) + b"".join(
        struct.pack("<B6sH", 1, code.encode("ascii"), 0) + bytes(77) for code in codes
    )
    header = struct.pack(
        "<4sBIBHHH", b"\xb1\xcb\x74\x00", 28, message, 0, 0x054B, len(raw), len(raw)
    )
    return dict(
        operation="GetClassifiedBoard",
        market=1,
        code=f"{domain}:{visit}",
        start=offset,
        count=100,
        period=9,
        success=True,
        request_wire_writes=1,
        requested_at=EARLIER,
        received_at=EARLIER,
        request_wire=b64encode(sent).decode(),
        response_wire=b64encode(header + raw).decode(),
        source_projection=b64encode(raw).decode(),
    )


def _retain(tmp_path, data, *, views=None, industry="research_l3"):
    concept = data["rows"][0]["native_code"]
    acquisition = data["source_version"]
    job = tmp_path / "sector-list" / acquisition
    job.mkdir(parents=True)
    event = dict(
        operation="GetConfigFile",
        code="zhb.zip",
        success=True,
        source_projection=b64encode(data["raw"]).decode("ascii"),
    )
    names = [
        dict(Code=r["native_code"], Name=r["directory_name"]) for r in data["rows"]
    ]
    page = dict(
        operation="GetCode", market=1, success=True, source_projection=dict(List=names)
    )
    if views is None:
        views = {
            "concept": [concept],
            "statistics": ["880001"],
            "style": ["880979"],
            "region": [],
        }
        for scope in INDUSTRY:
            codes = ["881263"] if scope == "research_l3" else []
            views["all:" + scope] = [*codes, concept, "880979"]
            views["industry:" + scope] = codes
    classifications = list(_classifications(views, industry))
    events = [event, *classifications, page]
    raw = _json(events)
    requests = [
        dict(
            raw_sha256=sha256(_json(r)).hexdigest(),
            operation=r["operation"],
            code=r["code"],
        )
        for r in [event, *classifications]
    ]
    for request, fact in zip(requests[1:], classifications, strict=True):
        request.update(
            {
                k: fact[k]
                for k in ("market", "start", "count", "requested_at", "received_at")
            }
        )
    source = dict(
        raw_sha256=sha256(raw).hexdigest(),
        provider_requests=len(events),
        requests=requests,
    )
    provenance = dict(source, artifact=str(job), normalized_at=EARLIER)
    receipt = dict(
        kind="sector-list",
        request_id=acquisition,
        state="COMPLETE",
        snapshot_day=AT[:10],
        finished_at=AT,
        publication_request_id=PUBLICATION,
        versions=[SNAPSHOT],
        rows=len(data["rows"]),
        acquired_rows=len(data["rows"]),
        provenance=provenance,
        provider_requests=len(events),
    )
    catalog = dict(
        archive_sha256=data["archive_sha256"],
        archive_members=data["archive_members"],
        nodes=data["nodes"],
        items={row["native_code"]: row for row in data["rows"]},
        views=views,
        native_industry=industry,
    )
    document = dict(
        classification_date=receipt["snapshot_day"],
        board_catalog=catalog,
        originals={str(job / "zhb.zip"): data["archive_sha256"]},
        received_at=EARLIER,
    )
    (job / "receipt.json").write_bytes(_json(receipt))
    (job / "provenance.json").write_bytes(_json(source))
    (job / "raw-batch.json").write_bytes(raw)
    (job / "staged.json").write_bytes(_json([document, provenance, len(events)]))
    (job / "zhb.zip").write_bytes(data["raw"])
    return job


def _client(job=None, session=None):
    app = FastAPI()
    app.include_router(
        board_roster_router(
            identity_directory=job.parent if job else None, read_session=session
        )
    )
    return TestClient(app)


def _get(client, job, status=200, **options):
    result = client.get(PATH, params={"source_version": job.name, **options})
    assert result.status_code == status, result.text[:240]
    assert result.headers["cache-control"] == "no-store"
    assert result.json()["provider_requests"] == 0
    assert str(job) not in result.text
    return result.json()


def test_unified_host_assembles_local_board_identity(retained, tmp_path, monkeypatch):
    from market_data_foundation.web.cpi_timeseries_host import create_timeseries_preview
    from market_data_foundation.web.pce_dev_host import UNIFIED_DEV_ORIGIN
    from tests import test_readonly_host as host

    _, previous, *_ = host.setup(tmp_path, monkeypatch, enabled_caps=("cpi",))
    app = create_timeseries_preview(
        previous.settings,
        enabled=True,
        connector=previous.connector,
        cpi_access=host.ALLOW,
        pce_access=host.ALLOW,
        clock=previous.clock,
        schedule_path=tmp_path / "schedule.json",
        job_directory=tmp_path / "jobs",
        board_identity_directory=retained.parent,
        dev_origin=UNIFIED_DEV_ORIGIN,
    )
    with TestClient(
        app, base_url=UNIFIED_DEV_ORIGIN, client=("192.168.10.25", 1234)
    ) as client:
        assert client.get(PREFIX + "/help").json()["endpoints"]["identity"] == PATH
        first = _get(client, retained, search="锂电池", limit=1, as_of=AT)
        assert first["state"] == "AMBIGUOUS" and first["total"] == 2
        assert first["snapshot_id"] == SNAPSHOT
        assert first["publication_request_id"] == PUBLICATION
        assert first["source_version"] == retained.name != PUBLICATION
        raw_digest = sha256((retained / "zhb.zip").read_bytes()).hexdigest()
        assert first["archive_sha256"] == raw_digest
        assert "tdxbk.cfg" in first["archive_members"]
        second = _get(
            client,
            retained,
            search="锂电池",
            snapshot_id=SNAPSHOT,
            as_of=first["search_as_of"],
            archive_sha256=first["archive_sha256"],
            offset=first["next_offset"],
            limit=1,
        )
        assert second["state"] == "AMBIGUOUS" and second["next_offset"] is None
        assert {p["rows"][0]["native_code"] for p in (first, second)} == {
            "880534",
            "881263",
        }
        assert _get(client, retained, search="锂电池概念")["state"] == "UNIQUE"
        stats = _get(client, retained, search="880001")["rows"]
        assert len(stats) == 1 and stats[0]["quote_code"] is None
        assert stats[0]["memberships"] == ["statistics"]
        assert _get(client, retained, search="MSCIA50")["state"] == "UNVERIFIED"
        assert _get(client, retained, search="不存在")["state"] == "NO_MATCH"
        assert _get(client, retained)["total"] == 4
        assert client.post(PATH).status_code == 405


def test_visible_at_cutoff_and_not_a_fallback_for_withdrawn_release(retained):
    calls = []

    @contextmanager
    def session():
        def release(cutoff, day, snapshot):
            calls.append((cutoff, day, snapshot))
            return None, cutoff

        yield SimpleNamespace(release=release)

    with _client(retained, session) as client:
        for params in (dict(as_of=EARLIER), dict(day="2026-01-07")):
            assert _get(client, retained, 400, **params)["classification"] == (
                "sector_snapshot_not_visible"
            )
        assert not calls
        _get(client, retained, 400, as_of=AT)
        assert calls == [(datetime.fromisoformat(AT), date(2026, 1, 8), SNAPSHOT)]


@pytest.mark.parametrize(
    "name",
    ["receipt.json", "staged.json", "zhb.zip", "raw-batch.json", "provenance.json"],
)
def test_unavailable_evidence_rejected_then_restored(retained, name):
    file = retained / name
    original = file.read_bytes()
    with _client(retained) as client:
        file.write_bytes(b"{}")
        assert "rows" not in _get(client, retained, 400)
        file.write_bytes(original)
        assert _get(client, retained, search="880534")["state"] == "UNIQUE"


def test_reject_cross_acquisition_even_when_publication_is_reused(retained):
    path = retained / "staged.json"
    data = json.loads(path.read_bytes())
    data[1]["artifact"] = str(retained.parent / PUBLICATION)
    path.write_bytes(_json(data))
    with _client(retained) as client:
        assert "rows" not in _get(client, retained, 400)


def test_reject_unsubstantiated_short_name(retained):
    path = retained / "staged.json"
    data = json.loads(path.read_bytes())
    data[0]["board_catalog"]["items"]["880534"]["directory_name"] = "错误简称"
    path.write_bytes(_json(data))
    with _client(retained) as client:
        assert "rows" not in _get(client, retained, 400, search="错误简称")


def test_identity_inputs_are_exact_and_read_only(retained):
    with _client() as client:
        _get(client, retained, 503)
    with _client(retained) as client:
        assert client.get(PATH).status_code == 400
        duplicate = client.get(PATH + "?source_version=a&source_version=b")
        assert duplicate.status_code == 400
        for params in (
            {"source_version": "../x"},
            {"source_version": PUBLICATION},
            {"snapshot_id": "wrong"},
            {"archive_sha256": "0" * 64},
            {"archive_sha256": "bad"},
            {"as_of": "2026-01-08"},
            {"limit": 101},
            {"offset": -1},
            {"search": "x" * 129},
            {"directory": str(retained)},
        ):
            assert "rows" not in _get(client, retained, 400, **params)
