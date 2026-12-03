import hashlib

import pytest

from market_data_foundation.historical.bls_cpi_material_store import BUCKET
from market_data_foundation.historical.lineage_garage import archive_reader
from market_data_foundation.historical.verified_garage_raw import VerifiedGarageRawStore


@pytest.mark.parametrize(
    ("asset", "prefix"),
    [
        ("mdf.macro.bls.cpi.headlines", "cpi-timeseries/dev-r1/sha256/"),
        ("mdf.macro.bls.ppi.final-demand", "ppi-timeseries/dev-r1/sha256/"),
        ("mdf.macro.bls.employment.ces-cps", "employment-timeseries/dev-r1/sha256/"),
        ("mdf.macro.bls.jolts", "jolts-timeseries/dev-r1/sha256/"),
        ("mdf.macro.bea.pce.headline-core", "pce-timeseries/dev-r1/sha256/"),
        ("mdf.macro.bea.consumption-income", "consumption-timeseries/dev-r1/sha256/"),
        ("mdf.macro.bea.gdp-growth", "macro/gdp-timeseries/r1/"),
        ("mdf.macro.dol.claims", "macro/claims-timeseries/r1/"),
        ("mdf.macro.census.durable-capital-goods", "macro/m3-capital-goods/r1/"),
        (
            "mdf.macro.financial-conditions.daily",
            "macro/financial-conditions-daily/r1/",
        ),
    ],
)
def test_reader_binds_published_dataset_to_its_archive(monkeypatch, asset, prefix):
    raw = b"retained response"
    sha = hashlib.sha256(raw).hexdigest()
    calls = []

    def get(store, method, digest):
        calls.append((store.raw_prefix, method, digest))
        return 200, raw

    monkeypatch.setattr(VerifiedGarageRawStore, "_send", get)
    read = archive_reader(asset, None)
    other = (
        "macro/gdp-timeseries/r1/"
        if "claims" in prefix
        else "macro/claims-timeseries/r1/"
    )
    with pytest.raises(ValueError, match="locator_not_admitted"):
        read(f"mdf-s3://{BUCKET}/{other}{sha}/raw-response.bin", sha)
    assert calls == []
    assert read(f"mdf-s3://{BUCKET}/{prefix}{sha}/raw-response.bin", sha) == raw
    assert calls == [(prefix, "GET", sha)]


def test_reader_rejects_unknown_dataset():
    with pytest.raises(ValueError, match="archive_not_registered"):
        archive_reader("mdf.unknown", None)
