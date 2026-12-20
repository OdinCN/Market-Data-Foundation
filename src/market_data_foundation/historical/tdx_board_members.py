"""One observed concept basket. No extrapolation to other boards or dates."""

import re
from hashlib import sha256

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_board_identity import resolve_board
from market_data_foundation.historical.tdx_board_identity_read import (
    read_board_snapshot,
)
from market_data_foundation.historical.tdx_roster import search_text

_FILE = "spblock.dat"
_NAME = "含可转债"
_BOARD = "880524"
_MARKETS = {"0": "SZ", "1": "SH", "2": "BJ"}
_KEY = re.compile("[0-9]{7}")


def _basket(data):
    """Section names are not codes. Only collect keys under the exact header."""
    try:
        lines = data.decode("gb18030").splitlines()
    except UnicodeDecodeError:
        raise ContractError("sector_members_encoding") from None
    require(0 < len(lines) <= 131072, "sector_members_budget")
    header, current, others, keys = None, None, [], {}
    for line, value in enumerate(lines, 1):
        if value.startswith("#"):
            name = value[1:]
            require(
                0 < len(name) <= 128 and name.isprintable() and name == name.strip(),
                "sector_members_header",
            )
            current = dict(name=name, line=line)
            if search_text(name) == _NAME:
                require(name == _NAME and header is None, "sector_members_header")
                header = current
            else:
                others.append(current)
                require(len(others) <= 1024, "sector_members_budget")
            continue
        require(current is not None, "sector_members_header")
        if current is header:
            require(_KEY.fullmatch(value), "sector_members_key")
            require(value not in keys, "sector_members_duplicate")
            keys[value] = line
    require(header and keys, "sector_members_missing")
    return header, others, keys


def read_board_members(
    directory,
    *,
    search=_BOARD,
    market=None,
    code=None,
    offset=0,
    limit=100,
    **selection,
):
    """Resolve the board and the raw market/code pairs from the SAME acquisition."""
    require(search and isinstance(search, str), "sector_search")
    require(
        (market is None and code is None)
        or (
            market in _MARKETS
            and isinstance(code, str)
            and re.fullmatch("[0-9]{6}", code)
        ),
        "sector_members_security",
    )
    require(
        type(offset) is int
        and 0 <= offset <= 2147483647
        and type(limit) is int
        and 1 <= limit <= 100,
        "sector_pagination",
    )
    identities, archive, metadata = read_board_snapshot(directory, **selection)
    data = archive.read(_FILE, source_version=identities.source_version)
    header, others, keys = _basket(data)
    target = resolve_board(identities, _NAME)
    query = target if search == _NAME else resolve_board(identities, search)
    state = query["state"]
    board = query["rows"][0] if state == "UNIQUE" else None
    # Even an exact code lookup must not bypass a collision on the *file* side.
    bound = target["state"] == "UNIQUE" and (
        target["rows"][0]["native_code"] == _BOARD
        and target["rows"][0]["category"] == "concept"
        and target["rows"][0]["name"] == _NAME
        and "concept" in target["rows"][0]["memberships"]
    )
    if not bound:
        others.append(header)
    matched = []
    count = None
    if board is not None:
        if bound and board["native_code"] == _BOARD:
            count = len(keys)
            if market is None:
                state = "MEMBERS"
                matched = list(keys)
            else:
                key = market + code
                matched = [key] if key in keys else []
                state = "MEMBER" if matched else "NON_MEMBER"
        else:
            state = "UNCOVERED"
    rows = [
        dict(
            sector_id=board["sector_id"],
            raw_key=key,
            raw_market=key[0],
            market=_MARKETS.get(key[0]),
            code=key[1:],
            line=keys[key],
        )
        for key in matched[offset : offset + limit]
    ]
    return dict(
        **metadata,
        archive_sha256=identities.archive_sha256,
        archive_members={**identities.archive_members, _FILE: sha256(data).hexdigest()},
        source_file=_FILE,
        security=dict(raw_market=market, market=_MARKETS[market], code=code)
        if market is not None
        else None,
        header=header,
        board=board,
        unverified_aliases=query["unverified_aliases"],
        board_matches=query["total"],
        coverage=dict(
            **identities.coverage,
            headers=len(others) + int(bound),
            mapped_headers=int(bound),
            unmapped_markets=sum(key[0] not in _MARKETS for key in keys)
            if bound
            else None,
        ),
        unmapped=others,
        observation_only=True,
        state=state,
        member_count=count,
        rows=rows,
        total=len(matched),
        offset=offset,
        limit=limit,
        next_offset=offset + limit if offset + limit < len(matched) else None,
    )
