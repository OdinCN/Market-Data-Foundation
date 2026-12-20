"""Recover published board views from one retained native classification capture."""

import re
import struct
import zlib
from base64 import b64decode
from collections import defaultdict

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_board_roster_contract import INDUSTRY

_COMPOSITE = 10000
_FIXED = {
    10004: "concept",
    10005: "style",
    10006: "region",
    10008: "research_l1",
    10009: "research_l2",
    10010: "research_l3",
}
_DOMAINS = {_COMPOSITE, 10001, 10002, *_FIXED}
_ORDER = ("concept", "style", "region")
_HEADER = struct.Struct("<4sBIBHHH")


def _page(raw):
    # 0x054B carries variable-length quote values. This read validates row
    # boundaries but only consumes identity, never a price or trading fact.
    require(len(raw) >= 4, "sector_identity_classified_page")
    status, count = struct.unpack_from("<HH", raw)
    require(status == 0 and count <= 80, "sector_identity_classified_page")
    cursor, codes = 4, []
    for _ in range(count):
        require(cursor + 9 <= len(raw), "sector_identity_classified_page")
        market, code, _ = struct.unpack_from("<B6sH", raw, cursor)
        require(market == 1 and code.isdigit(), "sector_identity_classified_code")
        codes.append(code.decode("ascii"))
        cursor += 9
        for fields, padding in ((9, 4), (8, 56)):
            for _ in range(fields):
                bound = min(cursor + 6, len(raw))
                while cursor < bound and raw[cursor] & 128:
                    cursor += 1
                require(cursor < bound, "sector_identity_classified_varint")
                cursor += 1
            cursor += padding
    require(cursor == len(raw), "sector_identity_classified_tail")
    return codes


def _capture(event, domain):
    request = b64decode(event["request_wire"], validate=True)
    response = b64decode(event["response_wire"], validate=True)
    raw = b64decode(event["source_projection"], validate=True)
    start = event["start"]
    require(
        event["success"] is True
        and type(start) is int
        and 0 <= start <= 65535
        and type(event["market"]) is int
        and event["market"] == 1
        and event["count"] == 100
        and event["period"] == 9
        and event["request_wire_writes"] == 1
        and len(request) == 30
        and request[0] == 0x0C
        and request[5:]
        == struct.pack("<B12H", 1, 20, 20, 0x054B, domain, 0, start, 100, 0, 5, 0, 1, 0)
        and len(response) >= _HEADER.size,
        "sector_identity_classified_request",
    )
    prefix, control, id_, reserved, command, packed, size = _HEADER.unpack_from(
        response
    )
    require(
        prefix == b"\xb1\xcb\x74\x00"
        and (control == 0x1C or control == 0x0C and raw == bytes(4))
        and id_ == int.from_bytes(request[1:5], "little")
        and reserved == 0
        and command == 0x054B
        and packed == len(response) - _HEADER.size
        and size == len(raw),
        "sector_identity_classified_response",
    )
    payload = response[_HEADER.size :]
    if packed != size:
        decoder = zlib.decompressobj()
        try:
            payload = decoder.decompress(payload, size + 1)
        except zlib.error:
            raise ContractError("sector_identity_classified_payload") from None
        require(
            decoder.eof and not decoder.unconsumed_tail and not decoder.unused_data,
            "sector_identity_classified_payload",
        )
    require(payload == raw, "sector_identity_classified_payload")
    return _page(raw)


def _page_codes(pages):
    codes = []
    for index, (offset, batch) in enumerate(pages):
        require(
            offset == len(codes) and bool(batch) == (index < len(pages) - 1),
            "sector_identity_classified_pages",
        )
        codes.extend(batch)
    require(len(set(codes)) == len(codes), "sector_identity_classified_duplicate")
    return codes


def classified_views(events):
    """Decode all fixed domains, plus both reads of the native composite."""
    require(0 < len(events) <= 512, "sector_identity_classified_budget")
    pages = defaultdict(list)
    for event in events:
        selector = re.fullmatch(r"(1[0-9]{4}):([01])", event["code"])
        require(selector is not None, "sector_identity_classified_scope")
        domain, visit = map(int, selector.groups())
        require(
            domain in _DOMAINS and (visit == 0 or domain == _COMPOSITE),
            "sector_identity_classified_scope",
        )
        pages[domain, visit].append((event["start"], _capture(event, domain)))
    require(
        set(pages) == {(d, 0) for d in _DOMAINS} | {(_COMPOSITE, 1)},
        "sector_identity_classified_scope",
    )
    native = {d: _page_codes(pages[d, 0]) for d in _DOMAINS}
    require(
        native[_COMPOSITE] == _page_codes(pages[_COMPOSITE, 1]),
        "sector_identity_composite_changed",
    )
    return native


def board_views(config, nodes, rows, native):
    """Rebuild 11C's five industry scopes and native/synthetic all views."""
    parents = {(n["taxonomy"], n["parent"]) for n in nodes.values() if n["parent"]}
    groups = {key: [] for key in (*_ORDER, *INDUSTRY)}
    for code in config:
        row = rows[code]
        category, taxonomy = row["category"], row["taxonomy"]
        if category != "industry":
            groups[category].append(code)
            continue
        level = row["level"]
        leaf = (taxonomy, row["source_ref"]) not in parents
        if taxonomy == "ordinary":
            if level == 2:
                groups["ordinary_l2"].append(code)
            if level >= 2 and leaf:
                groups["ordinary_detail"].append(code)
        else:
            if level in {1, 2}:
                groups[f"research_l{level}"].append(code)
            if level >= 2 and leaf:
                groups["research_l3"].append(code)

    # The first two industry selectors (10001/10002) are node defaults; only
    # the fixed selectors assert a taxonomy. The composite may use any scope.
    for domain, group in _FIXED.items():
        require(
            set(native[domain]) == set(groups[group]), "sector_identity_native_view"
        )
        groups[group] = native[domain]
    composite = native[_COMPOSITE]
    require(set(composite) <= config.keys(), "sector_identity_native_view")
    industry = {c for c in composite if rows[c]["category"] == "industry"}
    match = [k for k in INDUSTRY if set(groups[k]) == industry]
    require(len(match) == 1, "sector_identity_native_industry")
    common = [c for c in composite if c not in industry]
    require(
        set(groups["concept"] + groups["region"]) <= set(common),
        "sector_identity_native_view",
    )
    common.sort(key=lambda code: _ORDER.index(rows[code]["category"]))
    result = {f"industry:{k}": groups[k] for k in INDUSTRY}
    result.update({k: groups[k] for k in _ORDER})
    result.update(
        {
            f"all:{k}": composite if k == match[0] else groups[k] + common
            for k in INDUSTRY
        }
    )
    result["statistics"] = sorted(rows.keys() - config.keys())
    return result, match[0]
