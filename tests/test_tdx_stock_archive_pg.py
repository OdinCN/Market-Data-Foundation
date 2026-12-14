from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from struct import pack
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.lineage_stock_daily import _original
from market_data_foundation.storage.tdx_daily_pg import ARCHIVE_SOURCE, Batch
from market_data_foundation.storage.tdx_stock_archive_pg import (
    _PUBLICATION_KEY,
    _REPLAY,
    ArchiveAcquisition,
    ArchiveBatch,
    AuthorizedDay,
    StockAuthorization,
    _apply,
    _prepare,
    verify_archive_row,
)

DAY1 = date(2024, 3, 4)
DAY2 = date(2024, 3, 5)
DAY3 = date(2024, 3, 6)
MEMBER = r"sz\lday\sz001987.day"
CLOCK = datetime(2024, 3, 7, 1, tzinfo=UTC)


def record(day=20240304, *, volume=146_458_799, amount=0x49485A33, reserved=0):
    return pack("<5iIII", day, 101, 110, 100, 108, amount, volume, reserved)


def archive(tmp_path, data, *, member=MEMBER):
    path = tmp_path / "pack.zip"
    with ZipFile(path, "w") as zip_file:
        zip_file.writestr(member, data)
    acquisition = ArchiveAcquisition(
        sha256(path.read_bytes()).hexdigest(), CLOCK, "a" * 64
    )
    return path, acquisition


def stock(*days):
    return StockAuthorization(
        0,
        "001987",
        "SZ",
        DAY1,
        date(2024, 3, 7),
        tuple(AuthorizedDay(day, True, False) for day in days),
        "b" * 64,
        "c" * 64,
        "d" * 64,
    )


def test_exact_days_raw_binding_and_published_lineage(tmp_path):
    path, receipt = archive(
        tmp_path,
        record() + record(20240305) + record(20240306, volume=99, amount=0x42F78000),
    )
    batch = ArchiveBatch("archive-approved", receipt, "e" * 64, (stock(DAY3, DAY1),))
    bars, evidence, fingerprint = _prepare(path, batch)
    assert [(bar.trading_day, *bar.values) for bar in bars] == [
        (DAY1, 1010, 1100, 1000, 1080, 1_464_587, 820_643_187),
        (DAY3, 1010, 1100, 1000, 1080, 0, 123750),
    ]
    assert fingerprint == _prepare(path, replace(batch, stocks=(stock(DAY1, DAY3),)))[2]
    for changed in (
        replace(batch, stocks=(stock(DAY1),)),
        replace(batch, authorization_sha256="f" * 64),
        replace(batch, acquisition=replace(receipt, receipt_sha256="f" * 64)),
        replace(batch, stocks=(replace(stock(DAY1, DAY3), lifecycle_sha256="f" * 64),)),
    ):
        assert fingerprint != _prepare(path, changed)[2]
    proof = evidence["0:001987"][0]
    assert list(proof["rows"]) == [DAY1.isoformat(), DAY3.isoformat()]
    assert proof["archive"]["sha256"] == receipt.sha256
    assert proof["rows"][DAY3.isoformat()] == dict(
        member=MEMBER,
        offset=64,
        byte_length=32,
        date_raw=20240306,
        prices_fen=[101, 110, 100, 108],
        volume_shares=99,
        amount_bits=0x42F78000,
        reserved_bits=0,
        value_digest=bars[1].value_digest,
    )
    original = _original(
        dict(
            market=0,
            instrument="001987",
            trading_day=DAY3,
            source=ARCHIVE_SOURCE,
            batch_id=batch.batch_id,
        ),
        dict(evidence=evidence["0:001987"], value_digest=bars[1].value_digest),
        (),
    )
    assert original["representation"] == "tdx_official_day_zip"
    assert original["record_binding"] == "matched"
    assert original["locator"] is None
    verify_archive_row(path, original)
    original["selector"]["raw"]["offset"] = 0
    with pytest.raises(ContractError, match="archive_original_row_mismatch"):
        verify_archive_row(path, original)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"listed_on": DAY2}, "lifecycle"),
        (
            {"delisted_on": DAY2, "days": (AuthorizedDay(DAY2, True, False),)},
            "lifecycle",
        ),
        ({"market": 1}, "exchange_mismatch"),
        ({"code": "601987"}, "stock_identity"),
        ({"days": ()}, "day_budget"),
        ({"days": (AuthorizedDay(DAY1, False, False),)}, "closed_or_unknown"),
        ({"days": (AuthorizedDay(DAY1, True, True),)}, "suspension_conflict"),
        ({"days": (AuthorizedDay(DAY1, True, None),)}, "suspension_conflict"),
        ({"days": (AuthorizedDay(DAY1, True, False),) * 2}, "duplicate_authorized"),
        ({"calendar_sha256": "unbound"}, "exchange_evidence"),
    ],
)
def test_independent_authorization_facts_are_required(tmp_path, changes, error):
    path, receipt = archive(tmp_path, record())
    batch = ArchiveBatch(
        "archive-case", receipt, "e" * 64, (replace(stock(DAY1), **changes),)
    )
    with pytest.raises(ContractError, match=error):
        _prepare(path, batch)


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (b"", "empty_member"),
        (record(20240305), "authorized_day_missing"),
        (record() * 2, "authorized_day_invalid"),
        (record(reserved=0xC3640000), "authorized_day_invalid"),
        (record(amount=0x7F800000), "authorized_day_invalid"),
        (record() + b"x", "truncated_record"),
    ],
)
def test_archive_must_supply_one_eligible_row_per_approved_day(
    tmp_path, payload, error
):
    path, receipt = archive(tmp_path, payload)
    batch = ArchiveBatch("archive-case", receipt, "e" * 64, (stock(DAY1),))
    with pytest.raises(ContractError, match=error):
        _prepare(path, batch)


def test_seal_mismatch_scope_mismatch_and_sdk_envelope(tmp_path):
    path, receipt = archive(tmp_path, record(), member="sh/lday/sh601987.day")
    batch = ArchiveBatch("archive-case", receipt, "e" * 64, (stock(DAY1),))
    with pytest.raises(ContractError, match="member_missing"):
        _prepare(path, batch)
    with pytest.raises(ContractError, match="digest_mismatch"):
        _prepare(path, replace(batch, acquisition=replace(receipt, sha256="1" * 64)))
    with pytest.raises(ContractError, match="official_acquisition_required"):
        _prepare(
            path,
            replace(batch, acquisition=replace(receipt, url="https://fixture.invalid")),
        )
    with pytest.raises(ContractError, match="day_after_acquisition"):
        _prepare(
            path,
            replace(
                batch,
                acquisition=replace(
                    receipt, acquired_at=datetime(2024, 3, 3, tzinfo=UTC)
                ),
            ),
        )
    sdk = Batch("case", ARCHIVE_SOURCE, CLOCK, CLOCK, (), {}, True, True, DAY1, DAY1)
    with pytest.raises(ContractError, match="archive_writer_required"):
        sdk.validate()


@pytest.mark.parametrize(
    ("receipt", "publication", "error"),
    [
        ([], ("old-publication",), "archive_publication_identity_mismatch"),
        ([(0, "001987", "0" * 64, 1, 1, 0, 0, 0)], None, "batch_identity_reuse"),
    ],
)
def test_bad_persisted_identity_cannot_reuse_or_backdate_batch(
    tmp_path, monkeypatch, receipt, publication, error
):
    path, acquisition = archive(tmp_path, record())
    batch = ArchiveBatch("archive-case", acquisition, "e" * 64, (stock(DAY1),))
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = receipt
    cur.fetchone.return_value = publication
    monkeypatch.setattr(
        "market_data_foundation.storage.tdx_stock_archive_pg.require_daily_write_ready",
        lambda connection: None,
    )
    with pytest.raises(ContractError, match=error):
        _apply(conn, batch, *_prepare(path, batch), store=MagicMock())
    statements = [call.args[0] for call in cur.execute.call_args_list]
    assert statements[-3:] == [
        "SELECT pg_advisory_xact_lock(721603, 1)",
        _REPLAY,
        _PUBLICATION_KEY,
    ]
    cur.copy.assert_not_called()


def test_sdk_batch_namespace_is_reserved(tmp_path):
    path, receipt = archive(tmp_path, record())
    with pytest.raises(ContractError, match="batch_id_invalid"):
        _prepare(
            path, ArchiveBatch("p0-" + "1" * 32, receipt, "e" * 64, (stock(DAY1),))
        )


def test_retained_listing_and_status_conflicts(monkeypatch):
    from market_data_foundation.storage import tdx_stock_archive_pg as module

    reader, status = MagicMock(), MagicMock()
    reader.universe.return_value = None
    gate = stock(DAY1)
    batch = ArchiveBatch("archive-case", None, "e" * 64, (gate,))
    monkeypatch.setattr(module, "load_exchange_status", lambda cutoff: status)
    with pytest.raises(ContractError, match="archive_membership_evidence_missing"):
        module._check_members(reader, batch, CLOCK)
    reader.universe.return_value = {
        "members": [
            {
                "market": 0,
                "instrument": "001987",
                "evidence": {
                    "listing_date": DAY1.isoformat(),
                    "delist_date": "2024-03-07",
                    "sha256": gate.lifecycle_sha256,
                },
            }
        ]
    }
    status.sha256 = gate.suspension_sha256
    status.lifecycle.return_value = {}
    with pytest.raises(ContractError, match="archive_listing_episode_mismatch"):
        module._check_members(reader, batch, CLOCK)
    status.lifecycle.return_value = {"delist_date": "2024-03-07"}
    status.suspensions.return_value = [{}]
    with pytest.raises(ContractError, match="archive_retained_suspension_conflict"):
        module._check_members(reader, batch, CLOCK)
    status.suspensions.return_value = []
    module._check_members(reader, batch, CLOCK)
    status.sha256 = "0" * 64
    with pytest.raises(ContractError, match="archive_listing_episode_mismatch"):
        module._check_members(reader, batch, CLOCK)
