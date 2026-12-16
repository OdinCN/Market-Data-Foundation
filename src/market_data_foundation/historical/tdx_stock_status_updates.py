"""Incremental, offline stock-status publications. No implicit I/O or roster edits.

The input is explicitly classified daily evidence, not a live exchange feed.
The original v1 bytes and sparse revisions are kept together so the exact
publication known at a historical cutoff is independent of today's file.

A change names action (add, correct or withdraw), kind (full_day, partial,
resume or delisted), market, instrument, ISO day, reason, available_at,
evidence and optional extras. Each proof carries path, url, sha256 and
received_at. Pass the active event_id as previous for corrections and
withdrawals. Absence from a source is never a withdrawal.

The evidence provider classifies the source. Receipt must precede or equal
availability, which must precede or equal publication. The caller binds the
resulting bytes and SHA together; this module never installs a binding.
"""

import json
import re
from copy import deepcopy
from datetime import date, timedelta
from functools import lru_cache
from hashlib import sha256
from typing import NamedTuple
from urllib.parse import urlsplit

from market_data_foundation.canonical.model import ContractError, instant, require
from market_data_foundation.historical.tdx_stock_exchange_status import (
    FORMAT,
    HISTORY,
    INVALID,
    SHANGHAI,
    _clock,
    _date,
    _digest,
    _document,
    _index,
)

_FIELDS = {"kind", "market", "instrument", "day", "evidence", "available_at"}
_CHANGED = "tdx_stock_status_revision_conflict"
_DIGEST = "tdx_stock_status_digest"


class StatusUpdate(NamedTuple):
    raw: bytes
    sha256: str
    differences: tuple[dict, ...]
    affected_weeks: tuple[tuple[int, str, date], ...]


def _encode(item):
    return (
        json.dumps(
            item,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        + "\n"
    ).encode()


def _sha(raw):
    return sha256(raw).hexdigest()


def _slot(event):
    key = event["market"], event["instrument"]
    # A delisting correction can move the endpoint. A partial halt, resumption
    # and full halt are competing classifications of one trading day.
    return key, None if event["kind"] == "delisted" else event["day"]


def _sources(row):
    require(type(row.get("extras", [])) is list, INVALID)
    return (row["evidence"], *row.get("extras", ()))


def _validate(event, published):
    market, instrument = event["market"], event["instrument"]
    day = _date(event["day"])
    available = _clock(event["available_at"])
    require(
        type(market) is int
        and market in (0, 1, 2)
        and re.fullmatch("[0-9]{6}", instrument)
        and event["kind"] in ("full_day", "partial", "resume", "delisted")
        and day <= published.astimezone(SHANGHAI).date()
        and available <= published,
        INVALID,
    )
    for proof in _sources(event):
        url = urlsplit(proof["url"])
        require(
            url.scheme == "https"
            and url.hostname
            and not url.username
            and isinstance(proof["path"], str)
            and proof["path"].strip()
            and _digest(proof["sha256"])
            and _clock(proof["received_at"]) <= available,
            INVALID,
        )


def _record(fields, parent, visible):
    record = {key: fields[key] for key in _FIELDS}
    if fields.get("extras"):
        record["extras"] = fields["extras"]
    return dict(record, event_id=_sha(_encode([parent, record])), visible_at=visible)


def _original(base):
    published, _, _ = _index(base)
    source = _document(base)
    parent = _sha(base)
    state = {}
    for kind, group in (("full_day", "suspensions"), ("delisted", "delisted")):
        for row in source[group]:
            # The offline writer takes a daily v1 baseline, not ambiguous
            # overlapping intervals or multiple delistings of one symbol.
            if kind == "full_day":
                require(row["start"] == row["end"], INVALID)
                day = row["start"]
            else:
                day = row["delist_date"]
            event = dict(row, kind=kind, day=day)
            _validate(event, published)
            key = _slot(event)
            require(key not in state, _CHANGED)
            state[key] = _record(event, parent, source["available_at"])
    return state


def _apply(state, batch, published):
    # Resolve references against the unchanged parent, never another row in
    # this batch. Reject two writers of the same fact, regardless of order.
    current = {row["event_id"]: row for row in state.values()}
    touched = set()
    for change in batch["changes"]:
        action = change["action"]
        require(action in ("add", "correct", "withdraw"), INVALID)
        fields = _FIELDS | {"action", "reason"}
        if action != "add":
            fields.add("previous")
        require(change.keys() - {"extras"} == fields, INVALID)
        require(isinstance(change["reason"], str) and change["reason"].strip(), INVALID)
        _validate(change, published)
        slot = _slot(change)
        before = slot
        if action != "add":
            old = current.get(change["previous"])
            require(old is not None, _CHANGED)
            before = _slot(old)
            require(
                before[0] == slot[0] and (before[1] is None) == (slot[1] is None),
                _CHANGED,
            )
            if action == "withdraw":
                require(
                    old["kind"] == change["kind"] and old["day"] == change["day"],
                    _CHANGED,
                )
        require(touched.isdisjoint((slot, before)), _CHANGED)
        touched.update((slot, before))
        if action != "add":
            del state[before]
        if action != "withdraw":
            require(slot not in state, _CHANGED)
            state[slot] = _record(change, batch["parent"], batch["published_at"])
    return touched


def _encode_history(base, batches):
    return _encode(dict(format=HISTORY, base=base.decode(), batches=batches))


def _parse(raw):
    body = _document(raw)
    if body["format"] == FORMAT:
        return raw, []
    require(
        body["format"] == HISTORY and type(body["batches"]) is list and body["batches"],
        INVALID,
    )
    return body["base"].encode(), body["batches"]


def _replay(raw, cutoff=None):
    base, batches = _parse(raw)
    state = _original(base)
    stamp = _clock(_document(base)["available_at"])
    head = _sha(base)
    seen = set()
    for index, batch in enumerate(batches, 1):
        published = _clock(batch["published_at"])
        require(
            batch["parent"] == head
            and published > stamp
            and batch["batch_id"] not in seen
            and type(batch["changes"]) is list
            and batch["changes"],
            _CHANGED,
        )
        if cutoff is not None and published > cutoff:
            break
        _apply(state, batch, published)
        seen.add(batch["batch_id"])
        stamp = published
        head = _sha(_encode_history(base, batches[:index]))
    else:
        require(head == _sha(raw), _DIGEST)
    return stamp, head, state


def _project(base, state):
    status = dict(
        format=FORMAT,
        available_at=_document(base)["available_at"],
        suspensions=[],
        delisted=[],
    )
    for record in state.values():
        kind = record["kind"]
        if kind not in ("full_day", "delisted"):
            continue
        row = {name: record[name] for name in ("market", "instrument", "evidence")}
        row["available_at"] = record["visible_at"]
        if kind == "full_day":
            status["suspensions"].append(
                dict(row, start=record["day"], end=record["day"])
            )
        else:
            status["delisted"].append(dict(row, delist_date=record["day"]))
    return _encode(status)


@lru_cache(maxsize=2)
def _projection(raw, stamp):
    base, _ = _parse(raw)
    published, head, state = _replay(raw, stamp)
    return (base if head == _sha(base) else _project(base, state)), published, head


def publication_at(raw, cutoff):
    """Select an immutable prefix, not the latest revision with a filtered time."""
    base, batches = _parse(raw)
    stamp = _clock(_document(base)["available_at"])
    for batch in batches:
        at = _clock(batch["published_at"])
        if at > cutoff:
            break
        stamp = at
    return _projection(raw, stamp)


def active_events(raw, *, expected_sha256, as_of):
    """Expose current event IDs for explicit correction / withdrawal."""
    instant(as_of)
    require(_sha(raw) == expected_sha256, _DIGEST)
    try:
        stamp, _, state = _replay(raw, as_of)
        return deepcopy(tuple(state.values())) if stamp <= as_of else ()
    except ContractError:
        raise
    except KeyError, TypeError, ValueError, AttributeError, IndexError:
        raise ContractError(INVALID) from None


def _meaning(state, symbol, day):
    ending = state.get((symbol, None))
    if ending and ending["day"] <= day:
        return "delisted"
    event = state.get((symbol, day))
    if event and event["kind"] == "full_day":
        return "full_day"
    return "unconfirmed"


def _differences(before, after, touched, sessions):
    changes, weeks = [], set()
    for symbol in sorted({slot[0] for slot in touched}):
        for day in sorted(sessions):
            when = day.isoformat()
            old = _meaning(before, symbol, when)
            new = _meaning(after, symbol, when)
            if old != new:
                weeks.add((*symbol, day - timedelta(days=day.weekday())))
                changes.append(
                    dict(
                        market=symbol[0],
                        instrument=symbol[1],
                        day=when,
                        before=old,
                        after=new,
                    )
                )
    return tuple(changes), tuple(sorted(weeks))


def _verify_sources(changes, sources):
    hashes = {}
    for change in changes:
        for proof in _sources(change):
            path = proof["path"]
            if path not in hashes:
                hashes[path] = _sha(sources[path])
            require(hashes[path] == proof["sha256"].lower(), _DIGEST)


def apply_status_batch(
    raw, *, expected_sha256, batch_id, published_at, changes, sources, sessions
):
    """Build a next immutable file in memory, or return the same bytes on replay.

    Supply original bytes keyed by evidence path; paths and URLs are metadata,
    never read or fetched here. Supply the complete ordered sessions of the
    horizon being audited; lifecycle impacts are reported within that horizon.
    """
    require(_sha(raw) == expected_sha256, _DIGEST)
    instant(published_at)
    require(
        isinstance(batch_id, str) and batch_id.strip() and type(changes) is list,
        INVALID,
    )
    try:
        base, batches = _parse(raw)
        previous, head, before = _replay(raw)
        unchanged = StatusUpdate(raw, head, (), ())
        for batch in batches:
            if batch["batch_id"] == batch_id:
                require(_encode(batch["changes"]) == _encode(changes), _CHANGED)
                _verify_sources(changes, sources)
                return unchanged
        if not changes:
            return unchanged
        require(published_at > previous, _CHANGED)
        days = tuple(sessions)
        require(
            days
            and all(type(d) is date for d in days)
            and tuple(sorted(set(days))) == days,
            INVALID,
        )
        batch = dict(
            batch_id=batch_id,
            published_at=published_at.isoformat(),
            parent=head,
            changes=changes,
        )
        after = before.copy()
        touched = _apply(after, batch, published_at)
        dates = {d.isoformat() for d in days}
        require(all(day is None or day in dates for _, day in touched), INVALID)
        _verify_sources(changes, sources)
        delta, weeks = _differences(before, after, touched, days)
        result = _encode_history(base, [*batches, batch])
        return StatusUpdate(result, _sha(result), delta, weeks)
    except ContractError:
        raise
    except KeyError, TypeError, ValueError, AttributeError, IndexError:
        raise ContractError(INVALID) from None
