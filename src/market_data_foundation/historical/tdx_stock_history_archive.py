"""Isolated acquisition and streaming replay of the official TDX A-share day ZIP.

Stock windows are supplied by the caller from verified membership/lifecycle
evidence. Both bounds are inclusive, so an exclusive delisting date must be
converted to the preceding day. Dates and prices follow the native day format.
"""

import json
import math
import os
import re
import shutil
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import file_digest, sha256
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from stat import S_IFMT, S_IFREG
from struct import Struct
from time import monotonic
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile, ZipInfo
from zlib import error as ZlibError

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.qualification.contracts import Capability

OFFICIAL_URL = "https://data.tdx.com.cn/vipdoc/hsjday.zip"
ARCHIVE_NAME = "hsjday.zip"
RECEIPT_NAME = "receipt.json"
MARKETS = {0: "sz", 1: "sh", 2: "bj"}
MAX_ZIP_BYTES = 2 * 1024**3
MAX_EXPANDED_BYTES = 16 * 1024**3
MAX_MEMBERS = 100_000
MAX_DAY_BYTES = 16 * 1024**2
CHUNK_SIZE = 1024 * 1024
DAY = Struct("<5ifII")
UINT32 = Struct("<I")
_ZIP_ERRORS = (BadZipFile, OSError, EOFError, RuntimeError, ValueError, ZlibError)


class ArchiveError(ContractError):
    """Fatal replay error. The message is a classification; member is evidence."""

    def __init__(self, reason: str, member: str | None = None):
        super().__init__(reason)
        self.member = member


def _is_stock(market: int, code: str) -> bool:
    # A directory can contain Beijing indices as well as stocks.
    if market == 2:
        return re.fullmatch(r"(?:43|83|87)[0-9]{4}|920[0-9]{3}", code) is not None
    return a_share(market, code)


@dataclass(frozen=True, slots=True)
class StockWindow:
    market: int
    code: str
    start: date
    end: date

    def __post_init__(self):
        require(
            type(self.market) is int
            and self.market in MARKETS
            and isinstance(self.code, str)
            and _is_stock(self.market, self.code),
            "tdx_history_stock_identity",
        )
        require(
            type(self.start) is date
            and type(self.end) is date
            and self.start <= self.end,
            "tdx_history_window",
        )

    @property
    def member(self) -> str:
        exchange = MARKETS[self.market]
        return f"{exchange}/lday/{exchange}{self.code}.day"


@dataclass(frozen=True, slots=True)
class RawDay:
    market: int
    code: str
    member: str
    offset: int
    date_raw: int
    trading_day: date | None
    open_cents: int
    high_cents: int
    low_cents: int
    close_cents: int
    amount_yuan: float
    amount_bits: int
    volume_shares: int
    reserved_bits: int
    in_scope: bool
    issues: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return self.in_scope and not self.issues


def _members(archive: ZipFile) -> dict[str, ZipInfo]:
    entries = archive.infolist()
    if (
        not 0 < len(entries) <= MAX_MEMBERS
        or sum(info.file_size for info in entries) > MAX_EXPANDED_BYTES
    ):
        raise ArchiveError("tdx_history_zip_bounds")
    members = {}
    has_stock = False
    for info in entries:
        if not info.orig_filename.isascii():
            continue
        name = info.orig_filename.replace("\\", "/").lower()
        if name in members:
            raise ArchiveError("tdx_history_duplicate_member", name)
        members[name] = info
        if not has_stock and (
            match := re.fullmatch(r"(sz|sh|bj)/lday/\1([0-9]{6})\.day", name)
        ):
            market = next(
                key for key, exchange in MARKETS.items() if exchange == match[1]
            )
            has_stock = _is_stock(market, match[2])
    if not has_stock:
        raise ArchiveError("tdx_history_no_stock_members")
    return members


def _read_http_archive(destination) -> dict:
    source = urlsplit(OFFICIAL_URL)
    connection = HTTPSConnection(source.hostname, timeout=30)
    started = datetime.now(UTC)
    deadline = monotonic() + 3600
    digest = sha256()
    size = 0
    try:
        # HTTPSConnection uses this host directly and never follows redirects.
        connection.request("GET", source.path, headers={"Accept-Encoding": "identity"})
        with connection.getresponse() as response:
            require(response.status == 200, "tdx_history_http_status")
            require(
                response.getheader("Content-Encoding", "identity").lower()
                == "identity",
                "tdx_history_http_encoding",
            )
            length = response.getheader("Content-Length")
            if length is not None:
                require(
                    re.fullmatch(r"[0-9]{1,10}", length) is not None
                    and 0 < int(length) <= MAX_ZIP_BYTES,
                    "tdx_history_download_size",
                )
            while chunk := response.read1(CHUNK_SIZE):
                require(monotonic() <= deadline, "tdx_history_download_timeout")
                size += len(chunk)
                require(size <= MAX_ZIP_BYTES, "tdx_history_download_size")
                digest.update(chunk)
                destination.write(chunk)
            require(
                size > 0 and (length is None or size == int(length)),
                "tdx_history_download_length",
            )
            return {
                "url": OFFICIAL_URL,
                "download_started_at": started.isoformat(),
                "download_finished_at": datetime.now(UTC).isoformat(),
                "http_date": response.getheader("Date"),
                "http_last_modified": response.getheader("Last-Modified"),
                "http_etag": response.getheader("ETag"),
                "http_status": response.status,
                "sha256": digest.hexdigest(),
                "bytes": size,
            }
    except TimeoutError:
        raise ArchiveError("tdx_history_download_timeout") from None
    except OSError, HTTPException:
        raise ArchiveError("tdx_history_download_io") from None
    finally:
        connection.close()


def download_archive(directory: Path, *, allow_live: bool = False) -> dict:
    """Write an original ZIP and seal to a new private acquisition directory.

    The parent must exist. The completed receipt is published last. Its download
    clocks record observation and are independent of provider HTTP timestamps.
    """
    require(allow_live is True, "tdx_history_live_opt_in_required")
    directory = Path(directory)
    directory.mkdir(mode=0o700)
    try:
        path = directory / ARCHIVE_NAME
        with path.open("xb") as destination:
            receipt = _read_http_archive(destination)
            destination.flush()
            os.fsync(destination.fileno())
        try:
            with path.open("rb") as source:
                if file_digest(source, "sha256").hexdigest() != receipt["sha256"]:
                    raise ArchiveError("tdx_history_digest_mismatch")
                source.seek(0)
                with ZipFile(source) as archive:
                    _members(archive)
                    for member in archive.infolist():
                        try:
                            with archive.open(member) as stream:
                                while stream.read(CHUNK_SIZE):
                                    pass
                        except _ZIP_ERRORS:
                            raise ArchiveError(
                                "tdx_history_member_unreadable", member.filename
                            ) from None
        except ArchiveError:
            raise
        except _ZIP_ERRORS:
            raise ArchiveError("tdx_history_zip_invalid") from None
        path.chmod(0o400)
        receipt.update(
            format="mdf.tdx.stock-history-archive.v1",
            capability=Capability.BARS_DAILY.value,
            file=ARCHIVE_NAME,
        )
        pending = directory / ".receipt.pending"
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o400)
            os.fsync(stream.fileno())
        os.link(pending, directory / RECEIPT_NAME)
        pending.unlink()
        return receipt
    except BaseException:
        shutil.rmtree(directory)
        raise


def _records(archive: ZipFile, info: ZipInfo) -> Iterator[tuple[int, bytes]]:
    offset = 0
    try:
        with archive.open(info) as stream:
            while chunk := stream.read(CHUNK_SIZE):
                for start in range(0, len(chunk), DAY.size):
                    raw = chunk[start : start + DAY.size]
                    if len(raw) != DAY.size:
                        raise ArchiveError(
                            "tdx_history_truncated_record", info.filename
                        )
                    yield offset, raw
                    offset += DAY.size
    except ArchiveError:
        raise
    except _ZIP_ERRORS:
        raise ArchiveError("tdx_history_member_unreadable", info.filename) from None
    if offset != info.file_size:
        raise ArchiveError("tdx_history_member_size", info.filename)


def _trading_day(value: int) -> date | None:
    if 10_000_000 <= value <= 99_991_231:
        try:
            return date(value // 10000, value // 100 % 100, value % 100)
        except ValueError:
            pass
    return None


def _date_issues(archive: ZipFile, info: ZipInfo) -> dict[int, list[str]]:
    """Read through CRC and mark both sides of duplicate dates before yielding."""
    if info.create_system == 3 and S_IFMT(info.external_attr >> 16) not in (0, S_IFREG):
        raise ArchiveError("tdx_history_member_type", info.filename)
    if info.file_size == 0:
        raise ArchiveError("tdx_history_empty_member", info.filename)
    if info.file_size > MAX_DAY_BYTES:
        raise ArchiveError("tdx_history_member_size", info.filename)
    if info.file_size % DAY.size:
        raise ArchiveError("tdx_history_truncated_record", info.filename)
    seen = {}
    issues = defaultdict(list)
    latest = 0
    for offset, raw in _records(archive, info):
        value = UINT32.unpack_from(raw)[0]
        if _trading_day(value) is None:
            issues[offset].append("invalid_date")
            continue
        if value in seen:
            first = seen[value]
            if "duplicate_date" not in issues[first]:
                issues[first].append("duplicate_date")
            issues[offset].append("duplicate_date")
        else:
            seen[value] = offset
        if value < latest:
            issues[offset].append("descending_date")
        latest = max(latest, value)
    return issues


def _member_days(
    archive: ZipFile, info: ZipInfo, windows: list[StockWindow]
) -> Iterator[RawDay]:
    date_issues = _date_issues(archive, info)
    identity = windows[0]
    for offset, raw in _records(archive, info):
        value, op, hi, lo, close, amount, volume, reserved = DAY.unpack(raw)
        day = _trading_day(value)
        in_scope = day is not None and any(w.start <= day <= w.end for w in windows)
        issues = list(date_issues.get(offset, ()))
        if not 0 < lo <= min(op, close) <= max(op, close) <= hi:
            issues.append("invalid_ohlc")
        # Extreme turnover can carry a scaled quantity. Preserve both words
        # for the audit and never mistake this field for an ordinary share count.
        if reserved >> 16 == 0xC364:
            issues.append("unsupported_volume_encoding")
        if volume == 0:
            issues.append("zero_volume")
        if not math.isfinite(amount):
            issues.append("non_finite_amount")
        elif amount < 0:
            issues.append("negative_amount")
        elif amount == 0:
            issues.append("zero_amount")
        if in_scope or issues:
            yield RawDay(
                identity.market,
                identity.code,
                info.filename,
                offset,
                value,
                day,
                op,
                hi,
                lo,
                close,
                amount,
                UINT32.unpack_from(raw, 20)[0],
                volume,
                reserved,
                in_scope,
                tuple(issues),
            )


def iter_stock_days(
    path: Path, *, expected_sha256: str, windows: Iterable[StockWindow]
) -> Iterator[RawDay]:
    """Verify the whole ZIP SHA256, then stream only explicitly requested members.

    Yields in-window records and abnormal records from the chosen members for
    inspection. Use eligible for candidate rows. Fatal archive/member errors
    invalidate completion, so exhaust the iterator before accepting a result.
    An empty window does not establish a suspension or zero trading volume.
    """
    require(
        isinstance(expected_sha256, str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256) is not None,
        "tdx_history_digest_invalid",
    )
    by_member = defaultdict(list)
    for window in windows:
        require(type(window) is StockWindow, "tdx_history_window")
        by_member[window.member].append(window)
    require(bool(by_member), "tdx_history_windows_required")
    for group in by_member.values():
        group.sort(key=lambda window: window.start)
        require(
            all(left.end < right.start for left, right in zip(group, group[1:])),
            "tdx_history_overlapping_windows",
        )

    try:
        with Path(path).open("rb") as source:
            if not 0 < os.fstat(source.fileno()).st_size <= MAX_ZIP_BYTES:
                raise ArchiveError("tdx_history_zip_size")
            if file_digest(source, "sha256").hexdigest() != expected_sha256.lower():
                raise ArchiveError("tdx_history_digest_mismatch")
            source.seek(0)
            with ZipFile(source) as archive:
                members = _members(archive)
                for name in by_member:
                    if name not in members:
                        raise ArchiveError("tdx_history_member_missing", name)
                for name, group in by_member.items():
                    yield from _member_days(archive, members[name], group)
    except ArchiveError:
        raise
    except _ZIP_ERRORS:
        raise ArchiveError("tdx_history_zip_invalid") from None
