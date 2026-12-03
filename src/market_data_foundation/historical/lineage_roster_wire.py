"""Bound and decode retained cash-equity directory replies for row location."""

import struct
import zlib
from types import SimpleNamespace

from market_data_foundation.canonical.model import require
from market_data_foundation.historical.tdx_p0_source import frames
from market_data_foundation.qualification.tdx_market_evidence import request_wire

_ARCHIVE_LIMIT = 2 * 1024 * 1024
_CHUNK_SIZE = 30000
_RESPONSE_HEADER = bytes.fromhex("b1cb7400")


def _matched_frames(sent, received, *, limit):
    requests, replies = frames(sent), frames(received, response=True)
    require(0 < len(requests) <= limit, "roster_wire_request_count")
    # A newly opened connection can deliver the SDK's setup reply first.
    if replies and replies[0][5:9] == bytes(4):
        setup = replies.pop(0)
        require(
            setup[:4] == _RESPONSE_HEADER and setup[10:12] == b"\x0d\x00",
            "roster_setup_response",
        )
    require(len(requests) == len(replies), "roster_wire_response_count")
    ids = set()
    offset = len(received) - sum(map(len, replies))
    for request, reply in zip(requests, replies, strict=True):
        identity = request[1:5]
        require(
            identity != bytes(4)
            and identity not in ids
            and reply[:4] == _RESPONSE_HEADER
            and reply[5:9] == identity
            and reply[10:12] == request[10:12],
            "roster_wire_response_identity",
        )
        ids.add(identity)
        yield request, reply, offset
        offset += len(reply)


def _payload(frame, minimum, maximum):
    expected = struct.unpack_from("<H", frame, 14)[0]
    require(minimum <= expected <= maximum, "roster_wire_payload_budget")
    body = frame[16:]
    if len(body) != expected:
        decoder = zlib.decompressobj()
        body = decoder.decompress(body, expected + 1)
        require(
            decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
            "roster_wire_compression",
        )
    require(len(body) == expected, "roster_wire_payload_size")
    return body


def roster_page(sent, received, request):
    """Return the verified GetCount/GetCode body and its response frame location."""
    require(
        request["operation"] in {"GetCode", "GetCount"}
        and type(request["market"]) is int
        and request["market"] in (0, 1),
        "roster_page_request",
    )
    ((query, frame, offset),) = _matched_frames(sent, received, limit=1)
    expected = request_wire(SimpleNamespace(**request), 0)
    require(
        query[:1] + query[5:] == expected[:1] + expected[5:],
        "roster_wire_request_drift",
    )
    limit = 2 if request["operation"] == "GetCount" else 2 + 29 * 1000
    body = _payload(frame, 2, limit)
    return body, dict(
        frame_byte_range=[offset, offset + len(frame)],
        body_encoding="identity" if len(frame) - 16 == len(body) else "zlib",
    )


def beijing_directory_archive(sent, received):
    """Reassemble the bounded zhb.zip download, in its exact request order."""
    chunks, offset = [], 0
    for query, reply, _ in _matched_frames(sent, received, limit=96):
        require(
            len(query) == 120
            and query[10:12] == b"\xb9\x06"
            and query[20:] == b"zhb.zip".ljust(100, b"\x00")
            and struct.unpack_from("<II", query, 12) == (offset, _CHUNK_SIZE),
            "roster_bj_chunk_request",
        )
        require(reply[4] in (0x0C, 0x1C), "roster_bj_response_header")
        require(
            not chunks or len(chunks[-1]) == _CHUNK_SIZE, "roster_bj_chunk_termination"
        )
        body = _payload(reply, 4, 4 + _CHUNK_SIZE)
        chunk = body[4:]
        require(struct.unpack_from("<I", body)[0] == len(chunk), "roster_bj_chunk_size")
        offset += len(chunk)
        require(offset <= _ARCHIVE_LIMIT, "roster_bj_archive_budget")
        chunks.append(chunk)
    require(chunks and len(chunks[-1]) < _CHUNK_SIZE, "roster_bj_chunk_termination")
    return b"".join(chunks)
