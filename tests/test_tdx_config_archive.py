"""Local-only zhb.zip replay and the real Beijing offline directory port."""

import stat
import struct
import zlib
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from market_data_foundation.candidates.tdx_security_directory import (
    UPSTREAM_COMMIT,
    DirectoryRequest,
    Exchange,
    OfflineMaterial,
    Operation,
    Route,
    decode,
    replay_beijing_archive,
)
from market_data_foundation.canonical.model import ContractError, Key, Kind
from market_data_foundation.domain_contracts.market_universe import EvidenceMode
from market_data_foundation.historical.tdx_config_archive import (
    ConfigMember,
    replay_config,
)

_BJ = "tdxbjmore.cfg"
_REPORT = "44|920001|2|甲公司|1|\r\n".encode("gbk")
_AUX = "tdxzs3.cfg"
_NOW = datetime(2026, 11, 26, tzinfo=UTC)


def _zip(files, method=ZIP_DEFLATED):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in files:
            info = name if isinstance(name, ZipInfo) else ZipInfo(name)
            archive.writestr(info, data, compress_type=method)
    return buffer.getvalue()


def _material(raw, version="capture-1"):
    return OfflineMaterial(
        request=DirectoryRequest(
            Operation.PARSE_BJ_REPORT, (Exchange.BJ,), Route.BJ_REPORT, version
        ),
        payload=raw,
        expected_sha256=sha256(raw).hexdigest(),
        source=Key(Kind.SOURCE, "synthetic.directory", "v1"),
        binding=Key(Kind.BINDING, "synthetic.binding", "v1"),
        fixture_id="directory-sample",
        mode=EvidenceMode.SYNTHETIC,
        obtained_at=_NOW,
        received_at=_NOW,
        known_at=_NOW,
        implementation_sha256="a" * 64,
        upstream_commit=UPSTREAM_COMMIT,
    )


@pytest.mark.parametrize("method", [ZIP_STORED, ZIP_DEFLATED])
def test_replay_is_read_only_complete_and_feeds_the_existing_decoder(method):
    files = [(_AUX, b"synthetic mapping"), (_BJ, _REPORT)]
    source = _material(_zip(files, method))
    result = replay_beijing_archive(source)
    manifest = result.manifest
    assert result.archive_material_id == source.material_id
    assert manifest.source_version == "capture-1"
    assert manifest.archive_name == "zhb.zip"
    assert manifest.archive_sha256 == source.expected_sha256
    assert manifest.archive_size == len(source.payload)
    assert manifest.members == tuple(
        ConfigMember(name, len(data), sha256(data).hexdigest())
        for name, data in sorted(files)
    )
    for name, data in files:
        assert result.config.read(name, source_version="capture-1") == data
    assert result.response == decode(_material(_REPORT))
    (row,) = result.response.records
    assert (row.symbol, row.raw("Name"), row.metadata_status) == (
        "bj920001",
        "甲公司",
        "UNKNOWN",
    )
    assert replay_beijing_archive(source, expected=manifest) == result
    assert "synthetic mapping" not in repr(result)
    with pytest.raises(FrozenInstanceError):
        manifest.members[0].name = "other"
    with pytest.raises(ContractError, match="member_missing"):
        result.config.read("TDXBJMORE.CFG", source_version="capture-1")
    with pytest.raises(ContractError, match="version_mismatch"):
        result.config.read(_AUX, source_version="capture-2")


def test_old_snapshot_and_conflicting_or_partial_replays():
    old = _material(_zip([(_BJ, _REPORT), (_AUX, b"old")]))
    saved = replay_beijing_archive(old)
    pinned = saved.manifest
    updated = _material(_zip([(_BJ, _REPORT), (_AUX, b"new")]), "capture-2")
    assert (
        replay_beijing_archive(updated).config.read(_AUX, source_version="capture-2")
        == b"new"
    )
    with pytest.raises(ContractError, match="version_mismatch"):
        replay_beijing_archive(updated, expected=pinned)
    # Even identical bytes under another acquisition cannot replace this pin.
    with pytest.raises(ContractError, match="version_mismatch"):
        replay_beijing_archive(_material(old.payload, "capture-2"), expected=pinned)
    for changed in (
        _material(updated.payload),
        _material(_zip([(_BJ, _REPORT)])),
        _material(_zip([(_BJ, _REPORT), (_AUX, b"old"), ("extra.dat", b"x")])),
    ):
        with pytest.raises(ContractError, match="manifest_mismatch"):
            replay_beijing_archive(changed, expected=pinned)
    first, second = pinned.members
    for broken in (
        replace(pinned, archive_size=pinned.archive_size + 1),
        replace(pinned, archive_sha256="b" * 64),
        replace(pinned, members=(first,)),
        replace(pinned, members=(replace(first, name="else.cfg"), second)),
        replace(pinned, members=(first, replace(second, size=999))),
        replace(pinned, members=(first, replace(second, sha256="0" * 64))),
    ):
        with pytest.raises(ContractError, match="manifest_mismatch"):
            replay_beijing_archive(old, expected=broken)
    assert replay_beijing_archive(old, expected=pinned) == saved
    assert saved.config.read(_AUX, source_version="capture-1") == b"old"


def test_archive_digest_and_bad_member_do_not_fall_back():
    raw = _zip([(_BJ, _REPORT), (_AUX, b"mapping")], ZIP_STORED)
    damaged = raw.replace(b"mapping", b"Mapping")
    with pytest.raises(ContractError, match="archive_digest"):
        replay_config(
            damaged, source_version="capture-1", archive_sha256=sha256(raw).hexdigest()
        )
    # Even with a fresh digest, a broken file *other* than the BJ file is fatal.
    with pytest.raises(ContractError, match="member_corrupt"):
        replay_beijing_archive(_material(damaged))
    with pytest.raises(ContractError, match="member_missing"):
        replay_beijing_archive(_material(_zip([(_AUX, b"mapping")])))


@pytest.mark.parametrize("name", ["../a", "a/b", r"a\b", "a.", "C:bad", "/x"])
def test_unsafe_or_nested_names_are_not_candidates(name):
    with pytest.raises(ContractError, match="member_invalid"):
        replay_beijing_archive(_material(_zip([(_BJ, _REPORT), (name, b"x")])))


def test_cutoff_and_archive_structure_are_bounded():
    link = ZipInfo("link.cfg")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    raw = _zip([(_BJ, _REPORT)])
    for invalid in (
        raw[:-1],
        raw + b"junk",
        b"x" * 32,
        b"x" * (2 * 1024**2 + 1),
        _zip([]),
        _zip([(_BJ, _REPORT), (link, b"else")]),
        _zip([(_BJ, _REPORT), (_BJ.upper(), _REPORT)]),
        _zip([(_BJ, _REPORT), ("empty.dat", b"")]),
        _zip([(_BJ, _REPORT), ("big.dat", bytes(2 * 1024**2 + 1))]),
        _zip([(_BJ, _REPORT)] + [(f"n{i}", b"x") for i in range(256)]),
    ):
        with pytest.raises(ContractError, match="tdx_config_"):
            replay_beijing_archive(_material(invalid))
    with pytest.raises(ContractError, match="bj_report_required"):
        replay_beijing_archive(
            replace(
                _material(raw),
                request=DirectoryRequest(
                    Operation.GET_CODE_ALL, (Exchange.BJ,), Route.BJ_REPORT, "capture-1"
                ),
            )
        )


def test_forged_short_length_with_matching_prefix_crc_is_not_a_partial_success():
    raw = bytearray(_zip([(_BJ, _REPORT + _REPORT)]))
    central = raw.index(b"PK\x01\x02")
    for crc_offset, size_offset in ((14, 22), (central + 16, central + 24)):
        struct.pack_into("<I", raw, crc_offset, zlib.crc32(_REPORT))
        struct.pack_into("<I", raw, size_offset, len(_REPORT))
    with pytest.raises(ContractError, match="tdx_config_member_"):
        replay_beijing_archive(_material(bytes(raw)))


@pytest.mark.parametrize(
    "report",
    [
        b"# no data",
        b"44|920001|2|  |",
        b"broken",
        _REPORT + _REPORT,
        b"44|920001|0|txt|1|",
        b"\x81",
    ],
)
def test_invalid_bj_directory_cannot_return_a_verified_replay(report):
    with pytest.raises(ContractError):
        replay_beijing_archive(_material(_zip([(_BJ, report)])))


@pytest.mark.parametrize("offset", [28, 30, 32, 34])
def test_source_package_rejects_short_directory_reads_and_wrong_disk(offset):
    raw = bytearray(_zip([(_BJ, _REPORT)]))
    # Corruption at acquisition, before the in-memory material digest is pinned.
    raw[raw.index(b"PK\x01\x02") + offset] += 1
    with pytest.raises(ContractError, match="tdx_config_directory_mismatch"):
        replay_beijing_archive(_material(bytes(raw)))
