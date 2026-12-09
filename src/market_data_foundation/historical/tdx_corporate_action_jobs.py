"""Explicit, resumable GetGbbq acquisition over one published A-share roster."""

import fcntl
import json
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_p0_jobs import MARKETS, atomic
from market_data_foundation.historical.tdx_p0_roster import a_share, lifecycle
from market_data_foundation.historical.tdx_p0_source import classify, encoded
from market_data_foundation.storage.tdx_corporate_actions import (
    publish_retained,
    source_snapshot,
)

_STATES = ("with_events", "no_events", "failed", "unattempted")


def _timestamp(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _run_directory(state_dir, run_id):
    require(str(UUID(run_id)) == run_id, "getgbbq_batch_run_id")
    return Path(state_dir) / run_id


def _freeze_roster(store, snapshot_id, cutoff):
    roster = store.universe(snapshot_id=snapshot_id, as_of=cutoff)
    require(
        roster is not None and roster["snapshot_id"] == snapshot_id,
        "getgbbq_roster_unavailable",
    )
    details = roster["details"]
    markets = details["markets"]
    require(
        len(markets) == len(MARKETS)
        and {row["market"] for row in markets} == set(MARKETS)
        and all(
            row["state"] == "COMPLETE"
            and row.get("enumeration") != "EXCHANGE_KNOWN_MEMBERS_PARTIAL"
            for row in markets
        ),
        "getgbbq_roster_incomplete",
    )
    observed_at = _timestamp(roster["observed_at"])
    available_at = _timestamp(roster["available_at"])
    roster_day = (
        date.fromisoformat(details["valid_through"])
        if details.get("valid_through")
        else observed_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
    )
    require(
        available_at <= cutoff
        and roster_day <= cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date(),
        "getgbbq_roster_unavailable",
    )
    members = {}
    for row in roster["members"]:
        market, instrument = row["market"], row["instrument"]
        require(
            type(market) is int and market in MARKETS and a_share(market, instrument),
            "getgbbq_roster_member_identity",
        )
        if lifecycle(row, roster_day) in {"NOT_YET_LISTED", "DELISTED_OR_TERMINATED"}:
            continue
        key = f"{market}-{instrument}"
        require(key not in members, "getgbbq_roster_duplicate")
        member = {"market": market, "instrument": instrument, "name": row["name"]}
        if market == 2 and row["evidence"].get("old_code"):
            member["old_code"] = row["evidence"]["old_code"]
        members[key] = member
    require(
        {member["market"] for member in members.values()} == set(MARKETS),
        "getgbbq_roster_empty_market",
    )
    require(
        all(
            f"2-{member['old_code']}" not in members
            for member in members.values()
            if "old_code" in member
        ),
        "getgbbq_roster_beijing_alias_conflict",
    )
    return {
        "snapshot_id": snapshot_id,
        "cutoff": cutoff.isoformat(),
        "roster_day": roster_day.isoformat(),
        "observed_at": observed_at.isoformat(),
        "available_at": available_at.isoformat(),
        "markets": {
            MARKETS[row["market"]]: {
                "enumeration": row.get("enumeration"),
                "official_reconciliation": details.get("official_reconciliation"),
            }
            for row in markets
        },
        "members": dict(sorted(members.items())),
    }


def _load(path):
    return json.loads(path.read_bytes())


def getgbbq_batch_coverage(state_dir, run_id):
    """Read stored outcomes, including unattempted symbols after interruption."""
    directory = _run_directory(state_dir, run_id)
    roster_bytes = (directory / "frozen-roster.json").read_bytes()
    roster = json.loads(roster_bytes)
    markets = {
        market: dict(evidence, denominator=0, **dict.fromkeys(_STATES, 0))
        for market, evidence in roster["markets"].items()
    }
    securities = []
    for key, member in roster["members"].items():
        path = directory / "steps" / f"{key}.json"
        result = _load(path) if path.exists() else {"state": "unattempted"}
        counts = markets[MARKETS[member["market"]]]
        counts["denominator"] += 1
        counts[result["state"]] += 1
        securities.append(dict(member, **result))
    return {
        "run_id": run_id,
        "roster_snapshot_id": roster["snapshot_id"],
        "roster_sha256": sha256(roster_bytes).hexdigest(),
        "roster_cutoff": roster["cutoff"],
        "roster_day": roster["roster_day"],
        "roster_observed_at": roster["observed_at"],
        "roster_available_at": roster["available_at"],
        "markets": markets,
        "securities": securities,
    }


def _run_security(directory, key, member, source, db, schema):
    path = directory / "steps" / f"{key}.json"
    step = _load(path) if path.exists() else {}
    if step.get("state") in {"with_events", "no_events"}:
        return

    market, instrument = member["market"], member["instrument"]
    attempt = step.get("attempts", 0)
    raw_path = directory / "raw" / f"{key}.{attempt}.json"
    stage = "checkpoint"
    try:
        needs_request = step.get("stage") == "validation" or not raw_path.exists()
        if needs_request:
            require("version" not in step, "getgbbq_checkpoint_evidence_missing")
            attempt += 1
            raw_path = directory / "raw" / f"{key}.{attempt}.json"
            stage = "request"
            step = {
                "state": "failed",
                "attempts": attempt,
                "raw_file": str(raw_path.relative_to(directory)),
                "stage": stage,
                "classification": "interrupted",
            }
            atomic(path, step)
            outcome = source.request("GetGbbq", market, code=instrument)
            row = outcome["row"]
            digest = sha256(encoded(row)).hexdigest()
            require(digest == outcome["sha256"], "getgbbq_batch_source_digest")
            step["raw_sha256"] = digest
            atomic(path, step)
            atomic(raw_path, row)
        stage = "checkpoint"
        raw = raw_path.read_bytes()
        require(
            sha256(raw).hexdigest() == step["raw_sha256"],
            "getgbbq_checkpoint_digest",
        )
        stage = "validation"
        snapshot = source_snapshot(
            {
                "row": json.loads(raw),
                "sha256": step["raw_sha256"],
                "path": str(raw_path),
            },
            market,
            instrument,
        )
        stage = "publish"
        step.update(
            stage=stage,
            classification="interrupted",
            event_count=snapshot.event_count,
            version=snapshot.version_id,
        )
        atomic(path, step)
        publish_retained(db, schema, snapshot)
    except Exception as error:
        step.update(state="failed", stage=stage, classification=classify(error))
    else:
        step["state"] = "with_events" if snapshot.event_count else "no_events"
        step.pop("stage", None)
        step.pop("classification", None)
    atomic(path, step)


def run_getgbbq_batch(
    *, store, source, db, schema, run_id, snapshot_id, state_dir, as_of=None
):
    """Run one explicit pinned roster batch; successful securities stay checkpointed."""
    require(isinstance(snapshot_id, str) and snapshot_id, "getgbbq_roster_id")
    require(
        as_of is None or isinstance(as_of, datetime) and as_of.utcoffset() is not None,
        "getgbbq_roster_cutoff",
    )
    directory = _run_directory(state_dir, run_id)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        frozen = directory / "frozen-roster.json"
        if frozen.exists():
            roster = _load(frozen)
            require(
                roster["snapshot_id"] == snapshot_id
                and (as_of is None or _timestamp(roster["cutoff"]) == as_of),
                "getgbbq_roster_changed",
            )
        else:
            roster = _freeze_roster(store, snapshot_id, as_of or datetime.now(UTC))
            atomic(frozen, roster)
        (directory / "steps").mkdir(exist_ok=True)
        (directory / "raw").mkdir(exist_ok=True)
        for key, member in roster["members"].items():
            _run_security(directory, key, member, source, db, schema)
        return getgbbq_batch_coverage(state_dir, run_id)
