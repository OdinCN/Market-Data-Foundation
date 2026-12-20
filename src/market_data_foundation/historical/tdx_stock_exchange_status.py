"""Point-in-time stock exchange facts from a digest-bound publication."""

import json
import os
import re
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from market_data_foundation.canonical.model import ContractError, instant, require

FORMAT = "mdf.stock.exchange.v1"
HISTORY = "mdf.stock.exchange.history.v1"
INVALID = "tdx_stock_status_invalid"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value)


def _clock(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() is not None, INVALID)
    return stamp


def _date(value):
    day = date.fromisoformat(value)
    require(day.isoformat() == value, INVALID)
    return day


def _object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), INVALID)
    return result


@lru_cache(maxsize=4)
def _document(raw):
    return json.loads(raw, object_pairs_hook=_object)


@lru_cache(maxsize=2)  # Retain both sides of a verified correction.
def _index(raw):
    """Cache only validated facts, never the result for a particular cutoff."""
    document = _document(raw)
    require(document["format"] == FORMAT, INVALID)
    published = _clock(document["available_at"])
    suspensions, delisted = defaultdict(list), defaultdict(set)
    for kind in ("suspensions", "delisted"):
        require(type(document[kind]) is list, INVALID)
        for event in document[kind]:
            market, instrument = key = event["market"], event["instrument"]
            require(
                type(market) is int
                and market in (0, 1, 2)
                and re.fullmatch(r"[0-9]{6}", instrument),
                INVALID,
            )
            proof = event["evidence"]
            url = urlsplit(proof["url"])
            require(
                url.scheme == "https"
                and bool(url.hostname)
                and isinstance(proof["path"], str)
                and bool(proof["path"].strip())
                and _digest(proof["sha256"]),
                INVALID,
            )
            available = _clock(event["available_at"])
            require(_clock(proof["received_at"]) <= available, INVALID)
            visible_at = max(published, available)
            if kind == "suspensions":
                start, end = _date(event["start"]), _date(event["end"])
                require(start <= end, INVALID)
                suspensions[key].append((start, end, visible_at))
            else:
                day = _date(event["delist_date"])
                delisted[key].add((day, visible_at))
    return (
        published,
        MappingProxyType({k: tuple(v) for k, v in suspensions.items()}),
        MappingProxyType({k: frozenset(v) for k, v in delisted.items()}),
    )


class ExchangeStatus:
    def __init__(self, raw, cutoff):
        if _document(raw)["format"] == HISTORY:
            from .tdx_stock_status_updates import publication_at

            view, self.published_at, self.sha256 = publication_at(raw, cutoff)
            _, self._suspensions, self._delisted = _index(view)
        else:
            self.published_at, self._suspensions, self._delisted = _index(raw)
            self.sha256 = sha256(raw).hexdigest()
        self._raw = raw
        self._cutoff = cutoff
        self._today = cutoff.astimezone(SHANGHAI).date()

    def revised_week(self, since, sessions):
        """Compare the two verified prefixes, not the raw reported event dates."""
        if _document(self._raw)["format"] != HISTORY or self.published_at <= since:
            return None
        old = ExchangeStatus(self._raw, since)
        keys = {
            key
            for previous, current in zip(
                old.visibility_key(sessions), self.visibility_key(sessions), strict=True
            )
            for key, _ in set(previous) ^ set(current)
        }
        return (old, keys) if keys else None

    def visibility_key(self, sessions=None):
        """Stable on a clock tick, different across a material visibility edge."""
        if sessions is None:
            # The file digest binds all values. The active visibility frontier
            # and clipped endpoints distinguish different views of that file.
            return (
                self.sha256,
                self._today.isoformat(),
                max(
                    (
                        clock.astimezone(UTC).isoformat()
                        for values in self._suspensions.values()
                        for _, _, clock in values
                        if clock <= self._cutoff
                    ),
                    default=None,
                ),
                max(
                    (
                        clock.astimezone(UTC).isoformat()
                        for values in self._delisted.values()
                        for _, clock in values
                        if clock <= self._cutoff
                    ),
                    default=None,
                ),
            )
        days = set(sessions)
        # Only actual facts effective for these sessions bind a new publication.
        return (
            sorted(
                (key, day.isoformat())
                for key, facts in self._suspensions.items()
                for first, last, clock in facts
                if clock <= self._cutoff
                and first <= sessions[-1]
                and last >= sessions[0]
                for day in days
                if first <= day <= min(last, self._today)
            ),
            sorted(
                (key, day.isoformat())
                for key, facts in self._delisted.items()
                for day, clock in facts
                if day <= min(sessions[-1], self._today) and clock <= self._cutoff
            ),
        )

    def next_change(self, sessions):
        """First later instant at which this file can change this week's facts."""
        clocks = (
            (day, stamp)
            for entries in self._suspensions.values()
            for start, end, stamp in entries
            for day in sessions
            if start <= day <= end
        )
        ends = (
            (day, stamp)
            for entries in self._delisted.values()
            for day, stamp in entries
            if day <= sessions[-1]
        )
        edges = (
            max(stamp, datetime.combine(day, datetime.min.time(), SHANGHAI))
            for pairs in (clocks, ends)
            for day, stamp in pairs
        )
        change = min((t for t in edges if t > self._cutoff), default=None)
        return change.astimezone(UTC).isoformat() if change else None

    def suspensions(self, key, start, end):
        return [
            dict(
                format=FORMAT,
                start=first.isoformat(),
                end=min(last, self._today).isoformat(),
                available_at=clock.isoformat(),
            )
            for first, last, clock in self._suspensions.get(key, ())
            if clock <= self._cutoff
            and first <= min(end, self._today)
            and min(last, self._today) >= start
        ]

    @property
    def has_delistings(self):
        return any(
            day <= self._today and clock <= self._cutoff
            for entries in self._delisted.values()
            for day, clock in entries
        )

    def lifecycle(self, key, evidence, rows=()):
        """Use an unambiguous endpoint for the retained listing episode."""
        dates = self._delisted.get(key)
        if not dates:
            return evidence
        listed = (evidence or {}).get("listing_date") or ""
        candidates = {
            day.isoformat()
            for day, clock in dates
            if day <= self._today and clock <= self._cutoff and day.isoformat() > listed
        }
        if len(candidates) != 1:
            return evidence
        (day,) = candidates
        # Positive activity after an endpoint makes the listing episode ambiguous.
        if any(
            str(row["trading_day"]) >= day
            and any((row.get(field) or 0) > 0 for field in ("volume", "amount"))
            for row in rows
        ):
            return evidence
        return dict(evidence or {}, delist_date=day)


_LOCAL = ContextVar("stock_status_publication", default=None)


@contextmanager
def bind_stock_status(raw, *, expected_sha256):
    """Bind verified bytes to this caller only, including nested projection reads."""
    require(
        type(raw) is bytes
        and isinstance(expected_sha256, str)
        and sha256(raw).hexdigest() == expected_sha256.lower(),
        "tdx_stock_status_digest",
    )
    token = _LOCAL.set((raw, expected_sha256.lower()))
    try:
        yield
    finally:
        _LOCAL.reset(token)


def bound_status_digest():
    binding = _LOCAL.get()
    if binding is not None:
        return binding[1]
    return os.getenv("MDF_TDX_STOCK_STATUS_SHA256", "").lower()


def load_exchange_status(cutoff):
    binding = _LOCAL.get()
    if binding is not None:
        instant(cutoff)
        return _load(binding[0], cutoff)
    path = os.environ.get("MDF_TDX_STOCK_STATUS_FILE", "")
    expected = os.environ.get("MDF_TDX_STOCK_STATUS_SHA256", "")
    if not path and not expected:
        return None
    require(bool(path and expected), "tdx_stock_status_binding_incomplete")
    require(_digest(expected), "tdx_stock_status_digest")
    instant(cutoff)
    try:
        raw = Path(path).read_bytes()
    except OSError, ValueError:
        raise ContractError("tdx_stock_status_unreadable") from None
    require(sha256(raw).hexdigest() == expected.lower(), "tdx_stock_status_digest")
    return _load(raw, cutoff)


def _load(raw, cutoff):
    try:
        return ExchangeStatus(raw, cutoff)
    except ContractError:
        raise
    except KeyError, IndexError, AttributeError, TypeError, ValueError:
        raise ContractError(INVALID) from None
