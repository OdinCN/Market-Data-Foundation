"""Resolve board identities within a single retained directory and config package.

The caller binds the acquisition, release and visibility cutoffs. Never look up
a current version, infer a quote, or use a name to select the first board.
"""

import re
from collections import defaultdict
from dataclasses import dataclass

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.tdx_board_statistic_evidence import (
    statistic_proofs,
)
from market_data_foundation.historical.tdx_board_view_evidence import board_views
from market_data_foundation.historical.tdx_config_archive import replay_config
from market_data_foundation.historical.tdx_roster import search_text

_CATALOG_FILES = {"tdxzs3.cfg", "tdxzs.cfg", "incon.dat", "ilong.dat", "ihelp.dat"}
_CLASS = {
    "2": ("industry", "ordinary", "tdxhy.tdx"),
    "12": ("industry", "research", "tdxhy.sw"),
    "3": ("region", "tdx", "tdx"),
    "4": ("concept", "tdx", "tdx"),
    "5": ("style", "tdx", "tdx"),
}
_TAXONOMY = {"#TDXNHY": "ordinary", "#TDXRSHY": "research", "#TDXXHYFL": "tdx_new"}
_ALIAS_CATEGORY = {"1": "concept", "2": "style"}
_KEYS = (
    "native_code",
    "sector_id",
    "quote_code",
    "legacy_id",
    "name",
    "directory_name",
    "node_name",
)


@dataclass(frozen=True)
class BoardIdentities:
    rows: tuple[dict, ...]
    unverified_aliases: tuple[dict, ...]
    coverage: dict
    source_version: str
    archive_sha256: str
    archive_members: dict[str, str]


def _lines(data):
    parts = data.splitlines()
    require(
        0 < len(parts) <= 32768 and max(map(len, parts)) <= 4096,
        "sector_identity_file_budget",
    )
    try:
        return [part.decode("gb18030") for part in parts]
    except UnicodeDecodeError:
        raise ContractError("sector_identity_file_encoding") from None


def _codes(lines):
    records = {}
    for number, line in enumerate(lines, 1):
        parts = line.split("|")
        require(len(parts) == 6 and all(parts), "sector_identity_config_format")
        name, code, kind, subtype, flag, ref = parts
        require(
            re.fullmatch("[0-9]{6}", code) and code not in records and kind in _CLASS,
            "sector_identity_config_code",
        )
        records[code] = (number, name, kind, subtype, flag, ref)
    return records


def _nodes(lines, nodes):
    taxonomy = None
    retained = {}
    for i, line in enumerate(lines, 1):
        if line.startswith("#"):
            taxonomy = _TAXONOMY.get(line)
        elif taxonomy and line:
            ref, _, name = line.partition("|")
            key = (taxonomy, ref)
            require(
                name
                and re.fullmatch("[TXH](?:[0-9]{2}){1,3}", ref)
                and key not in retained,
                "sector_identity_node_format",
            )
            retained[key] = dict(
                taxonomy=taxonomy,
                ref=ref,
                name=name,
                line=i,
                parent=ref[:-2] if len(ref) > 3 else None,
                level=(len(ref) - 1) // 2,
            )
    supplied = {(n["taxonomy"], n["ref"]): n for n in nodes}
    require(
        len(supplied) == len(nodes)
        and supplied == retained
        and all(type(n["line"]) is int and type(n["level"]) is int for n in nodes),
        "sector_identity_nodes_mismatch",
    )
    return retained


def _ordinary(row, config, legacy, nodes):
    code = row["native_code"]
    number, name, kind, subtype, flag, ref = config[code]
    category, taxonomy, namespace = _CLASS[kind]
    node = nodes.get((taxonomy, ref))
    require(category != "industry" or node is not None, "sector_identity_node_missing")
    require(
        row["quote_state"] == "NATIVE_CODE"
        and row["quote_code"] == "sh" + code
        and row["legacy_id"] == f"tdx:{category}:{namespace}:{code}"
        and row["name"] == name
        and row["category"] == category
        and row["taxonomy"] == taxonomy
        and row["level"] == (node["level"] if node else None)
        and (node is None or type(row["level"]) is int)
        and type(row["config_line"]) is int
        and row["config_line"] == number
        and row["source_type"] == kind
        and row["source_subtype"] == subtype
        and row["source_flag"] == flag
        and row["source_ref"] == ref,
        "sector_identity_catalog_mismatch",
    )
    # The older subset can assign another subtype to the same identity.
    old = legacy.get(code)
    if old:
        require(
            (old[1], old[2], old[4], old[5]) == (name, kind, flag, ref),
            "sector_identity_secondary_mismatch",
        )
    return dict(
        tdxzs3_line=number,
        source_subtype=subtype,
        source_type=kind,
        source_flag=flag,
        tdxzs_line=old[0] if old else None,
        tdxzs_subtype=old[3] if old else None,
        node_line=node["line"] if node else None,
        tdxbk_lines=[],
    ), node["name"] if node else None


def _statistic(row, files, proofs):
    require(
        row["quote_code"] is None
        and row["quote_state"] == "STATISTICS_NATIVE_FIELDS"
        and row["legacy_id"] is None
        and row["taxonomy"] == "statistics"
        and row["level"] is None
        and row["source_ref"] is None
        and row["name"] == row["directory_name"],
        "sector_identity_statistic_identity",
    )
    evidence = row["statistics_evidence"]
    name, line, definition = evidence["file"], evidence["line"], evidence["definition"]
    require(
        name in {"ihelp.dat", "ilong.dat"}
        and type(line) is int
        and 1 <= line <= len(files[name])
        and isinstance(definition, str)
        and definition,
        "sector_identity_statistic_evidence",
    )
    require(
        evidence == proofs.get(row["native_code"])
        and ("context_line" not in evidence or type(evidence["context_line"]) is int),
        "sector_identity_statistic_definition",
    )
    return dict(statistics_file=name, statistics_line=line), None


def _aliases(lines, rows):
    # tdxbk has no code. Only attach it when BOTH names and class agree
    # with the numbered config entry. Keep every match, including collisions.
    targets = defaultdict(list)
    for row in rows:
        targets[row["category"], row["name"], row["source_ref"]].append(row)
    gaps = []
    for i, line in enumerate(lines, 1):
        parts = line.split("|")
        require(len(parts) == 4 and all(parts[:3]), "sector_identity_alias_format")
        kind, short, full, flag = parts
        matches = targets.get((_ALIAS_CATEGORY.get(kind), full, short))
        if not matches:
            gaps.append(dict(line=i, kind=kind, short=short, full=full, flag=flag))
            continue
        for row in matches:
            if short not in row["aliases"]:
                row["aliases"].append(short)
            row["identity_evidence"]["tdxbk_lines"].append(i)
    return tuple(gaps)


def board_identities(
    rows, *, source_version, archive_sha256, archive_members, raw, nodes
):
    """Check the complete 11C snapshot, not just hits on the requested page."""
    archive = replay_config(
        raw, source_version=source_version, archive_sha256=archive_sha256
    )
    return identities_from_archive(
        rows, nodes=nodes, archive=archive, archive_members=archive_members
    )


def identities_from_archive(
    rows, *, nodes, archive, archive_members, directory=None, view_evidence=None
):
    """Use the same verified config object as other same-acquisition reads."""
    source_version = archive.manifest.source_version
    archive_sha256 = archive.manifest.archive_sha256
    hashes = {
        m.name: m.sha256
        for m in archive.manifest.members
        if m.name in _CATALOG_FILES or m.name == "tdxbk.cfg"
    }
    require(
        isinstance(archive_members, dict)
        and set(archive_members) == _CATALOG_FILES
        and all(hashes.get(k) == v for k, v in archive_members.items()),
        "sector_identity_members_mismatch",
    )
    # tdxbk.cfg is NOT in the five-file directory digest; bind it to the
    # exact same raw archive, never to an independently selected release.
    files = {
        name: _lines(archive.read(name, source_version=source_version))
        for name in (*sorted(_CATALOG_FILES), "tdxbk.cfg")
    }
    config, legacy = _codes(files["tdxzs3.cfg"]), _codes(files["tdxzs.cfg"])
    require(
        legacy.keys() == {k for k, v in config.items() if v[2] != "12"},
        "sector_identity_secondary_coverage",
    )
    classes = _nodes(files["incon.dat"], nodes)
    rows = tuple(rows)
    names = (
        {r["native_code"]: r["directory_name"] for r in rows}
        if directory is None
        else directory
    )
    proofs = statistic_proofs(files, names, config)
    result = {}
    for row in rows:
        code = row["native_code"]
        require(
            isinstance(code, str)
            and re.fullmatch("[0-9]{6}", code)
            and code not in result
            and row["sector_id"] == "tdx:board:sh:" + code
            and isinstance(row["directory_name"], str)
            and row["directory_name"],
            "sector_identity_directory_code",
        )
        stat = row["category"] == "statistics"
        require((code in config) != stat, "sector_identity_config_mismatch")
        evidence, node_name = (
            _statistic(row, files, proofs)
            if stat
            else _ordinary(row, config, legacy, classes)
        )
        result[code] = dict(
            native_code=code,
            sector_id=row["sector_id"],
            legacy_id=row["legacy_id"],
            name=row["name"],
            directory_name=row["directory_name"],
            node_name=node_name,
            category=row["category"],
            taxonomy=row["taxonomy"],
            level=row["level"],
            quote_code=row["quote_code"],
            quote_state=row["quote_state"],
            source_ref=row["source_ref"],
            memberships=row.get("memberships", []),
            aliases=[],
            identity_evidence=evidence,
        )
    require(config.keys() <= result.keys(), "sector_identity_directory_incomplete")
    if view_evidence is not None:
        native, supplied, industry = view_evidence
        require(
            result.keys() - config.keys() == proofs.keys(),
            "sector_identity_statistics_coverage",
        )
        expected, observed_industry = board_views(config, classes, result, native)
        require(
            supplied == expected and industry == observed_industry,
            "sector_identity_views_mismatch",
        )
    records = tuple(result[code] for code in sorted(result))
    aliases = files["tdxbk.cfg"]
    gaps = _aliases(aliases, records)
    coverage = dict(
        directory=len(records),
        ordinary=len(config),
        statistics=len(records) - len(config),
        tdxzs=len(legacy),
        tdxzs3=len(config),
        tdxbk=len(aliases),
        linked_aliases=len(aliases) - len(gaps),
        unverified_aliases=len(gaps),
    )
    return BoardIdentities(
        records, gaps, coverage, source_version, archive_sha256, hashes
    )


def resolve_board(identities, search, *, offset=0, limit=100):
    """Exact normalized matches; unlike directory search, do not rank or guess."""
    require(isinstance(search, str) and len(search) <= 128, "sector_search")
    require(
        type(offset) is int
        and 0 <= offset <= 2147483647
        and type(limit) is int
        and 1 <= limit <= 100,
        "sector_pagination",
    )
    term = search_text(search)
    require(not search or term, "sector_search")
    hits = []
    for row in identities.rows:
        matched = []
        if term:
            matched = [k for k in _KEYS if search_text(row[k] or "") == term]
            if any(search_text(alias) == term for alias in row["aliases"]):
                matched.append("aliases")
            if not matched:
                continue
        hits.append(dict(row, matched_by=matched))
    gaps = [
        g
        for g in identities.unverified_aliases
        if not term or term in (search_text(g["short"]), search_text(g["full"]))
    ]
    if not term:
        state = "LIST"
    elif len(hits) > 1:
        state = "AMBIGUOUS"
    elif gaps:
        state = "UNVERIFIED"
    else:
        state = "UNIQUE" if hits else "NO_MATCH"
    return dict(
        rows=hits[offset : offset + limit],
        state=state,
        total=len(hits),
        offset=offset,
        limit=limit,
        next_offset=offset + limit if offset + limit < len(hits) else None,
        unverified_aliases=gaps,
        coverage=identities.coverage,
        archive_sha256=identities.archive_sha256,
        archive_members=identities.archive_members,
    )
