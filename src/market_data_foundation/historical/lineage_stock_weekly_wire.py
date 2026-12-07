"""Read-only Type5 stock decoding, sharing the qualified ETF wire primitives."""

import json
import re
import struct
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_etf_weekly_source import (
    _delta,
    _quantity,
    _quote_wire,
)
from market_data_foundation.historical.tdx_roster_verification import receipt_time

_STAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.([0-9]{1,9}))?(?:Z|[+-]\d\d:\d\d)"
)


def encode_stock_weekly(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def exact_time(raw):
    """Comparable seconds, preserving all nine source fractional digits."""
    require(isinstance(raw, str), "stock_weekly_receipt_clock_format")
    match = _STAMP.fullmatch(raw)
    require(match is not None, "stock_weekly_receipt_clock_format")
    stamp = receipt_time(raw).replace(microsecond=0)
    elapsed = stamp - datetime(1970, 1, 1, tzinfo=UTC)
    return Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(
        "0." + (match[1] or "0")
    )


def postgres_receipt_time(raw):
    """Match the retained JSON-to-timestamptz projection, including carry."""
    micros = int((exact_time(raw) * 1_000_000).quantize(Decimal(1), ROUND_HALF_EVEN))
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=micros)


def decode_stock_weekly_capture(capture, market, instrument, start, count):
    require(
        capture["success"] is True
        and capture["operation"] == "GetKline"
        and type(capture["period"]) is int
        and capture["period"] == 5
        and type(capture["market"]) is int
        and capture["market"] == market
        and capture["code"] == ("sz", "sh", "bj")[market] + instrument
        and type(capture["start"]) is int
        and capture["start"] == start
        and type(capture["count"]) is int
        and capture["count"] == count
        and type(capture["request_wire_writes"]) is int
        and capture["request_wire_writes"] == 1,
        "stock_weekly_receipt_identity",
    )
    require(
        exact_time(capture["requested_at"]) <= exact_time(capture["received_at"]),
        "stock_weekly_receipt_clock",
    )
    body, _ = _quote_wire(capture, market, instrument, count, start=start)
    projection = capture["source_projection"]
    projected = projection["List"] or []
    declared = struct.unpack_from("<H", body)[0]
    require(
        type(projection["Count"]) is int
        and declared <= count
        and declared == projection["Count"] == len(projected),
        "stock_weekly_capture_count",
    )
    position, last, rows = 2, 0, []
    for native in projected:
        require(position + 4 <= len(body), "stock_weekly_date_truncated")
        day = struct.unpack_from("<I", body, position)[0]
        stamp = f"{day // 10000:04}-{day // 100 % 100:02}-{day % 100:02}T15:00:00+08:00"
        datetime.fromisoformat(stamp)
        position += 4
        deltas, parts = [], []
        for _ in range(4):
            previous = position
            value, position = _delta(body, position)
            parts.append(value)
            deltas.append(body[previous:position].hex())
        opening, close, high, low = parts
        require(position + 8 <= len(body), "stock_weekly_quantity_truncated")
        tail = body[position : position + 8]
        volume, amount = struct.unpack("<II", tail)
        position += 8
        opening += last
        value = dict(
            Time=stamp,
            Open=opening,
            Close=opening + close,
            High=opening + high,
            Low=opening + low,
            Volume=_quantity(volume, 1),
            Amount=_quantity(amount, 1000),
        )
        require(
            all(type(native[k]) is type(v) and native[k] == v for k, v in value.items())
            and native["Last"] == last
            and native["UpCount"] == native["DownCount"] == 0
            and all(0 <= value[k] < 2**63 for k in value if k != "Time")
            and value["Low"] <= min(value["Open"], value["Close"])
            and max(value["Open"], value["Close"]) <= value["High"],
            "stock_weekly_native_projection",
        )
        rows.append(dict(value=value, deltas=deltas, tail=tail.hex()))
        last = value["Close"]
    require(position == len(body), "stock_weekly_trailing_payload")
    return rows
