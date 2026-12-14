import json
from datetime import date
from hashlib import sha256
from io import BytesIO
from stat import S_IFLNK
from struct import Struct, pack_into
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from market_data_foundation.historical import tdx_stock_history_archive as history
from market_data_foundation.qualification.contracts import Capability, Fixture
from market_data_foundation.qualification.harness import Binding, Evidence, observe

DAY = Struct("<5iIII")
START = date(2024, 3, 1)
END = date(2024, 3, 20)
SZ_PATH = "sz/lday/sz001987.day"
SH_PATH = "sh/lday/sh601987.day"
BJ_PATH = "bj/lday/bj920987.day"
STOCK = history.StockWindow(0, "001987", START, END)


def row(day=20240304, *, open_=101, amount_bits=0x42F78000, volume=107):
    return DAY.pack(day, open_, 110, 100, 108, amount_bits, volume, 0xFE01ABCD)


def zip_bytes(entries, *, compression=ZIP_DEFLATED):
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=compression) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return buffer.getvalue()


def replay(tmp_path, payload, windows=(STOCK,), *, digest=None):
    path = tmp_path / "input.zip"
    path.write_bytes(payload)
    return list(
        history.iter_stock_days(
            path,
            expected_sha256=sha256(payload).hexdigest() if digest is None else digest,
            windows=windows,
        )
    )


def test_selects_explicit_market_lifecycle_and_preserves_wire_values(tmp_path):
    payload = zip_bytes(
        [
            (SZ_PATH.replace("/", "\\"), row(20240229) + row() + row(20240306)),
            (SH_PATH, row(volume=2**31 + 17)),
            (BJ_PATH, row()),
            ("sh/lday/sh000001.day", b"index"),
            ("sz/lday/sz200987.day", b"B-share"),
            ("sz/lday/sz159987.day", b"fund"),
            ("sz/minline/sz001987.day", b"wrong period"),
            ("sh/lday/sz001987.day", b"wrong market"),
        ]
    )
    windows = (
        history.StockWindow(0, "001987", START, date(2024, 3, 4)),
        history.StockWindow(1, "601987", START, END),
        history.StockWindow(2, "920987", START, END),
        history.StockWindow(0, "001987", date(2024, 3, 7), END),
    )
    fixture = Fixture(
        "synthetic-tdx-stock-history",
        Capability.BARS_DAILY,
        ("001987.SZ", "601987.SH", "920987.BJ"),
        START,
        END,
        32,
        {"frequency": "daily", "price_basis": "native"},
    )

    def inspect(_):
        sz, sh, bj = records = replay(tmp_path, payload, windows)
        assert [(r.market, r.code) for r in records] == [
            (0, "001987"),
            (1, "601987"),
            (2, "920987"),
        ]
        assert all(r.eligible and r.trading_day == date(2024, 3, 4) for r in records)
        assert sz.member == SZ_PATH.replace("/", "\\")
        assert sz.offset == DAY.size
        assert (sz.open_cents, sz.high_cents, sz.low_cents, sz.close_cents) == (
            101,
            110,
            100,
            108,
        )
        assert (sz.amount_yuan, sz.amount_bits, sz.volume_shares, sz.reserved_bits) == (
            123.75,
            0x42F78000,
            107,
            0xFE01ABCD,
        )
        assert sh.volume_shares == 2**31 + 17
        assert bj.in_scope
        return Evidence(success=True, returned_symbols=fixture.symbols, row_count=3)

    # The harness normalizes exceptions, so run assertions directly for diagnostics.
    evidence = inspect(fixture)
    observation = observe(
        Binding(
            "tdx", "official-stock-history-zip", "1", Capability.BARS_DAILY, "offline"
        ),
        fixture,
        lambda _: evidence,
    )
    assert observation["success"]
    assert observation["coverage"]["row_count"] == 3


def test_validates_dates_and_retains_anomalous_values(tmp_path):
    rows = replay(
        tmp_path,
        zip_bytes(
            [
                (
                    SZ_PATH,
                    row(20240230)
                    + row(20240305, amount_bits=0x7FC12345)
                    + row(20240304, open_=99, amount_bits=0x80000000, volume=0)
                    + row(20240305, amount_bits=0xBF800000)
                    + row(20240305)
                    + row(20240306),
                )
            ]
        ),
    )
    invalid, first, descending, repeated, repeated_again, valid = rows
    assert invalid.trading_day is None
    assert not invalid.in_scope and invalid.issues == ("invalid_date",)
    assert first.amount_bits == 0x7FC12345
    assert first.issues == ("duplicate_date", "non_finite_amount")
    assert descending.amount_bits == 0x80000000
    assert descending.issues == (
        "descending_date",
        "invalid_ohlc",
        "zero_volume",
        "zero_amount",
    )
    assert repeated.issues == ("duplicate_date", "negative_amount")
    assert repeated_again.issues == ("duplicate_date",)
    assert [r for r in rows if r.eligible] == [valid]


@pytest.mark.parametrize(
    ("payload", "classification"),
    [
        (b"not a ZIP", "tdx_history_zip_invalid"),
        (zip_bytes([]), "tdx_history_zip_bounds"),
        (zip_bytes([("sh/lday/sh000001.day", row())]), "tdx_history_no_stock_members"),
        (zip_bytes([(SH_PATH, row())]), "tdx_history_member_missing"),
        (zip_bytes([(SZ_PATH, b"")]), "tdx_history_empty_member"),
        (zip_bytes([(SZ_PATH, row() + b"x")]), "tdx_history_truncated_record"),
        (
            zip_bytes([(SZ_PATH, row()), (SZ_PATH.upper().replace("/", "\\"), row())]),
            "tdx_history_duplicate_member",
        ),
    ],
)
def test_rejects_bad_archive_or_missing_member(tmp_path, payload, classification):
    with pytest.raises(history.ArchiveError, match=classification):
        replay(tmp_path, payload)


def test_verifies_whole_digest_and_selected_member_crc(tmp_path):
    payload = zip_bytes([(SZ_PATH, row())], compression=ZIP_STORED)
    with pytest.raises(history.ArchiveError, match="tdx_history_digest_mismatch"):
        replay(tmp_path, payload, digest="0" * 64)
    corrupted = bytearray(payload)
    corrupted[payload.index(row()) + 3] ^= 1
    with pytest.raises(history.ArchiveError, match="tdx_history_member_unreadable"):
        replay(tmp_path, corrupted)
    with pytest.raises(history.ArchiveError, match="tdx_history_zip_invalid"):
        replay(tmp_path, payload[:-3])


@pytest.mark.parametrize(
    ("market", "code"),
    [
        (1, "000001"),
        (0, "399001"),
        (2, "821014"),
        (2, "821033"),
        (2, "899050"),
        (2, "899601"),
        (0, "159987"),
        (1, "900987"),
        (0, "200987"),
        (0, "00198X"),
        (True, "601987"),
    ],
)
def test_rejects_non_stock_identity(market, code):
    with pytest.raises(ValueError, match="tdx_history_stock_identity"):
        history.StockWindow(market, code, START, END)


def test_requires_explicit_non_overlapping_windows(tmp_path):
    payload = zip_bytes([(SZ_PATH, row())])
    with pytest.raises(ValueError, match="tdx_history_windows_required"):
        replay(tmp_path, payload, ())
    with pytest.raises(ValueError, match="tdx_history_overlapping_windows"):
        replay(tmp_path, payload, (STOCK, STOCK))
    with pytest.raises(ValueError, match="tdx_history_window"):
        history.StockWindow(0, "001987", END, START)


class Response(BytesIO):
    status = 200

    def __init__(self, payload, headers):
        super().__init__(payload)
        self.headers = headers

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


def test_download_is_explicit_fixed_and_never_overwrites(tmp_path, monkeypatch):
    payload = zip_bytes([(SZ_PATH, row())])
    request_log = []

    class Connection:
        def __init__(self, host, *, timeout):
            request_log.append((host, timeout))

        def request(self, method, path, *, headers):
            request_log.append((method, path, headers))

        def getresponse(self):
            return Response(
                payload,
                {
                    "Date": "Wed, 06 Mar 2024 12:00:01 GMT",
                    "Last-Modified": "Wed, 06 Mar 2024 11:00:00 GMT",
                    "ETag": '"tdx-fixture"',
                    "Content-Length": str(len(payload)),
                },
            )

        def close(self):
            pass

    monkeypatch.setattr(history, "HTTPSConnection", Connection)
    directory = tmp_path / "run"
    with pytest.raises(ValueError, match="tdx_history_live_opt_in_required"):
        history.download_archive(directory)
    assert not request_log and not directory.exists()

    receipt = history.download_archive(directory, allow_live=True)
    assert receipt == json.loads((directory / history.RECEIPT_NAME).read_text())
    assert receipt["url"] == "https://data.tdx.com.cn/vipdoc/hsjday.zip"
    assert receipt["sha256"] == sha256(payload).hexdigest()
    assert receipt["download_started_at"] <= receipt["download_finished_at"]
    assert receipt["http_date"] == "Wed, 06 Mar 2024 12:00:01 GMT"
    assert receipt["http_last_modified"] == "Wed, 06 Mar 2024 11:00:00 GMT"
    assert receipt["http_etag"] == '"tdx-fixture"'
    assert receipt["bytes"] == len(payload)
    assert (directory / history.ARCHIVE_NAME).read_bytes() == payload
    assert (directory / history.ARCHIVE_NAME).stat().st_mode & 0o777 == 0o400
    assert (directory / history.RECEIPT_NAME).stat().st_mode & 0o777 == 0o400

    with pytest.raises(FileExistsError):
        history.download_archive(directory, allow_live=True)
    assert request_log == [
        ("data.tdx.com.cn", 30),
        ("GET", "/vipdoc/hsjday.zip", {"Accept-Encoding": "identity"}),
    ]


@pytest.mark.parametrize(
    ("status", "length", "classification"),
    [
        (302, "4", "tdx_history_http_status"),
        (200, "5", "tdx_history_download_length"),
        (200, "4", "tdx_history_zip_invalid"),
    ],
)
def test_download_failure_leaves_no_receipt(
    tmp_path, monkeypatch, status, length, classification
):
    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            response = Response(b"data", {"Content-Length": length})
            response.status = status
            return response

        def close(self):
            pass

    monkeypatch.setattr(history, "HTTPSConnection", Connection)
    directory = tmp_path / "run"
    with pytest.raises(ValueError, match=classification):
        history.download_archive(directory, allow_live=True)
    assert not directory.exists()


def test_crc_failure_even_in_unselected_member_prevents_seal(tmp_path, monkeypatch):
    payload = bytearray(
        zip_bytes([(SZ_PATH, row()), (SH_PATH, row(volume=17))], compression=ZIP_STORED)
    )
    pack_into("<I", payload, payload.index(row(volume=17)), 0)

    def retrieve(destination):
        destination.write(payload)
        return {"sha256": sha256(payload).hexdigest()}

    monkeypatch.setattr(history, "_read_http_archive", retrieve)
    directory = tmp_path / "run"
    with pytest.raises(
        history.ArchiveError, match="tdx_history_member_unreadable"
    ) as exc:
        history.download_archive(directory, allow_live=True)
    assert exc.value.member == SH_PATH
    assert not directory.exists()


def test_reject_scaled_volume_and_ambiguous_stock_identity(tmp_path):
    special = bytearray(row())
    pack_into("<I", special, 28, 0xC3640011)
    payload = zip_bytes([(SZ_PATH, special), (SH_PATH, row())])
    (raw,) = replay(tmp_path, payload)
    assert raw.volume_shares == 107 and raw.reserved_bits == 0xC3640011
    assert not raw.eligible and "unsupported_volume_encoding" in raw.issues

    class WrongVenue(history.StockWindow):
        @property
        def member(self):
            return SH_PATH

    with pytest.raises(history.ContractError, match="tdx_history_window"):
        replay(tmp_path, payload, (WrongVenue(0, "001987", START, END),))


def test_window_with_no_records_produces_no_synthetic_rows(tmp_path):
    window = history.StockWindow(0, "001987", END, END)
    assert replay(tmp_path, zip_bytes([(SZ_PATH, row())]), (window,)) == []


def test_rejects_non_regular_zip_member_with_stock_filename(tmp_path):
    member = ZipInfo(SZ_PATH)
    member.create_system = 3
    member.external_attr = (S_IFLNK | 0o777) << 16
    payload = zip_bytes([(member, row())])
    with pytest.raises(history.ArchiveError, match="tdx_history_member_type"):
        replay(tmp_path, payload)


def test_non_ascii_alias_cannot_supply_a_missing_stock(tmp_path):
    wrong = SZ_PATH.replace("sz", "\u017fz")
    assert wrong.casefold() == SZ_PATH
    payload = zip_bytes([(wrong, row()), (SH_PATH, row())])
    with pytest.raises(history.ArchiveError, match="tdx_history_member_missing"):
        replay(tmp_path, payload)
