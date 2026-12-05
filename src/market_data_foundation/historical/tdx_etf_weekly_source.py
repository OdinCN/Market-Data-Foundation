"""Admitted one-shot ETF Type5 source with independent native wire validation."""

import base64
import json
import re
import struct
import subprocess
import zlib
from datetime import date, datetime
from hashlib import sha256 as digest
from pathlib import Path
from types import SimpleNamespace

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.etf_weekly_readthrough import SourceResult
from market_data_foundation.historical.tdx_p0_source import frames
from market_data_foundation.qualification.tdx_market_evidence import request_wire
from market_data_foundation.runtime.tdx_watchlist import (
    V100_DRIVER_SDK_RELEASE,
    decode_json,
    verified_artifact,
)

EXPECTED_RELEASE = V100_DRIVER_SDK_RELEASE + "+etf-native-weekly-r1"
COUNT = 8
MAX_FRAME = 65536
TIMEOUT = 8


def _quote_wire(capture, market, instrument, count, *, start=0):
    sent = frames(base64.b64decode(capture["request_wire"], validate=True))
    responses = frames(base64.b64decode(capture["response_wire"], validate=True), True)
    require(len(sent) == 1 and 1 <= len(responses) <= 2, "etf_weekly_frame_count")
    request = sent[0]
    expected = request_wire(
        SimpleNamespace(
            operation="GetKline",
            market=market,
            code=instrument,
            start=start,
            count=count,
        ),
        0,
    )
    expected = expected[:20] + struct.pack("<H", 5) + expected[22:]
    require(
        request[:1] + request[5:] == expected[:1] + expected[5:],
        "etf_weekly_request_wire",
    )
    if len(responses) == 2:
        setup = responses[0]
        require(
            setup[:4] == bytes.fromhex("b1cb7400")
            and setup[5:9] == bytes(4)
            and setup[10:12] == bytes.fromhex("0d00"),
            "etf_weekly_setup_frame",
        )
    frame = responses[-1]
    require(
        frame[:4] == bytes.fromhex("b1cb7400")
        and frame[5:9] == request[1:5]
        and frame[10:12] == request[10:12],
        "etf_weekly_response_wire",
    )
    size = struct.unpack_from("<H", frame, 14)[0]
    require(2 <= size <= 8192, "etf_weekly_body_budget")
    body = frame[16:]
    if len(body) != size:
        inflater = zlib.decompressobj()
        body = inflater.decompress(body, size + 1)
        require(
            inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail,
            "etf_weekly_compression",
        )
    require(len(body) == size, "etf_weekly_body_size")
    return body, digest(frame).hexdigest()


def _delta(body, position):
    require(position < len(body), "etf_weekly_delta_truncated")
    lead = byte = body[position]
    value, shift, start = lead & 63, 6, position
    while byte & 128:
        position += 1
        require(
            position - start < 5 and position < len(body),
            "etf_weekly_delta_size",
        )
        byte = body[position]
        value += (byte & 127) << shift
        shift += 7
    require(value < 2**31, "etf_weekly_delta_range")
    return -value if lead & 64 else value, position + 1


def _quantity(bits, scale):
    """Decode the non-negative float32 quantity with exact SDK truncation."""
    exponent, mantissa = (bits >> 23) & 255, bits & 0x7FFFFF
    require(bits >> 31 == 0 and exponent != 255, "etf_weekly_quantity_encoding")
    if exponent:
        mantissa |= 1 << 23
    power = (exponent or 1) - 150
    return (
        (mantissa * scale) << power if power >= 0 else mantissa * scale // (1 << -power)
    )


def decode_etf_weekly_capture(capture, market, instrument, *, count=COUNT):
    """Check pinned origin identity and cross-check integer slots against the SDK."""
    code = ("sz", "sh")[market] + instrument
    require(
        capture.get("success") is True
        and capture.get("operation") == "GetKline"
        and capture.get("period") == 5
        and capture.get("market") == market
        and capture.get("code") == code
        and capture.get("start") == 0
        and capture.get("count") == count,
        "etf_weekly_capture_identity",
    )
    requested_raw, received_raw = capture["requested_at"], capture["received_at"]
    requested, received = map(datetime.fromisoformat, (requested_raw, received_raw))
    require(
        requested.utcoffset() is not None
        and received.utcoffset() is not None
        and requested <= received,
        "etf_weekly_capture_time",
    )
    body, sha = _quote_wire(capture, market, instrument, count)
    result = capture["source_projection"]
    projections = result["List"] or []
    declared = struct.unpack_from("<H", body)[0]
    require(
        declared <= count and declared == result["Count"] == len(projections),
        "etf_weekly_capture_count",
    )
    rows, position, prior_close = [], 2, 0
    for native in projections:
        require(position + 4 <= len(body), "etf_weekly_date_truncated")
        encoded_day = struct.unpack_from("<I", body, position)[0]
        day = date(encoded_day // 10000, encoded_day // 100 % 100, encoded_day % 100)
        position += 4
        opening, position = _delta(body, position)
        closing, position = _delta(body, position)
        high, position = _delta(body, position)
        low, position = _delta(body, position)
        require(position + 8 <= len(body), "etf_weekly_quantity_truncated")
        volume, amount = struct.unpack_from("<II", body, position)
        position += 8
        opening += prior_close
        decoded = dict(
            Open=opening,
            Close=opening + closing,
            High=opening + high,
            Low=opening + low,
            Volume=_quantity(volume, 1),
            Amount=_quantity(amount, 1000),
        )
        require(
            datetime.fromisoformat(native["Time"]).date() == day
            and native["Last"] == prior_close
            and all(
                type(native[key]) is int and native[key] == val and 0 <= val < 2**63
                for key, val in decoded.items()
            )
            and decoded["Low"] <= min(decoded["Open"], decoded["Close"])
            and max(decoded["Open"], decoded["Close"]) <= decoded["High"],
            "etf_weekly_native_projection",
        )
        rows.append(
            dict(
                {key.lower() + "_native": value for key, value in decoded.items()},
                market=market,
                instrument=instrument,
                source_native_day=day,
                received_at_raw=received_raw,
                raw_sha256=sha,
            )
        )
        prior_close = decoded["Close"]
    require(position == len(body), "etf_weekly_trailing_payload")
    return tuple(rows)


def _report(raw):
    require(
        len(raw) >= 5
        and raw[:1] == b"D"
        and struct.unpack_from(">I", raw, 1)[0] == len(raw) - 5
        and len(raw) <= MAX_FRAME + 5,
        "etf_weekly_ipc_frame",
    )
    value = decode_json(raw[5:])
    require(value.get("sdk_release") == EXPECTED_RELEASE, "etf_weekly_driver_release")
    count, complete = (
        value.get("provider_requests"),
        value.get("provider_requests_complete"),
    )
    require(
        type(count) is int and count in (0, 1) and type(complete) is bool,
        "etf_weekly_request_count_unverified",
    )
    return value, count, complete


class GoEtfWeeklySource:
    def __init__(self, binary, endpoint, *, sha256):
        require(
            isinstance(sha256, str) and re.fullmatch(r"[a-f0-9]{64}", sha256),
            "etf_weekly_driver_digest",
        )
        self.binary, self.endpoint, self.sha256 = Path(binary), endpoint, sha256

    def fetch(self, plan):
        config = json.dumps(
            dict(
                endpoint=self.endpoint,
                timeout_seconds=TIMEOUT,
                market=plan.market,
                instrument=plan.instrument,
            )
        ).encode()
        raw = b"C" + struct.pack(">I", len(config)) + config
        try:
            with verified_artifact(self.binary, self.sha256) as (executable, fd):
                child = subprocess.run(
                    [executable, "--etf-weekly-live"],
                    input=raw,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=TIMEOUT + 2,
                    pass_fds=(fd,),
                    check=False,
                )
        except subprocess.TimeoutExpired:
            return SourceResult(failed=True, provider_requests_complete=False)
        except ContractError, OSError:
            return SourceResult(failed=True)

        try:
            report, count, complete = _report(child.stdout)
        except ContractError, TypeError, ValueError:
            return SourceResult(failed=True, provider_requests_complete=False)
        if child.returncode or report.get("classification") != "retained_raw":
            return SourceResult(
                provider_requests=count,
                provider_requests_complete=complete,
                failed=True,
            )
        try:
            require(count == 1 and complete, "etf_weekly_capture_incomplete")
            rows = decode_etf_weekly_capture(report, plan.market, plan.instrument)
        except ContractError, KeyError, TypeError, ValueError, zlib.error:
            return SourceResult(
                provider_requests=count,
                provider_requests_complete=complete,
                failed=True,
            )
        return SourceResult(rows, count, complete)
