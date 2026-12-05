"""Decode a retained cash-equity daily response and locate its business row."""

import re
import struct
import zlib
from base64 import b64decode
from datetime import datetime
from types import SimpleNamespace

from market_data_foundation.canonical.model import digest, require
from market_data_foundation.historical.tdx_p0_source import frames
from market_data_foundation.historical.tdx_roster_verification import receipt_time
from market_data_foundation.qualification.tdx_market_evidence import request_wire

_HEADER = bytes.fromhex("b1cb7400")
_PRICES = ("Open", "Close", "High", "Low")
_MAX_COUNT = 800
_MAX_ROW_BYTES = 4 + len(_PRICES) * 5 + 8  # Date, price deltas, volume and amount.


def _quote_body(capture, request, *, index=False, expected_period=9):
    sent = frames(b64decode(capture["request_wire"], validate=True))
    responses = frames(b64decode(capture["response_wire"], validate=True), True)
    require(len(sent) == 1, "tdx_daily_wire_single_request")
    expected = request_wire(SimpleNamespace(**request), 0)
    # Native index weeks use the same request with only the period word changed.
    if expected_period == 5:
        expected = expected[:20] + struct.pack("<H", expected_period) + expected[22:]
    query = sent[0]
    # Request IDs belong to the original session. Compare the other bytes
    # against the existing encoder, including market, code, period and range.
    require(
        query[:1] + query[5:] == expected[:1] + expected[5:],
        "tdx_wire_request_drift",
    )
    require(1 <= len(responses) <= 2, "tdx_daily_wire_single_response")
    if len(responses) == 2:
        setup = responses[0]
        require(
            setup[:4] == _HEADER
            and setup[5:9] == bytes(4)
            and setup[10:12] == b"\x0d\x00",
            "tdx_daily_wire_unexpected_response",
        )
    response = responses[-1]
    require(
        response[:4] == _HEADER
        and response[5:9] == query[1:5]
        and response[10:12] == query[10:12],
        "tdx_response_identity",
    )
    size = struct.unpack_from("<H", response, 14)[0]
    require(
        2 <= size <= 2 + request["count"] * (_MAX_ROW_BYTES + (4 if index else 0)),
        "tdx_daily_wire_payload_budget",
    )
    body = response[16:]
    if len(body) != size:
        inflater = zlib.decompressobj()
        body = inflater.decompress(body, size + 1)
        require(
            inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail,
            "tdx_daily_wire_compression_shape",
        )
    require(len(body) == size, "tdx_payload_size")
    return body


def _price_delta(body, start):
    position = start
    require(position < len(body), "tdx_daily_wire_truncated_delta")
    first = body[position]
    value, shift = first & 63, 6
    while True:
        byte = body[position]
        position += 1
        if not byte & 128:
            break
        require(
            position - start < 5 and position < len(body),
            "tdx_daily_wire_delta_size",
        )
        value += (body[position] & 127) << shift
        shift += 7
    require(value < 2**31, "tdx_daily_wire_delta_range")
    return (-value if first & 64 else value), body[start:position].hex(), position


def _quantity(bits, scale):
    """Decode the SDK's positive IEEE754 single as an exact truncated integer."""
    exponent, mantissa = (bits >> 23) & 255, bits & 0x7FFFFF
    require(bits >> 31 == 0 and exponent != 255, "tdx_daily_wire_quantity_encoding")
    if exponent:
        mantissa |= 1 << 23
    power = (exponent or 1) - 150
    return (
        (mantissa * scale) << power if power >= 0 else mantissa * scale // (1 << -power)
    )


def decode_daily_receipt(capture, *, index=False, expected_period=9):
    """Keep Type9 by default; index callers may explicitly request Type5."""
    request = capture["request"]
    require(
        type(expected_period) is int
        and (expected_period == 9 or index and expected_period == 5)
        and type(request.get("period", 9)) is int
        and request.get("period", 9) == expected_period,
        "tdx_daily_wire_period",
    )
    require(
        request["operation"] == ("GetIndex" if index else "GetKline")
        and type(request["market"]) is int
        and request["market"] in (0, 1, 2),
        "tdx_daily_wire_identity",
    )
    count_requested = request["count"]
    require(
        type(count_requested) is int and 1 <= count_requested <= _MAX_COUNT,
        "tdx_daily_wire_request_count",
    )
    require(
        receipt_time(capture["requested_at"]) <= receipt_time(capture["received_at"]),
        "tdx_daily_wire_receipt_time",
    )
    body = _quote_body(capture, request, index=index, expected_period=expected_period)
    count = struct.unpack_from("<H", body)[0]
    projection = capture["source_projection"]
    projected_rows = projection["List"] or []
    require(
        count <= count_requested
        and count == projection["Count"] == len(projected_rows),
        "tdx_wire_count_drift",
    )
    position, last, rows = 2, 0, []
    for projected in projected_rows:
        require(position + 4 <= len(body), "tdx_daily_wire_truncated_date")
        day = struct.unpack_from("<I", body, position)[0]
        position += 4
        stamp = f"{day // 10000:04}-{day // 100 % 100:02}-{day % 100:02}T15:00:00+08:00"
        datetime.fromisoformat(stamp)
        prices, deltas = [], []
        for _ in _PRICES:
            price, encoded_delta, position = _price_delta(body, position)
            prices.append(price)
            deltas.append(encoded_delta)
        op, cl, hi, lo = prices
        width = 12 if index else 8
        require(position + width <= len(body), "tdx_daily_wire_truncated_tail")
        tail = body[position : position + width]
        position += width
        volume, amount = struct.unpack_from("<II", tail)
        up, down = struct.unpack_from("<HH", tail, 8) if index else (0, 0)
        row = dict(
            Time=stamp,
            Open=last + op,
            Close=last + op + cl,
            High=last + op + hi,
            Low=last + op + lo,
            Volume=_quantity(volume, 1) * (100 if index else 1),
            Amount=_quantity(amount, 1000),
        )
        require(
            all(
                type(projected[k]) is type(v) and projected[k] == v
                for k, v in row.items()
            )
            and projected["Last"] == last
            and projected["UpCount"] == up
            and projected["DownCount"] == down,
            "tdx_daily_wire_projection_drift",
        )
        require(
            all(
                type(row[k]) is int and 0 <= row[k] < 2**63
                for k in (*_PRICES, "Volume", "Amount")
            )
            and row["Low"]
            <= min(row["Open"], row["Close"])
            <= max(row["Open"], row["Close"])
            <= row["High"],
            "tdx_daily_wire_bar_shape",
        )
        rows.append(dict(value=row, deltas=deltas, tail=tail.hex()))
        last = row["Close"]
    require(position == len(body), "tdx_daily_wire_trailing_payload")
    return rows


def wire_row_selector(capture, raw, decoded, index):
    positions = {}
    for field in ("request_wire", "response_wire"):
        value = capture[field].encode("ascii")
        matches = list(re.finditer(rb'"' + field.encode() + rb'"\s*:\s*"', raw))
        require(len(matches) == 1, "tdx_receipt_wire_locator_ambiguous")
        start = matches[0].end()
        require(raw[start : start + len(value)] == value, "tdx_receipt_wire_locator")
        positions[field] = dict(
            encoding="base64",
            file_byte_range=[start, start + len(value)],
            sha256=digest(b64decode(value, validate=True)),
        )
    response = b64decode(capture["response_wire"], validate=True)
    # The existing decoder has validated the frame sequence and projection.
    frame = frames(response, response=True)[-1]
    widths = [
        4 + sum(len(d) // 2 for d in row["deltas"]) + len(row["tail"]) // 2
        for row in decoded[: index + 1]
    ]
    start = 2 + sum(widths[:-1])
    positions["response_wire"].update(
        frame_byte_range=[len(response) - len(frame), len(response)],
        frame_header_bytes=16,
        body_encoding="identity"
        if len(frame) - 16 == struct.unpack_from("<H", frame, 14)[0]
        else "zlib",
        decoded_body_byte_range=[start, start + widths[-1]],
    )
    return positions
