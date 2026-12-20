"""Immutable, content-addressed read deliveries; no storage or I/O.

A full package is split at actual endpoint dates and then at stock identities.
The delta contains only changed entries. A reader obtains a new value after
the declared parent, all operations and the target have been checked.
"""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal

from market_data_foundation.canonical.model import require

FORMAT = "mdf.after-close.equities/1"
DELTA = FORMAT + "/delta"


def serial(value):
    if isinstance(value, datetime):
        require(value.utcoffset() is not None, "after_close_naive_time")
        return value.astimezone(UTC).isoformat()
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(type(value).__name__)


def wire(value):
    """Use a stable representation for database values and for JSON round trips."""
    return json.loads(json.dumps(value, default=serial, allow_nan=False))


def digest(value):
    blob = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return hashlib.sha256(blob).hexdigest()


def _seal(body):
    return dict(body, id=digest(body))


def _check(value, fmt):
    require(
        isinstance(value, dict) and value.get("format") == fmt, "after_close_format"
    )
    fields = {k: v for k, v in value.items() if k != "id"}
    require(value.get("id") == digest(fields), "after_close_damaged")


def _check_links(meta, parts):
    required = {key for key in meta["days"]}
    require(required == set(meta["anchors"]), "after_close_missing_research_day")
    for anchors in meta["anchors"].values():
        required.update(
            anchors[key] for key in ("previous", "previous_week") if anchors[key]
        )
    require(required == set(parts), "after_close_missing_or_extra_endpoint")


def _receipt(result, source_snapshot, last_delta=None):
    detail = dict(source_snapshot=source_snapshot, last_delta=last_delta)
    result["receipt"] = dict(detail, check=digest([result["id"], detail]))
    return result


def package(meta, parts, source_snapshot=None):
    _check_links(meta, parts)
    return _receipt(
        _seal({"format": FORMAT, "meta": meta, "segments": parts}), source_snapshot
    )


def verify(value):
    require(
        isinstance(value, dict) and isinstance(value.get("receipt"), dict),
        "after_close_receipt",
    )
    _check({k: v for k, v in value.items() if k != "receipt"}, FORMAT)
    receipt = dict(value["receipt"])
    check = receipt.pop("check", None)
    require(check == digest([value["id"], receipt]), "after_close_receipt")
    _check_links(value["meta"], value["segments"])


def difference(parent, target, *, reused, rechecked):
    """One operation per changed row; no tombstone implied by a missing packet."""
    verify(parent)
    verify(target)
    segments = {}
    previous, following = parent["segments"], target["segments"]
    for day in sorted(previous.keys() | following.keys()):
        old, new = previous.get(day), following.get(day)
        if new is None:
            segments[day] = {"drop": True}
            continue
        if old is new or old == new:
            continue
        old_rows = old["rows"] if old is not None else {}
        rows = new["rows"]
        change = {}
        if old is None or old["header"] != new["header"]:
            change["header"] = new["header"]
        changed = {k: v for k, v in rows.items() if old_rows.get(k) != v}
        removed = sorted(old_rows.keys() - rows.keys())
        if changed:
            change["upsert"] = changed
        if removed:
            change["remove"] = removed
        segments[day] = change
    return _seal(
        dict(
            format=DELTA,
            parent=parent["id"],
            target=target["id"],
            source_snapshot=target["receipt"]["source_snapshot"],
            meta=target["meta"],
            segments=segments,
            read_window=dict(reused=sorted(reused), rechecked=sorted(rechecked)),
        )
    )


def apply(parent, delta):
    """Verify before exposing the new package; repeat/lost-reply is a no-op.

    Keep transport to trusted parties: IDs detect accidental corruption or a
    wrong base, not deliberate replacement of an entire self-consistent chain.
    """
    verify(parent)
    _check(delta, DELTA)
    if parent["id"] == delta["target"] and (
        parent["receipt"]["last_delta"] == delta["id"]
        or parent["id"] == delta["parent"]
    ):
        return deepcopy(parent)
    require(parent["id"] == delta["parent"], "after_close_wrong_parent")
    candidate = deepcopy(parent["segments"])
    for day, change in delta["segments"].items():
        if change == {"drop": True}:
            require(day in candidate, "after_close_missing_endpoint")
            del candidate[day]
            continue
        require(
            isinstance(change, dict)
            and bool(change)
            and not change.keys() - {"header", "upsert", "remove"},
            "after_close_bad_change",
        )
        if day not in candidate:
            require("header" in change, "after_close_missing_endpoint")
            candidate[day] = {"rows": {}}
        target = candidate[day]
        if "header" in change:
            target["header"] = deepcopy(change["header"])
        removed, upsert = change.get("remove", []), change.get("upsert", {})
        require(
            isinstance(removed, list)
            and len(set(removed)) == len(removed)
            and isinstance(upsert, dict)
            and not set(removed).intersection(upsert)
            and set(removed) <= target["rows"].keys(),
            "after_close_bad_operation",
        )
        for key in removed:
            del target["rows"][key]
        target["rows"].update(deepcopy(upsert))
    result = package(deepcopy(delta["meta"]), candidate)
    require(result["id"] == delta["target"], "after_close_target_mismatch")
    return _receipt(result, delta["source_snapshot"], last_delta=delta["id"])
