"""Read a pinned TDX zhb.zip in memory. No extraction, latest lookup or write."""

import re
import stat
import struct
import zlib
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from market_data_foundation.canonical.model import ContractError, require

_MAX_ARCHIVE = 2 * 1024**2  # Same as the retained GetConfigFile wire budget.
_MAX_MEMBER = 2 * 1024**2
_MAX_TOTAL = 16 * 1024**2
_MAX_COUNT = 256
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_LOCAL = struct.Struct("<4s5H3I2H")
_CENTRAL = struct.Struct("<4s24x4H10x")
_END = struct.Struct("<4s4H2IH")


@dataclass(frozen=True, slots=True)
class ConfigMember:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ConfigManifest:
    source_version: str
    archive_sha256: str
    archive_size: int
    members: tuple[ConfigMember, ...]
    archive_name: str = field(default="zhb.zip", init=False)


@dataclass(frozen=True, slots=True)
class ConfigArchive:
    manifest: ConfigManifest
    _data: tuple[bytes, ...] = field(repr=False)

    def read(self, name: str, *, source_version: str) -> bytes:
        """Return just this member of the verified snapshot, by exact name."""
        require(
            type(source_version) is str
            and source_version == self.manifest.source_version,
            "tdx_config_version_mismatch",
        )
        for member, payload in zip(self.manifest.members, self._data, strict=True):
            if type(name) is str and member.name == name:
                require(
                    len(payload) == member.size
                    and sha256(payload).hexdigest() == member.sha256,
                    "tdx_config_member_mismatch",
                )
                return payload
        raise ContractError("tdx_config_member_missing")


def _unpack(raw: bytes, info: ZipInfo, end: int) -> bytes:
    # The retained format has complete local headers, no encryption, data
    # descriptors or spanning. Check both headers: ZipExtFile can truncate to
    # the directory's declared length before checking the CRC.
    start = info.header_offset
    sig, _, flags, method, _, _, crc, packed, size, n, extra = _LOCAL.unpack_from(
        raw, start
    )
    pos = start + _LOCAL.size
    require(
        sig == b"PK\x03\x04"
        and flags == info.flag_bits
        and not flags & ~0x806
        and method == info.compress_type
        and method in (ZIP_STORED, ZIP_DEFLATED)
        and (crc, packed, size) == (info.CRC, info.compress_size, info.file_size)
        and raw[pos : pos + n] == info.filename.encode("ascii")
        and pos + n + extra + packed == end,
        "tdx_config_member_header",
    )
    data = raw[pos + n + extra : end]
    if method == ZIP_DEFLATED:
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        data = decoder.decompress(data, size + 1)
        require(
            decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
            "tdx_config_member_compression",
        )
    require(
        len(data) == size and zlib.crc32(data) == crc,
        "tdx_config_member_corrupt",
    )
    return data


def _members(raw: bytes) -> dict[str, bytes]:
    # zhb.zip is a single flat package, not an arbitrary ZIP container.
    sig, disk, first, local_count, count, size, offset, comment = _END.unpack_from(
        raw, len(raw) - _END.size
    )
    require(
        sig == b"PK\x05\x06"
        and disk == first == comment == 0
        and local_count == count
        and 0 < count <= _MAX_COUNT
        and offset + size + _END.size == len(raw),
        "tdx_config_archive_structure",
    )
    # ZipFile tolerates short reads in the final directory entry. Check the
    # declared spans (and member disks) before processing variable-length fields.
    pos = offset
    for _ in range(count):
        tag, name_len, extra_len, comment_len, volume = _CENTRAL.unpack_from(raw, pos)
        require(tag == b"PK\x01\x02" and volume == 0, "tdx_config_directory_mismatch")
        pos += _CENTRAL.size + name_len + extra_len + comment_len
    require(pos == offset + size, "tdx_config_directory_mismatch")
    with ZipFile(BytesIO(raw)) as archive:
        entries = sorted(archive.infolist(), key=lambda entry: entry.header_offset)
    require(
        len(entries) == count and entries[0].header_offset == 0,
        "tdx_config_directory_mismatch",
    )
    require(
        sum(i.file_size for i in entries) <= _MAX_TOTAL,
        "tdx_config_total_budget",
    )
    files, names = {}, set()
    for i, entry in enumerate(entries):
        name = entry.filename
        require(
            entry.orig_filename == name
            and _NAME.fullmatch(name)
            and not name.endswith(".")
            and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
            and not entry.external_attr & 0x10,
            "tdx_config_member_invalid",
        )
        require(name.lower() not in names, "tdx_config_member_duplicate")
        names.add(name.lower())
        require(0 < entry.file_size <= _MAX_MEMBER, "tdx_config_member_size")
        end = entries[i + 1].header_offset if i + 1 < count else offset
        files[name] = _unpack(raw, entry, end)
    return files


def replay_config(
    raw: bytes,
    *,
    source_version: str,
    archive_sha256: str,
    expected: ConfigManifest | None = None,
) -> ConfigArchive:
    """Verify every file atomically against an externally pinned source and SHA.

    Supply the saved manifest on replay. The acquisition ID (not the business
    publication ID) and package SHA together identify the retained version.
    """
    require(
        type(source_version) is str
        and 0 < len(source_version) <= 256
        and source_version.strip() == source_version
        and source_version.isprintable(),
        "tdx_config_source_version",
    )
    require(
        type(raw) is bytes and _END.size <= len(raw) <= _MAX_ARCHIVE,
        "tdx_config_archive_size",
    )
    require(
        type(archive_sha256) is str and sha256(raw).hexdigest() == archive_sha256,
        "tdx_config_archive_digest",
    )
    if expected is not None:
        require(
            type(expected) is ConfigManifest
            and source_version == expected.source_version,
            "tdx_config_version_mismatch",
        )
    try:
        files = _members(raw)
    except ContractError:
        raise
    except (
        BadZipFile,
        zlib.error,
        struct.error,
        NotImplementedError,
        ValueError,
        OverflowError,
        EOFError,
        OSError,
    ):
        raise ContractError("tdx_config_archive_invalid") from None
    members = tuple(
        ConfigMember(name, len(data), sha256(data).hexdigest())
        for name, data in sorted(files.items())
    )
    manifest = ConfigManifest(source_version, archive_sha256, len(raw), members)
    if expected is not None:
        require(
            manifest == expected
            and type(expected.archive_size) is int
            and all(type(m.size) is int for m in expected.members),
            "tdx_config_manifest_mismatch",
        )
    return ConfigArchive(manifest, tuple(files[m.name] for m in members))
