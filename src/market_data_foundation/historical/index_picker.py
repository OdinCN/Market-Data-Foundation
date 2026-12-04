"""Compact, publication-pinned identity search for the index selector."""

import re
from collections import OrderedDict
from dataclasses import dataclass
from threading import RLock

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.index_roster_contract import SERIES
from market_data_foundation.historical.tdx_roster import name_keys, search_text

MEMBERS = """
SELECT p.official_id,p.official_code,p.official_name,p.short_name,p.full_name,
       p.series,p.operator,p.member_ordinal,
       ARRAY(SELECT m.series FROM __SCHEMA__.index_membership m
             WHERE (m.version_identity,m.official_id)=(p.version_identity,p.official_id)
             ORDER BY m.series) series_memberships,
       ARRAY(SELECT o.organization_name FROM __SCHEMA__.index_organization o
             WHERE (o.version_identity,o.official_id)=(p.version_identity,p.official_id)
             AND o.organization_role='joint_developer'
             ORDER BY o.organization_ordinal) joint_developers,
       ARRAY(SELECT DISTINCT n.name FROM __SCHEMA__.index_name n
             WHERE (n.version_identity,n.official_id)=(p.version_identity,p.official_id)
             ORDER BY n.name) names,
       ARRAY(SELECT c.code FROM __SCHEMA__.index_related_code c
             WHERE (c.version_identity,c.official_id)=(p.version_identity,p.official_id)
             AND c.relation_kind='aliases' ORDER BY c.code) codes,
       ARRAY(SELECT c.code FROM __SCHEMA__.index_related_code c
             WHERE (c.version_identity,c.official_id)=(p.version_identity,p.official_id)
             AND c.relation_kind='source_official_ids' ORDER BY c.relation_ordinal)
           source_official_ids,
       ARRAY(SELECT c.code FROM __SCHEMA__.index_related_code c
             WHERE (c.version_identity,c.official_id)=(p.version_identity,p.official_id)
             AND c.relation_kind IN ('related_returns','source_only_versions'))
           directory_only_codes
FROM __SCHEMA__.index_primary p WHERE p.version_identity=%s
ORDER BY p.member_ordinal,p.official_id
"""


def search_route(value):
    """Resolve only unambiguous exchange-qualified codes to one TDX route."""
    term = search_text(value)
    standard = re.fullmatch(r"(?:index:)?([012]):([0-9]{6})", term)
    if standard:
        market, code = standard.groups()
        return f"index:{market}:{code}"
    prefix = re.fullmatch(r"(sh|sz|bj)[.:-]?([0-9]{6})", term)
    suffix = re.fullmatch(r"([0-9]{6})[.:-]?(sh|sz|bj)", term)
    if prefix or suffix:
        exchange, code = prefix.groups() if prefix else suffix.groups()[::-1]
        return f"index:{('sz', 'sh', 'bj').index(exchange)}:{code}"
    if re.fullmatch(r"tdx-ex:[0-9]+:[0-9]+:[a-z0-9]{1,9}", term):
        return term
    return None


@dataclass(frozen=True)
class Member:
    row: dict
    codes: tuple[str, ...]
    names: tuple[str, ...]
    pinyin: tuple[str, ...]
    initials: tuple[str, ...]
    directory_only_codes: frozenset[str]

    @classmethod
    def build(cls, record):
        fields = (
            "official_id",
            "official_code",
            "official_name",
            "short_name",
            "series",
            "operator",
            "joint_developers",
            "source_official_ids",
        )
        row = {key: record[key] for key in fields}
        series = sorted(
            record["series_memberships"],
            key=lambda value: (value != row["series"], tuple(SERIES).index(value)),
        )
        row["series_memberships"] = series
        row["series_label"] = " / ".join(SERIES[key] for key in series)
        names = {
            name
            for name in (
                record["official_name"],
                record["short_name"],
                record["full_name"],
                *record["names"],
            )
            if name
        }
        keys = [name_keys(name) for name in names]
        codes = tuple(
            search_text(code)
            for code in (
                row["official_id"],
                row["official_code"],
                *row["source_official_ids"],
                *record["codes"],
            )
        )
        names, pinyin, initials = (
            tuple(set(values)) for values in zip(*keys, strict=True)
        )
        return cls(
            row,
            codes,
            names,
            pinyin,
            initials,
            frozenset(code.lower() for code in record.get("directory_only_codes", ())),
        )

    def rank(self, term):
        fields = (self.codes, self.names, self.pinyin, self.initials)
        for tier, predicate in enumerate(
            (
                lambda value: value == term,
                lambda value: value.startswith(term),
                lambda value: term in value,
            )
        ):
            for rank, values in enumerate(fields):
                if any(predicate(value) for value in values):
                    return tier * len(fields) + rank
        return None


class IndexPicker:
    def __init__(self, reader):
        self.reader = reader
        self.cache = OrderedDict()
        self.lock = RLock()

    def query(
        self,
        *,
        search=None,
        official_id=None,
        security_id=None,
        offset=0,
        limit=10,
        as_of=None,
        snapshot_id=None,
        coverage_snapshot_id=None,
    ):
        term = search_text(search or "")
        security_id = security_id or search_route(search or "")
        require(
            bool(term or official_id or security_id) and len(search or "") <= 100,
            "index_picker_search",
        )
        require(0 <= offset <= 2147483647 and 1 <= limit <= 20, "index_picker_page")
        cutoff = as_of or self.reader.clock()
        instant(cutoff)
        self.reader.ensure_ready()
        snapshots = self.reader.fetch(
            """
            SELECT version_identity,s.xmin::text generation,s.ctid::text location
            FROM __SCHEMA__.index_eligible_snapshots(%(cutoff)s) e
            JOIN __SCHEMA__.index_snapshot s USING(version_identity)
            WHERE s.definition_identity='mdf.market.tdx.index.roster'
            AND (%(snapshot)s::text IS NULL OR s.version_identity=%(snapshot)s)
            ORDER BY e.available_at DESC,s.version_identity DESC LIMIT 1
            """,
            dict(cutoff=cutoff, snapshot=snapshot_id),
        )
        require(
            not snapshot_id or snapshots, "tdx_index_directory_snapshot_unavailable"
        )
        coverage = self.reader.coverage_context(cutoff, coverage_snapshot_id)
        version = snapshots[0]["version_identity"] if snapshots else None
        upper = coverage["coverage_snapshot_id"]
        members = self.members(snapshots[0]) if snapshots else ()
        routes = None
        if security_id and version:
            routes = {
                row["official_id"]
                for row in self.reader.fetch(
                    """
                    SELECT DISTINCT official_id FROM __SCHEMA__.index_resolved_routes(
                        %s,%s,%s)
                    WHERE security_id=%s
                    """,
                    (version, cutoff, upper, security_id),
                )
            }
        matches = self.match(members, term, official_id, routes)
        page = matches[offset : offset + limit + 1]
        rows = [dict(member.row) for member in page[:limit]]
        if routes is not None:
            for row in rows:
                row["quote_routes"] = [{"security_id": security_id}]
        return dict(
            snapshot_id=version,
            as_of=cutoff,
            coverage_snapshot_id=upper,
            rows=rows,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if len(page) > limit else None,
            provider_requests=0,
        )

    def members(self, snapshot):
        token = tuple(
            snapshot[k] for k in ("version_identity", "generation", "location")
        )
        with self.lock:
            if token not in self.cache:
                self.cache[token] = tuple(
                    Member.build(record)
                    for record in self.reader.fetch(MEMBERS, (token[0],))
                )
            self.cache.move_to_end(token)
            if len(self.cache) > 4:
                self.cache.popitem(last=False)
            return self.cache[token]

    def roster_ids(self, snapshot, search):
        """Match members once, admitting only exact catalog-only related codes."""
        term = search_text(search)
        if not term or snapshot is None:
            return None
        code = search.lower()
        return [
            m.row["official_id"]
            for m in self.members(snapshot)
            if m.rank(term) is not None or code in m.directory_only_codes
        ]

    @staticmethod
    def match(members, term, official_id, routes):
        if routes is not None:
            members = [m for m in members if m.row["official_id"] in routes]
        if official_id:
            direct = [m for m in members if m.row["official_id"] == official_id]
            return direct or [
                m for m in members if official_id in m.row["source_official_ids"]
            ]
        if routes is not None:
            return members
        matches = [(member.rank(term), member) for member in members]
        return [
            member
            for _, member in sorted(
                ((rank, member) for rank, member in matches if rank is not None),
                key=lambda match: match[0],
            )
        ]
