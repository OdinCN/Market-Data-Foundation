"""Offline index frames, sharing integer/float32 decoding across explicit periods."""

import math
import struct
import zlib
from base64 import b64decode
from datetime import date, datetime

from market_data_foundation.canonical.model import digest, require
from market_data_foundation.historical.lineage_stock_weekly_wire import exact_time
from market_data_foundation.historical.lineage_stock_wire import decode_daily_receipt
from market_data_foundation.historical.tdx_p0_source import frames

FIELDS = ("open", "high", "low", "close", "volume", "amount")
STANDARD_UNITS = "TDX_STANDARD_INDEX_POINTS_LOTS_CNY"
STANDARD_PRICE_ONLY = "TDX_STANDARD_INDEX_POINTS_ACTIVITY_UNVERIFIED"
EXHQ_UNITS = "EXHQ_NATIVE_INDEX_PRICE_ACTIVITY_UNVERIFIED"


def quote_pair(sent, received):
    """Accept one quote and optionally its delayed, id-zero setup response."""
    requests, responses = frames(sent), frames(received, True)
    require(len(requests) == 1 and 1 <= len(responses) <= 2, "index_wire_pair_count")
    if len(responses) == 2:
        setup = responses[0]
        require(
            setup[:4] == bytes.fromhex("b1cb7400")
            and setup[5:9] == bytes(4)
            and setup[10:12] == b"\x0d\x00",
            "index_wire_setup",
        )
    request, response = requests[0], responses[-1]
    require(
        response[:4] == bytes.fromhex("b1cb7400")
        and response[5:9] == request[1:5]
        and response[10:12] == request[10:12],
        "index_wire_response_identity",
    )
    size = struct.unpack_from("<H", response, 14)[0]
    require(2 <= size <= 65535, "index_wire_body_budget")
    body = response[16:]
    if len(body) != size:
        inflater = zlib.decompressobj()
        body = inflater.decompress(body, size + 1)
        require(
            inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail,
            "index_wire_compression",
        )
    require(len(body) == size, "index_wire_body_size")
    return request, response, body


def decode_capture(capture, route, *, expected_period=9):
    """Validate both retained envelope variants; never construct a source."""
    require(
        type(expected_period) is int and expected_period in {9, 5},
        "index_capture_expected_period",
    )
    channel, market, category, code = route
    operation = "GetIndex" if channel == "standard" else "ExBars"
    modern = "request" in capture
    request = capture["request"] if modern else capture
    require(
        capture["success"] is True
        and capture["operation"] == operation
        and request.get("operation", operation) == operation
        and type(request["market"]) is int
        and request["market"] == market
        and request["code"] == (code if modern else ("sz", "sh", "bj")[market] + code)
        and type(request["period"]) is int
        and request["period"] == expected_period
        and type(request["start"]) is int
        and 0 <= request["start"] < (2**16 if channel == "standard" else 2**32)
        and type(request["count"]) is int
        and 1 <= request["count"] <= 800,
        "index_capture_request_identity",
    )
    if not modern:
        require(
            channel == "standard"
            and type(capture["request_wire_writes"]) is int
            and capture["request_wire_writes"] == 1,
            "index_capture_writes",
        )
    started, received = (
        exact_time(capture[k]) for k in ("requested_at", "received_at")
    )
    require(started <= received, "index_capture_clock")
    if modern:
        require(received <= exact_time(capture["completed_at"]), "index_capture_clock")
    sent, raw = (
        b64decode(capture[k], validate=True) for k in ("request_wire", "response_wire")
    )
    query, response, body = quote_pair(sent, raw)
    if channel == "standard":
        # GetIndex shares request/price/quantity encoding with GetKline.
        # Its tail adds breadth counts and scales SDK volume by 100.
        normalized = dict(
            capture,
            request=dict(request, operation=operation, code=code),
        )
        decoded = decode_daily_receipt(
            normalized, index=True, expected_period=expected_period
        )
        rows = [item["value"] for item in decoded]
        widths = [4 + sum(len(d) // 2 for d in v["deltas"]) + 12 for v in decoded]
        starts, position = [], 2
        for width in widths:
            starts.append([position, position + width])
            position += width
    else:
        require(modern and category is not None, "index_exhq_envelope")
        payload = bytes([market]) + code.encode("ascii").ljust(9, b"\0")
        payload += struct.pack(
            "<HHIH", expected_period, 1, request["start"], request["count"]
        )
        require(
            len(query) == 32 and query[10:12] == b"\xff\x23" and query[12:] == payload,
            "index_exhq_request_wire",
        )
        require(len(body) >= 20 and body[:18] == payload[:18], "index_exhq_body_route")
        count = struct.unpack_from("<H", body, 18)[0]
        require(
            0 < count <= request["count"] and len(body) == 20 + 32 * count,
            "index_exhq_body_shape",
        )
        rows, starts = [], []
        for i in range(count):
            offset = 20 + i * 32
            day = struct.unpack_from("<I", body, offset)[0]
            stamp = (
                date(day // 10000, day // 100 % 100, day % 100).isoformat() + " 15:00"
            )
            op, hi, lo, cl, amount, trade, price = struct.unpack_from(
                "<fffffIf", body, offset + 4
            )
            require(
                all(math.isfinite(v) for v in (op, hi, lo, cl, price))
                and 0 < lo <= min(op, cl) <= max(op, cl) <= hi,
                "index_exhq_prices",
            )
            rows.append(
                dict(
                    datetime=stamp,
                    open=op,
                    high=hi,
                    low=lo,
                    close=cl,
                    position=struct.unpack_from("<I", body, offset + 20)[0],
                    trade=trade,
                    price=price,
                    amount=amount if math.isfinite(amount) else None,
                )
            )
            starts.append([offset, offset + 32])
        require(rows == capture["source_projection"], "index_exhq_projection")
    days = [date.fromisoformat(v.get("Time", v.get("datetime"))[:10]) for v in rows]
    require(days == sorted(set(days)) and days, "index_capture_dates")
    return dict(
        rows=rows,
        days=days,
        received_at=datetime.fromisoformat(capture["received_at"]),
        receipt_received_at=capture["received_at"],
        request=request,
        request_sha256=digest(sent),
        response_sha256=digest(raw),
        quote_response_sha256=digest(response),
        frame_byte_range=[len(raw) - len(response), len(raw)],
        body_encoding="identity" if len(response) - 16 == len(body) else "zlib",
        row_byte_ranges=starts,
    )
