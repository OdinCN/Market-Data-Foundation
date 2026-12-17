"""Resolve board identities from one completed, retained sector-list acquisition."""

import json
import re
from base64 import b64encode
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.record_lineage import bounded_archive_bytes
from market_data_foundation.historical.tdx_board_identity import (
    identities_from_archive,
    resolve_board,
)
from market_data_foundation.historical.tdx_board_roster_contract import INDUSTRY
from market_data_foundation.historical.tdx_board_view_evidence import classified_views
from market_data_foundation.historical.tdx_config_archive import replay_config

_JOB = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_VIEWS = {"concept", "style", "region", "statistics"} | {
    f"{kind}:{scope}" for kind in ("industry", "all") for scope in INDUSTRY
}
_MISMATCH = "sector_identity_evidence_mismatch"
_STAT = re.compile(r"88[01][0-9]{3}")
_CLASSIFIED = "GetClassifiedBoard"
_REQUEST_FIELDS = ("code", "market", "start", "count", "requested_at", "received_at")


def _event_digest(event):
    canonical = json.dumps(
        event, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return sha256(canonical).hexdigest()


def _classification_pages(events, requests):
    pages = [r for r in events if r["operation"] == _CLASSIFIED]
    saved = [r for r in requests if r["operation"] == _CLASSIFIED]
    require(0 < len(pages) == len(saved) <= 512, _MISMATCH)
    expected = {r["raw_sha256"]: r for r in saved}
    require(len(expected) == len(saved), _MISMATCH)
    for page in pages:
        request = expected.pop(_event_digest(page), None)
        require(
            request is not None
            and all(
                type(request[k]) is type(page[k]) and request[k] == page[k]
                for k in _REQUEST_FIELDS
            ),
            _MISMATCH,
        )
    return classified_views(pages)


def _bytes(job, name, maximum):
    path = job / name
    require(path.is_absolute() and path.resolve() == path, _MISMATCH)
    _, data = bounded_archive_bytes(str(path), (job,), maximum)
    require(data is not None, "sector_identity_evidence_missing")
    return data


def _archive(job, provenance, expected, items):
    """The raw batch independently binds the ZIP (including tdxbk.cfg)."""
    raw = _bytes(job, "zhb.zip", 2 << 20)
    require(sha256(raw).hexdigest() == expected, _MISMATCH)
    source = json.loads(_bytes(job, "provenance.json", 1 << 20))
    keys = provenance.keys() - {"artifact", "normalized_at"}
    require(source == {k: provenance[k] for k in keys}, _MISMATCH)
    batch = _bytes(job, "raw-batch.json", 32 << 20)
    require(sha256(batch).hexdigest() == source["raw_sha256"], _MISMATCH)
    events = json.loads(batch)
    (event,) = [r for r in events if r["operation"] == "GetConfigFile"]
    (request,) = [r for r in source["requests"] if r["operation"] == "GetConfigFile"]
    require(
        event["success"] is True
        and event["code"] == request["code"] == "zhb.zip"
        and _event_digest(event) == request["raw_sha256"]
        and event["source_projection"] == b64encode(raw).decode("ascii"),
        _MISMATCH,
    )
    # The native short name comes from GetCode, not the classification ZIP.
    names = {}
    for page in events:
        if page["operation"] != "GetCode" or page["market"] != 1:
            continue
        require(page["success"] is True, _MISMATCH)
        for row in page["source_projection"]["List"]:
            code = row["Code"]
            if code in items or _STAT.fullmatch(code):
                require(code not in names, _MISMATCH)
                names[code] = row["Name"].strip()
    require(
        all(names.get(k) == v["directory_name"] for k, v in items.items()), _MISMATCH
    )
    return raw, names, _classification_pages(events, source["requests"])


def _rows(catalog):
    items, views = catalog["items"], catalog["views"]
    require(items and set(views) == _VIEWS, _MISMATCH)
    memberships = {code: [] for code in items}
    for view, codes in sorted(views.items()):
        category = view.partition(":")[0]
        require(isinstance(codes, list) and len(codes) == len(set(codes)), _MISMATCH)
        for code in codes:
            kind = items[code]["category"]
            require(
                kind != "statistics" if category == "all" else category == kind,
                _MISMATCH,
            )
            memberships[code].append(view)
    rows = []
    # Some native entries have no membership in the fourteen directory views.
    for code, row in sorted(items.items()):
        require(row["native_code"] == code, _MISMATCH)
        rows.append(dict(row, memberships=memberships[code]))
    return rows


def read_board_snapshot(
    directory,
    *,
    source_version,
    read_session=None,
    snapshot_id=None,
    archive_sha256=None,
    day=None,
    as_of=None,
):
    """Never infer a collection or a configuration version from the release ID."""
    require(_JOB.fullmatch(source_version), "sector_source_version")
    cutoff = as_of or datetime.now(UTC)
    observed = day or cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
    job = Path(directory) / source_version
    try:
        receipt = _bytes(job, "receipt.json", 1 << 20)
        r = json.loads(receipt)
        publication = r["publication_request_id"]
        version = "tdx-live-sector-list-" + publication
        require(
            r["kind"] == "sector-list"
            and r["request_id"] == source_version
            and r["state"] == "COMPLETE"
            and _JOB.fullmatch(publication)
            and r["versions"] == [version],
            _MISMATCH,
        )
        require(snapshot_id in (None, version), "sector_identity_snapshot_mismatch")
        finished = datetime.fromisoformat(r["finished_at"])
        classified = date.fromisoformat(r["snapshot_day"])
        require(
            finished <= cutoff and classified <= observed,
            "sector_snapshot_not_visible",
        )
        staged = _bytes(job, "staged.json", 8 << 20)
        document, provenance, count = json.loads(staged)
        catalog = document["board_catalog"]
        artifact = Path(provenance["artifact"])
        digest = catalog["archive_sha256"]
        received = datetime.fromisoformat(document["received_at"])
        require(
            provenance == r["provenance"]
            and artifact.is_absolute()
            and ".." not in artifact.parts
            and artifact.name == source_version
            and artifact.parent.name == "sector-list"
            and document["originals"][str(artifact / "zhb.zip")] == digest
            and count == provenance["provider_requests"] == r["provider_requests"]
            and len(catalog["items"]) == r["rows"] == r["acquired_rows"]
            and document["classification_date"] == r["snapshot_day"]
            and received
            <= datetime.fromisoformat(provenance["normalized_at"])
            <= finished,
            _MISMATCH,
        )
        require(archive_sha256 in (None, digest), "sector_identity_archive_mismatch")
        raw, names, native = _archive(job, provenance, digest, catalog["items"])
        archive = replay_config(
            raw, source_version=source_version, archive_sha256=digest
        )
        identities = identities_from_archive(
            _rows(catalog),
            nodes=catalog["nodes"],
            archive_members=catalog["archive_members"],
            archive=archive,
            directory=names,
            view_evidence=(native, catalog["views"], catalog["native_industry"]),
        )
    except ContractError:
        raise
    except ValueError, KeyError, TypeError, AttributeError, OverflowError, IndexError:
        raise ContractError(_MISMATCH) from None

    # If a relational directory was mounted, a withdrawn/hidden publication
    # must not be made visible by the existence of an old retained receipt.
    available = finished
    if read_session is not None:
        with read_session() as reader:
            release, _ = reader.release(cutoff, observed, version)
            require(
                release is not None
                and release["version_id"] == version
                and release["available_at"] <= cutoff,
                "sector_snapshot_not_visible",
            )
            available = max(available, release["available_at"])
    return (
        identities,
        archive,
        dict(
            source_version=source_version,
            publication_request_id=publication,
            snapshot_id=version,
            staged_sha256=sha256(staged).hexdigest(),
            receipt_sha256=sha256(receipt).hexdigest(),
            classification_date=classified.isoformat(),
            received_at=received.isoformat(),
            finished_at=finished.isoformat(),
            available_at=available.isoformat(),
            search_as_of=cutoff.isoformat(),
        ),
    )


def read_board_identity(directory, *, search="", offset=0, limit=100, **selection):
    identities, _, metadata = read_board_snapshot(directory, **selection)
    return dict(
        **resolve_board(identities, search, offset=offset, limit=limit),
        **metadata,
    )
