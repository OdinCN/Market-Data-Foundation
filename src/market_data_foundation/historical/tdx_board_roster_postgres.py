"""Read the publication-pinned board projection through the sector workbench."""

from contextlib import contextmanager
from functools import lru_cache
from zoneinfo import ZoneInfo

from psycopg import sql
from psycopg.rows import dict_row

from market_data_foundation.canonical.model import require
from market_data_foundation.historical import tdx_board_roster_contract as board
from market_data_foundation.historical.tdx_roster import search_text


def search_rank(row, term):
    fields = (
        tuple(
            search_text(row.get(k) or "")
            for k in ("native_code", "sector_id", "legacy_id")
        ),
        (row["search_name"],),
        (row["pinyin"],),
        (row["initials"],),
    )
    for tier, predicate in enumerate((str.__eq__, str.startswith, str.__contains__)):
        for rank, values in enumerate(fields):
            if any(predicate(value, term) for value in values):
                return tier * len(fields) + rank
    return None


class BoardCatalogReader:
    def __init__(self, connection, schema, now):
        self.connection = connection
        self.schema = schema
        self.now = now
        self.members = lru_cache(maxsize=48)(self._members)

    def fetch(self, statement, params=()):
        with self.connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                sql.SQL(statement).format(s=sql.Identifier(self.schema)), params
            ).fetchall()

    def release(self, as_of=None, day=None, snapshot_id=None):
        cutoff = as_of if as_of is not None else self.now
        observed = day if day else cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
        available = self.connection.execute(
            "SELECT to_regclass(%s)", (self.schema + ".board_release",)
        ).fetchone()[0]
        rows = (
            self.fetch(
                """SELECT r.*, p.available_at
            FROM {s}.board_release_at(%s,%s,%s) p
            JOIN {s}.board_release r USING(version_id)""",
                (cutoff, observed, snapshot_id),
            )
            if available
            else []
        )
        require(snapshot_id is None or rows, "sector_snapshot_not_visible")
        return (rows[0] if rows else None), cutoff

    def _members(self, snapshot, view):
        return self.fetch(
            """SELECT i.sector_id,i.code AS native_code,i.name,i.category,i.taxonomy,
                      i.level,i.legacy_id,i.quote_code,i.quote_state,
                      i.search_name,i.pinyin,i.initials,
                      i.evidence->>'statistics_universe' AS statistics_universe,
                      i.evidence->>'unit' AS statistics_unit
            FROM {s}.board_view_member m
            JOIN {s}.board_item i USING(version_id,code)
            WHERE m.version_id=%s AND m.view_name=%s ORDER BY m.ordinal""",
            (snapshot, view),
        )

    def query(
        self,
        category,
        *,
        industry_scope=None,
        as_of=None,
        day=None,
        snapshot_id=None,
        search="",
        offset=0,
        limit=100,
    ):
        require(category in board.CATEGORIES, "sector_category")
        require(
            industry_scope is None or industry_scope in board.INDUSTRY,
            "tdx_board_industry_scope",
        )
        require(
            type(offset) is int
            and 0 <= offset <= 2147483647
            and type(limit) is int
            and 1 <= limit <= 100,
            "sector_pagination",
        )
        require(len(search) <= 128, "sector_search")
        industry_scope = industry_scope or board.DEFAULT
        view = (
            category + ":" + industry_scope
            if category in {"all", "industry"}
            else category
        )
        release, cutoff = self.release(as_of, day, snapshot_id)
        rows, counts = [], {}
        if release:
            snapshot_id = release["version_id"]
            rows = self.members(snapshot_id, view)
            counts = {
                c: len(
                    self.members(
                        snapshot_id,
                        c + ":" + industry_scope if c in {"all", "industry"} else c,
                    )
                )
                for c in board.CATEGORIES
            }
        term = search_text(search)
        if term:
            ranked = [
                (rank, index, row)
                for index, row in enumerate(rows)
                if (rank := search_rank(row, term)) is not None
            ]
            rows = [row for _, _, row in sorted(ranked)]
        total = len(rows)
        page = [
            {
                k: v
                for k, v in row.items()
                if k not in {"legacy_id", "search_name", "pinyin", "initials"}
                and (row["category"] == "statistics" or not k.startswith("statistics_"))
            }
            for row in rows[offset : offset + limit]
        ]
        return dict(
            category=category,
            industry_scope=industry_scope,
            snapshot_id=snapshot_id,
            rows=page,
            total=total,
            offset=offset,
            limit=limit,
            counts=counts,
            next_offset=offset + limit if offset + limit < total else None,
            search_as_of=cutoff.isoformat(),
            available_at=release["available_at"].isoformat() if release else None,
            classification_date=release["classification_date"].isoformat()
            if release
            else None,
            received_at=release["received_at"].isoformat()
            if release and release["received_at"]
            else None,
            source_at=release["source_at"].isoformat()
            if release and release["source_at"]
            else None,
            native_industry=release["native_industry"] if release else None,
            coverage_complete=bool(release)
            and (category != "statistics" or not release["pending_statistics"]),
            statistics_pending_count=len(release["pending_statistics"])
            if release
            else None,
            statistics_pending=release["pending_statistics"]
            if release and category == "statistics"
            else [],
            provider_requests=0,
            mode=release["mode"] if release else None,
            state="CATEGORY_UNAVAILABLE"
            if not release
            else "NO_MATCH"
            if not page
            else "LIVE_AVAILABLE"
            if release["mode"] == "live"
            else "REPLAY_AVAILABLE",
        )

    def has_data(self):
        release, _ = self.release()
        return release is not None

    def status(self):
        release, _ = self.release()
        return dict(
            read=True,
            collect=False,
            snapshot_id=release["version_id"] if release else None,
            state="AVAILABLE" if release else "CATEGORY_UNAVAILABLE",
            provider_requests=0,
        )

    def detail(self, *, sector_id, snapshot_id, as_of=None, day=None):
        release, _ = self.release(as_of, day, snapshot_id)
        require(release is not None, "sector_snapshot_not_visible")
        rows = self.fetch(
            """SELECT i.sector_id,i.code AS native_code,i.legacy_id,i.name,i.category,
                i.taxonomy,i.level,i.quote_code,i.quote_state,i.evidence,
                ARRAY(SELECT m.view_name FROM {s}.board_view_member m
                      WHERE (m.version_id,m.code)=(i.version_id,i.code)
                      ORDER BY m.view_name) AS memberships,
                to_jsonb(n)-'version_id' AS node
            FROM {s}.board_item i
            LEFT JOIN {s}.board_node n
                ON (n.version_id,n.taxonomy,n.ref)=(i.version_id,i.taxonomy,i.node_ref)
            WHERE i.version_id=%s AND (i.sector_id=%s OR i.legacy_id=%s)""",
            (snapshot_id, sector_id, sector_id),
        )
        require(len(rows) == 1, "sector_identity_not_in_snapshot")
        originals = self.fetch(
            "SELECT sha256 FROM {s}.board_original WHERE version_id=%s ORDER BY sha256",
            (snapshot_id,),
        )
        return dict(
            snapshot_id=snapshot_id,
            row=dict(rows[0], originals=originals),
            provider_requests=0,
        )


def board_roster_session(schema, *, connector=None):
    from market_data_foundation.canonical.postgres import validate_schema

    validate_schema(schema)
    if connector is None:
        from market_data_foundation.storage.tdx_p0 import connect

        connector = connect

    @contextmanager
    def read():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            connection.execute("SET LOCAL statement_timeout = '15s'")
            now = connection.execute("SELECT transaction_timestamp()").fetchone()[0]
            yield BoardCatalogReader(connection, schema, now)

    return read
