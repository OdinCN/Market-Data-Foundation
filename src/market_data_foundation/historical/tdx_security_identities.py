"""Read-only, dated comparison of the standard directory and retained catalogs."""

import json
import re
from datetime import datetime, time
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from market_data_foundation.candidates.tdx_security_directory.schema import (
    PAGE_SIZE,
    Exchange,
    category_hints,
)
from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical import index_roster_contract, tdx_roster
from market_data_foundation.historical.tdx_p0_roster import lifecycle
from market_data_foundation.historical.tdx_roster_verification import (
    SOURCE_BINDING,
    receipt_time,
)

BJT = ZoneInfo("Asia/Shanghai")
MARKETS = (Exchange.SZ, Exchange.SH, Exchange.BJ)
ASSETS = ("stock", "etf", "index")


def _key(market, code):
    require(
        type(market) is int
        and market in range(3)
        and isinstance(code, str)
        and re.fullmatch(r"[0-9]{6}", code),
        "tdx_identity_key",
    )
    return market, code


def _page(root, proof, market, day, cutoff):
    # A publication may refer only to its own runtime's retained request.
    path = Path(proof["path"])
    require(
        path.resolve().parent == root
        and not path.is_symlink()
        and re.fullmatch(r"[a-f0-9]{32}\.json", path.name),
        "tdx_identity_proof_path",
    )
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == proof["sha256"], "tdx_directory_digest")
    value = json.loads(raw)
    req = value["request"]
    observed = receipt_time(value["received_at"])
    require(
        value["classification"] == "retained_raw"
        and req["market"] == market
        and req["id"] == path.stem
        and observed <= cutoff
        and observed.astimezone(BJT).date() == day,
        "tdx_identity_receipt",
    )
    return req, value["source_projection"], value["received_at"]


def _directory(snapshot, directory, day, cutoff):
    details = snapshot["details"]
    producer = details["producer"]
    job = producer["request_id"]
    raw = Path(directory).resolve() / "raw"
    root = raw / job
    require(
        producer["source_binding"] == SOURCE_BINDING
        and re.fullmatch(r"[a-zA-Z0-9_-]+", job)
        and root.resolve() == root
        and root.parent == raw,
        "tdx_identity_producer",
    )
    steps = details.get("directory_snapshot", details)["markets"]
    require(
        len(steps) == 3 and {s["market"] for s in steps} == {0, 1, 2},
        "tdx_directory_incomplete",
    )
    rows, markets = {}, []
    for step in sorted(steps, key=lambda s: s["market"]):
        m = step["market"]
        require(step["state"] == "COMPLETE", "tdx_directory_incomplete")
        offset, count, pages, terminal = 0, None, [], False
        for i, proof in enumerate(step["evidence"]):
            req, data, observed = _page(root, proof, m, day, cutoff)
            if m < 2 and i == 0:
                require(
                    req["operation"] == "GetCount"
                    and req["start"] == 0
                    and req["count"] == 0,
                    "tdx_directory_count",
                )
                count = data["Count"]
                continue
            items = data["List"] or []
            require(
                not terminal
                and req["start"] == offset
                and req["operation"] == ("GetBJDirectory" if m == 2 else "GetCode")
                and req["count"] == (0 if m == 2 else PAGE_SIZE)
                and (m == 2 or len(items) <= PAGE_SIZE)
                and len(items) == data["Count"],
                "tdx_directory_page_scope",
            )
            for item in items:
                key = _key(m, item["Code"])
                require(key not in rows, "tdx_directory_duplicate")
                rows[key] = (item["Name"], len(pages))
            pages.append(
                dict(
                    start=offset,
                    count=len(items),
                    received_at=observed,
                    sha256=proof["sha256"],
                )
            )
            offset += len(items)
            terminal = m == 2 or len(items) < PAGE_SIZE
        require(
            terminal
            and offset == step["offset"]
            and (m == 2 or offset == count == step["count"]),
            "tdx_directory_total_drift",
        )
        markets.append(
            dict(
                market=m,
                get_count=count,
                directory_count=offset,
                count_sha256=step["evidence"][0]["sha256"] if m < 2 else None,
                pages=pages,
            )
        )
    return rows, dict(state="VERIFIED", request_id=job, markets=markets)


def _available(release, day, cutoff):
    if release is None:
        return "MISSING"
    available = receipt_time(release["available_at"])
    require(available <= cutoff, "tdx_identity_after_cutoff")
    return "VISIBLE" if available.astimezone(BJT).date() == day else "PRIOR_RELEASE"


def _stocks(store, snapshot, day, cutoff):
    if not snapshot or snapshot["details"].get("roster_kind") != "exchange_lifecycle":
        return {}, dict(state="MISSING")
    changes = store.name_changes(day, cutoff, None)
    rows = {}
    for member in snapshot["members"]:
        key = _key(member["market"], member["instrument"])
        require(key not in rows, "tdx_identity_stock_duplicate")
        ev = member["evidence"]
        listed = ev.get("listing_date")
        names = [
            {
                k: entry.get(k)
                for k in ("effective_date", "old_name", "new_name", "raw_sha256")
            }
            for entry in changes.get(key, ())
            if entry["effective_date"] <= day
            and (not listed or entry["effective_date"].isoformat() >= listed)
        ]
        rows[key] = dict(
            stock_name=ev.get("exchange_name", member["name"]),
            stock_status=lifecycle(member, day),
            old_code=ev.get("old_code"),
            listing_date=listed,
            delist_date=ev.get("delist_date"),
            valid_through=ev.get("valid_through"),
            name_changes=sorted(
                names,
                key=lambda n: (
                    n["effective_date"],
                    n["old_name"],
                    n["new_name"],
                    n["raw_sha256"] or "",
                ),
            ),
        )
    # COMPLETE is the import job's status, not necessarily a current census.
    # A skipped venue and a partial Beijing refresh can both have that state.
    markets = {}
    for scope in snapshot["details"]["markets"]:
        m = scope["market"]
        require(m in range(3) and m not in markets, "tdx_identity_census_market")
        markets[m] = {
            k: scope.get(k)
            for k in (
                "market",
                "state",
                "enumeration",
                "enumeration_from",
                "enumeration_through",
                "current_count",
            )
        }
    return rows, dict(
        state=_available(snapshot, day, cutoff),
        markets=[markets.get(m) for m in range(3)],
        version=snapshot["snapshot_id"],
        available_at=snapshot["available_at"],
        valid_through=snapshot["details"].get("valid_through"),
        members=len(rows),
        active=sum(r["stock_status"] == "ACTIVE" for r in rows.values()),
    )


def _funds(session, day, cutoff):
    from market_data_foundation.historical.fund_roster import project

    if session is None:
        return {}, dict(state="UNBOUND")
    with session() as reader:
        release, members, method = reader.store.funds(cutoff, None)
    if not release:
        return {}, dict(state="MISSING")
    rows = {}
    for original in members:
        member = project(original, cutoff)
        key = _key(member["market"], member["instrument"])
        require(key[0] < 2 and key not in rows, "tdx_identity_fund_key")
        rows[key] = dict(
            fund_name=member["name"],
            category=member.get("category"),
            fund_type=member.get("fund_type"),
        )
    return rows, dict(
        state=_available(release, day, cutoff),
        version=release["version"],
        available_at=release["available_at"],
        method=method,
        markets=[0, 1],
        members=len(rows),
        etf=sum(r["category"] == r["fund_type"] == "ETF" for r in rows.values()),
    )


def _indices(session, day, cutoff):
    if session is None:
        return {}, dict(state="UNBOUND")
    with session() as reader:
        release = reader.select(cutoff, None, projection="summary")
        if not release:
            return {}, dict(state="MISSING")
        version = release["version_identity"]
        members = reader.legacy_directory_rows(
            dict(vid=version, cutoff=cutoff, upper="none")
        )
    rows = {}
    unbound = extended = sectors = 0
    for member in members:
        if member.get("quote_channel") != "standard":
            if member.get("quote_channel") is None:
                unbound += 1
            else:
                extended += 1
            continue
        key = _key(member["market"], member["instrument"])
        require(
            key not in rows and member.get("quote_market", key[0]) == key[0],
            "tdx_identity_index_key",
        )
        status = index_roster_contract.decorate(member)["identity_status"]
        sectors += status == "TDX_LOCAL_SERIES"
        rows[key] = dict(
            index_name=member["name"],
            security_id=member["security_id"],
            index_status=status,
            official_ids=sorted(
                {r["official_id"] for r in member.get("official_identities", ())}
            ),
        )
    return rows, dict(
        state=_available(release, day, cutoff),
        version=version,
        available_at=release["available_at"],
        members=len(members),
        standard=len(rows),
        sector=sectors,
        unbound=unbound,
        extended=extended,
        has_official_series=release["has_official_series"],
    )


def _item(key, directory, stocks, funds, indices, available):
    market, code = key
    name, page = directory.get(key, (None, None))
    hints = category_hints(MARKETS[market], code) if page is not None else ()
    sdk = ["stock" if h == "a_share" else h.value for h in hints if h != "sector_index"]
    row = dict(
        market=market,
        instrument=code,
        directory_name=name,
        directory_page=page,
        category_hints=list(hints),
        stock_name=None,
        stock_status=None,
        name_changes=[],
        fund_name=None,
        category=None,
        fund_type=None,
        index_name=None,
        security_id=None,
        index_status=None,
        official_ids=[],
    )
    for catalog in (stocks, funds, indices):
        if key in catalog:
            row.update(catalog[key])
    assets = []
    if row["stock_status"] == "ACTIVE":
        assets.append("stock")
    if row["category"] == row["fund_type"] == "ETF":
        assets.append("etf")
    sector = row["index_status"] == "TDX_LOCAL_SERIES"
    if key in indices and not sector:
        assets.append("index")
    conflicts = []
    if "sector_index" in hints or sector:
        conflicts.append("sector_index_overlap")
    if key in funds and "etf" not in assets and "etf" in sdk:
        conflicts.append("non_etf_fund")
    if len(assets) > 1 or (assets and sdk and assets != sdk):
        conflicts.append("asset_mismatch")
    if "stock" in sdk and row["stock_status"] in (
        "DELISTED_OR_TERMINATED",
        "NOT_YET_LISTED",
    ):
        conflicts.append("outside_listing_interval")

    # No page, unbound reader, stale release or unknown lifecycle is not
    # evidence of absence. Never give an unobserved market a zero difference.
    compared = available[market]
    unverified = []
    for asset in ASSETS:
        if asset not in sdk and asset not in assets:
            continue
        if asset == "stock":
            # An individually dated, active member can still be compared
            # against a verified directory when its venue lacks a full census.
            if row["stock_status"] == "ACTIVE" and directory:
                continue
            if row["stock_status"] == "UNKNOWN":
                unverified.append(asset)
                continue
        if asset not in compared:
            unverified.append(asset)
    row.update(
        sdk_assets=sdk,
        catalog_assets=assets,
        conflicts=conflicts,
        sdk_only=[x for x in sdk if x not in assets and x not in unverified],
        catalog_only=[x for x in assets if x not in sdk and x not in unverified],
        uncompared=unverified,
    )
    return row


def _snapshot(coverage, *catalogs):
    # Bind the cut, eligibility and retained file digests. History can be
    # enriched independently of a version, so bind also the compared fields.
    digest = sha256()
    for part in (coverage, *(sorted(c.items()) for c in catalogs)):
        digest.update(
            json.dumps(part, sort_keys=True, default=str, ensure_ascii=False).encode()
        )
    return digest.hexdigest()


def identities(
    runtime,
    day,
    cutoff,
    *,
    fund_session=None,
    index_session=None,
    market=None,
    instrument=None,
    asset=None,
    difference=None,
    snapshot_id=None,
    offset=0,
    limit=100,
):
    """Compare per-market and code, not by prefix alone or code without exchange."""
    instant(cutoff)
    require(day <= cutoff.astimezone(BJT).date(), "tdx_identity_day")
    require(
        market in (None, 0, 1, 2)
        and asset in (None, *ASSETS)
        and (instrument is None or re.fullmatch(r"[0-9]{6}", instrument))
        and difference in (None, "sdk_only", "catalog_only", "conflicts", "uncompared"),
        "tdx_identity_filter",
    )
    require(
        0 <= offset and 1 <= limit <= 1000 and (not offset or snapshot_id),
        "tdx_identity_page",
    )
    # Later publications may not supply today's name to yesterday's directory.
    cutoff = min(cutoff, datetime.combine(day, time.max, BJT)).astimezone(BJT)
    snapshot, facts, publication = tdx_roster.query_publication(
        runtime.store,
        day,
        as_of=cutoff,
        with_directory=True,
    )
    raw_dir = getattr(runtime.options, "directory", None)
    directory = {}
    receipt = dict(state="MISSING")
    if facts["directory_observed_day"] == day.isoformat():
        if raw_dir is None:
            receipt = dict(state="UNBOUND")
        elif not publication["details"].get("producer"):
            receipt = dict(state="UNVERIFIED_ORIGIN")
        else:
            _available(publication, day, cutoff)
            directory, receipt = _directory(
                publication, raw_dir, day, receipt_time(publication["available_at"])
            )
    receipt.update(
        version=facts["directory_snapshot_id"],
        observed_day=facts["directory_observed_day"],
        available_at=facts["directory_available_at"],
    )
    stocks, stock = _stocks(runtime.store, snapshot, day, cutoff)
    funds, fund = _funds(fund_session, day, cutoff)
    indices, index = _indices(index_session, day, cutoff)
    available = []
    for m in range(3):
        scopes = []
        if receipt["state"] == "VERIFIED":
            census = stock["markets"][m] if "markets" in stock else None
            if (
                census
                and census["state"] == "COMPLETE"
                and census["enumeration"]
                in ("EXCHANGE_CURRENT", "EXCHANGE_CURRENT_AND_TERMINATED")
                and (census["enumeration_from"] or day.isoformat()) <= day.isoformat()
                and (census["enumeration_through"] or "") >= day.isoformat()
                and (stock["valid_through"] or "") >= day.isoformat()
            ):
                scopes.append("stock")
            if m < 2 and fund["state"] == "VISIBLE":
                scopes.append("etf")
            if index["state"] == "VISIBLE":
                scopes.append("index")
        available.append(scopes)
    coverage = dict(
        directory=receipt,
        stock=stock,
        fund=fund,
        index=index,
        comparable_by_market=available,
    )
    filters = dict(
        market=market, instrument=instrument, asset=asset, difference=difference
    )
    identity = _snapshot([day, cutoff, coverage, filters], stocks, funds, indices)
    require(
        snapshot_id is None or snapshot_id == identity, "tdx_identity_snapshot_drift"
    )
    keys = sorted(directory.keys() | stocks.keys() | funds.keys() | indices.keys())
    items, total = [], 0
    for key in keys:
        if (market is not None and market != key[0]) or (
            instrument is not None and instrument != key[1]
        ):
            continue
        if not asset and not difference and not (offset <= total < offset + limit):
            total += 1
            continue
        row = _item(key, directory, stocks, funds, indices, available)
        if (
            asset
            and asset not in row["sdk_assets"]
            and asset not in row["catalog_assets"]
        ):
            continue
        if difference and (
            not row[difference]
            or (asset and difference != "conflicts" and asset not in row[difference])
        ):
            continue
        if offset <= total < offset + limit:
            items.append(row)
        total += 1
    return dict(
        day=day,
        as_of=cutoff,
        snapshot_id=identity,
        coverage=coverage,
        filters=filters,
        provider_requests=0,
        offset=offset,
        limit=limit,
        total=total,
        items=items,
    )
