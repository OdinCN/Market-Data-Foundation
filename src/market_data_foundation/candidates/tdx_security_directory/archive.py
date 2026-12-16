"""Replay the existing Beijing directory from one retained configuration package."""

from dataclasses import dataclass, replace
from hashlib import sha256

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_config_archive import (
    ConfigArchive,
    ConfigManifest,
    replay_config,
)

from .adapter import DirectoryResponse, OfflineMaterial, decode
from .schema import Operation


@dataclass(frozen=True, slots=True)
class BeijingArchiveReplay:
    archive_material_id: str
    config: ConfigArchive
    response: DirectoryResponse

    @property
    def manifest(self) -> ConfigManifest:
        return self.config.manifest


def replay_beijing_archive(
    material: OfflineMaterial,
    *,
    expected: ConfigManifest | None = None,
) -> BeijingArchiveReplay:
    """Pin zhb.zip by acquisition and digest; decode only its own tdxbjmore.cfg."""
    require(
        type(material) is OfflineMaterial
        and material.request.operation == Operation.PARSE_BJ_REPORT,
        "tdx_config_bj_report_required",
    )
    version = material.request.snapshot_id
    config = replay_config(
        material.payload,
        source_version=version,
        archive_sha256=material.expected_sha256,
        expected=expected,
    )
    data = config.read("tdxbjmore.cfg", source_version=version)
    report = replace(material, payload=data, expected_sha256=sha256(data).hexdigest())
    response = decode(report)
    require(
        response.records
        and not response.issues
        and all(row.raw("Name").strip() for row in response.records),
        "tdx_config_bj_report_invalid",
    )
    return BeijingArchiveReplay(material.material_id, config, response)
