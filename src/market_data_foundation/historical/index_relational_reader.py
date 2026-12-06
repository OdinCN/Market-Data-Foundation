"""Bounded read-only official index catalog over published relational facts."""

from collections import Counter, OrderedDict, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import RLock

from psycopg import sql
from psycopg.errors import RaiseException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from market_data_foundation.canonical.model import require
from market_data_foundation.canonical.postgres import PostgresLedger, validate_schema
from market_data_foundation.historical import index_roster_contract as contract
from market_data_foundation.historical.index_picker import IndexPicker, search_route
from market_data_foundation.historical.index_roster_projection import (
    COVERAGE_DETAILS,
    summary_row,
    validate_projection,
)


class IndexRelationalUnavailable(RuntimeError):
    def __init__(self, classification):
        super().__init__(classification)
        self.classification = classification


def matches_directory_search(row, term):
    return term in f"{row['instrument']} {row.get('name') or ''}".casefold()


def legacy_directory_facets(rows, q):
    """Preserve old facet scope and ordering, including a zero unclassified bin."""
    decorated = [contract.decorate(row) for row in rows]
    publishers = sorted(
        {
            identity["publisher"]
            for row in decorated
            for identity in row["official_identities"]
            if identity.get("publisher") is not None
        }
    )
    markets = sorted(
        {row["quote_market"] for row in decorated if row["quote_market"] is not None}
    )
    term = q["search"].casefold()
    grouped = q["metadata_only"]
    indices_only = grouped or q["index_category"] != "all"
    matching = []
    for row in decorated:
        if indices_only and row["identity_status"] == "TDX_LOCAL_SERIES":
            continue
        if not matches_directory_search(row, term) and not (
            grouped
            and any(
                term in (route.get("name") or "").casefold()
                for route in row.get("candidate_routes") or []
            )
        ):
            continue
        matching.append(row)
    if indices_only:
        products = {}
        for row in sorted(
            matching,
            key=lambda r: (
                -len(r.get("tested_periods") or []),
                r["quote_channel"] != "standard",
                r["security_id"],
            ),
        ):
            ids = tuple(sorted({m["official_id"] for m in row["official_identities"]}))
            key = (ids, row["instrument"]) if ids else row["security_id"]
            products.setdefault(key, row)
        matching = list(products.values())
    categories = Counter(row["index_category"] for row in matching)
    categories.setdefault("unclassified", 0)
    return dict(
        index_categories=[
            dict(value="all", label="全部指数", count=sum(categories.values())),
            *[
                dict(
                    value=key,
                    label="未分类" if key == "unclassified" else key,
                    count=count,
                )
                for key, count in sorted(categories.items())
            ],
        ],
        publishers=publishers,
        quote_markets=markets,
    )


class RelationalIndexCatalogReader:
    def __init__(
        self, ledger, *, clock=lambda: datetime.now(UTC), daily_inventory=None
    ):
        self.ledger, self.clock = ledger, clock
        self.daily_inventory = daily_inventory
        self._official_cache = OrderedDict()
        self._official_lock = RLock()
        self._picker = IndexPicker(self)
        self.picker = self._picker.query
        require(hasattr(ledger, "connection"), "index_relational_postgres_required")
        self.schema = validate_schema(ledger.schema)
        found = ledger.connection.execute(
            "SELECT to_regclass(%s)", (self.schema + ".index_relational_state",)
        ).fetchone()[0]
        if found is None:
            raise IndexRelationalUnavailable("index_relational_not_ready")
        state = self.fetch(
            "SELECT revision FROM __SCHEMA__.index_relational_state WHERE singleton"
        )
        if not state or state[0]["revision"] != 1:
            raise IndexRelationalUnavailable("index_relational_not_ready")
        functions = ledger.connection.execute(
            "SELECT to_regprocedure(%s)",
            (
                self.schema
                + ".index_resolved_coverage(text,timestamp with time zone,text)",
            ),
        ).fetchone()[0]
        if functions is None:
            raise IndexRelationalUnavailable("index_relational_reader_not_installed")

    def fetch(self, statement, params=None):
        try:
            with self.ledger.connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(
                    sql.SQL(
                        statement.replace(
                            "__SCHEMA__", sql.Identifier(self.schema).as_string()
                        )
                    ),
                    params,
                    prepare=False,
                )
                return cursor.fetchall()
        except RaiseException as error:
            allowed = {
                "index_applicability_not_ready",
                "index_applicability_projection_missing",
                "index_applicability_resolver_missing",
                "index_event_summary_not_ready",
                "index_relational_not_ready",
            }
            classification = error.diag.message_primary
            if classification in allowed:
                raise IndexRelationalUnavailable(classification) from None
            raise

    def ensure_ready(self):
        state = self.fetch(
            "SELECT revision FROM __SCHEMA__.index_relational_state WHERE singleton"
        )
        if not state or state[0]["revision"] != 1:
            raise IndexRelationalUnavailable("index_relational_not_ready")

    def select(self, cutoff, snapshot_id, *, projection="full"):
        self.ensure_ready()
        rows = self.fetch(
            """
            SELECT s.version_identity, s.definition_revision,
            s.has_official_series, e.available_at,
            s.xmin::text generation,s.ctid::text location,
            CASE WHEN s.header ? 'qualification' THEN
                jsonb_build_object('qualification',s.header->'qualification')
                ELSE '{}'::jsonb END ||
                jsonb_build_object('provenance',jsonb_build_object('enumeration',
                    s.header#>'{provenance,enumeration}')) header,
            jsonb_build_object('schema',s.official_header->'schema',
                'coverage',CASE WHEN %(projection)s='summary'
                AND jsonb_typeof(s.official_header->'coverage')='object' THEN
                (s.official_header->'coverage')-%(coverage_details)s::text[]
                ELSE s.official_header->'coverage' END) official_header,
            EXISTS(SELECT FROM __SCHEMA__.index_auxiliary_code a
                WHERE a.version_identity=s.version_identity AND
                a.auxiliary_kind='return_entries_without_parent_evidence')
                has_source_only_returns
            FROM __SCHEMA__.index_eligible_snapshots(%(cutoff)s) e
            JOIN __SCHEMA__.index_snapshot s USING(version_identity)
            WHERE s.definition_identity='mdf.market.tdx.index.roster'
            AND (%(snapshot)s::text IS NULL OR s.version_identity=%(snapshot)s)
            ORDER BY e.available_at DESC, s.version_identity DESC LIMIT 1
            """,
            dict(
                cutoff=cutoff,
                snapshot=snapshot_id,
                projection=projection,
                coverage_details=list(COVERAGE_DETAILS),
            ),
        )
        require(not snapshot_id or rows, "tdx_index_directory_snapshot_unavailable")
        return rows[0] if rows else None

    def executions(self, *, as_of=None):
        """Summarize eligible directory segments without loading original bytes."""
        from market_data_foundation.canonical.model import instant

        cutoff = self.clock() if as_of is None else as_of
        instant(cutoff)
        self.ensure_ready()
        return self.fetch(
            """
            SELECT s.run_identity request_id, s.version_identity version,
            s.frozen_at created_at,
            (SELECT count(*) FROM __SCHEMA__.index_directory_row d WHERE
                d.version_identity=s.version_identity) rows,
            (SELECT array_agg(DISTINCT d.sdk ORDER BY d.sdk) FROM
                __SCHEMA__.index_directory_row d WHERE
                d.version_identity=s.version_identity) sdks,
            'COMPLETE' state, 'offline_retained_replay' origin,
            0 provider_requests
            FROM __SCHEMA__.index_eligible_snapshots(%s) e
            JOIN __SCHEMA__.index_snapshot s USING(version_identity)
            WHERE s.definition_identity='mdf.market.tdx.index.roster'
                AND s.header#>>'{provenance,mode}' IS DISTINCT FROM 'live'
            ORDER BY s.definition_revision, s.version_identity
            """,
            (cutoff,),
        )

    def coverage_context(self, cutoff, upper):
        rows = self.fetch(
            """
            SELECT s.version_identity, e.available_at
            FROM __SCHEMA__.index_eligible_snapshots(%s) e
            JOIN __SCHEMA__.index_snapshot s USING(version_identity)
            WHERE s.definition_identity='mdf.market.tdx.index.kline-coverage'
            ORDER BY e.available_at, s.version_identity
            """,
            (cutoff,),
        )
        if upper == "none":
            rows = []
        elif upper:
            matches = [r for r in rows if r["version_identity"] == upper]
            require(matches, "index_coverage_snapshot_unavailable")
            bound = matches[0]
            rows = [
                r
                for r in rows
                if (r["available_at"], r["version_identity"])
                <= (bound["available_at"], bound["version_identity"])
            ]
        return dict(
            coverage_snapshot_id=rows[-1]["version_identity"] if rows else "none",
            coverage_available_at=rows[-1]["available_at"] if rows else None,
        )

    @staticmethod
    def validate(q):
        from market_data_foundation.canonical.model import instant

        instant(q["cutoff"])
        validate_projection(
            q["projection"], q["official_id"], q["view"], q["metadata_only"]
        )
        require(q["view"] == "official_series", "tdx_index_directory_view")
        require(q["series"] in ("all", *contract.SERIES), "tdx_index_directory_series")
        require(
            isinstance(q["search"], str) and len(q["search"]) <= 100,
            "tdx_index_directory_search",
        )
        require(
            type(q["offset"]) is int
            and 0 <= q["offset"] <= 2147483647
            and type(q["limit"]) is int
            and 1 <= q["limit"] <= 100,
            "tdx_index_directory_page",
        )
        require(
            isinstance(q["index_category"], str)
            and 0 < len(q["index_category"]) <= 100,
            "tdx_index_category",
        )
        require(
            q["compiler"] is None
            or isinstance(q["compiler"], str)
            and 0 < len(q["compiler"]) <= 160,
            "tdx_index_compiler",
        )
        require(
            q["coverage_period"] in (None, *contract.PERIODS), "index_coverage_period"
        )
        require(
            q["coverage_status"] in ("all", "not_sampled", *contract.STATUSES),
            "index_coverage_status",
        )
        require(
            q["coverage_period"] is not None or q["coverage_status"] == "all",
            "index_coverage_filter_period",
        )

    def query(
        self,
        *,
        view="official_series",
        series="all",
        metadata_only=False,
        index_category="all",
        compiler=None,
        search="",
        as_of=None,
        snapshot_id=None,
        coverage_snapshot_id=None,
        coverage_period=None,
        coverage_status="all",
        offset=0,
        limit=100,
        projection="full",
        official_id=None,
        legacy_wire=False,
    ):
        q = dict(locals())
        q.pop("self")
        q["cutoff"] = as_of or self.clock()
        if compiler == "all":
            q["compiler"] = None
        self.validate(q)
        snapshot = self.select(q["cutoff"], snapshot_id, projection=projection)
        q["vid"] = snapshot["version_identity"] if snapshot else None
        q["has_official"] = bool(snapshot and snapshot["has_official_series"])
        q["enumeration"] = bool(
            snapshot and snapshot["header"].get("provenance", {}).get("enumeration")
        )
        context = self.coverage_context(q["cutoff"], coverage_snapshot_id)
        # Bind pagination and stats to the same evidence head, even if a new
        # publication arrives between individual SQL reads.
        q["upper"] = context["coverage_snapshot_id"]
        q["upper_at"] = context["coverage_available_at"]
        if legacy_wire:
            return self.legacy_query(q, snapshot)
        q["search_route"] = search_route(search)
        q["search_ids"] = (
            None if q["search_route"] else self._picker.roster_ids(snapshot, search)
        )
        data = self.official(q)
        result = dict(
            data["counts"],
            title="指数列表",
            snapshot_id=q["vid"],
            available_at=snapshot["available_at"] if snapshot else None,
            as_of=q["cutoff"],
            view=view,
            series=series,
            qualification=(
                snapshot["header"].get("qualification", contract.QUALIFICATION)
                if snapshot
                else contract.QUALIFICATION
            ),
            provider_requests=0,
            local_only=True,
            daily_inventory_status=data["daily_inventory_status"],
            definition_revision=snapshot["definition_revision"] if snapshot else None,
            **context,
        )
        result["official_series_status"] = (
            "RECORDED"
            if snapshot
            and (snapshot["official_header"] or {}).get("schema") == contract.SCHEMA
            else "NOT_RECORDED"
        )
        result["official_coverage"] = (
            (snapshot["official_header"] or {}).get("coverage") if snapshot else None
        )
        result.update(self.legacy_facets(q))
        for label in ("catalog", "filtered"):
            result["coverage_summary"][label] = self.coverage_summary(
                data[label + "_coverage"]
            )
        if projection == "summary":
            result["projection"] = projection
        if not metadata_only:
            ids = data["page_ids"] or []
            result["rows"] = self.page(q, ids, data)
            result["identity_counts"]["page"] = contract.identity_count(
                result["rows"], series
            )
            result["coverage_summary"]["page"] = contract.summary(result["rows"])
            result.update(
                offset=offset,
                limit=limit,
                next_offset=offset + limit
                if offset + limit < result["total"]
                else None,
            )
        if snapshot and snapshot["has_source_only_returns"]:
            matches = (
                self.fetch(
                    """SELECT record FROM __SCHEMA__.index_auxiliary_code
                    WHERE version_identity=%(vid)s AND
                    auxiliary_kind='return_entries_without_parent_evidence'
                    AND lower(code)=lower(%(search)s)
                    ORDER BY auxiliary_ordinal""",
                    q,
                )
                if search
                else []
            )
            result["source_only_return_matches"] = [
                r["record"]
                for r in matches
                if series in ("all", r["record"]["series"])
                and index_category
                in ("all", contract.category_filter(r["record"].get("category")))
            ]
        return result

    def metadata(self, **filters):
        return self.query(**filters, metadata_only=True)

    def legacy_query(self, q, snapshot):
        """Page retained quote routes before reading their full source evidence."""
        directory = self.legacy_directory_rows(q)
        term = q["search"].casefold()
        matching = sorted(
            (r for r in directory if matches_directory_search(r, term)),
            key=lambda r: (
                r["market"] if r["market"] is not None else 256,
                r["instrument"],
                r["security_id"],
            ),
        )
        offset, limit = q["offset"], q["limit"]
        page = matching[offset : offset + limit]
        daily = self.legacy_daily_routes(q, page)
        routes = [
            dict(
                security_id=row["security_id"],
                tested_periods=(
                    row["tested_periods"]
                    if contract.decorate(row)["identity_status"]
                    == "OFFICIAL_CATALOG_MATCH"
                    else []
                ),
                daily_available=row["security_id"] in daily,
            )
            for row in page
        ]
        self.prepare_routes(q, routes)
        return dict(
            title="指数列表",
            rows=[self.route_page_row(q, route["security_id"]) for route in routes],
            total=len(matching),
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < len(matching) else None,
            snapshot_id=q["vid"],
            available_at=snapshot["available_at"] if snapshot else None,
            as_of=q["cutoff"],
            qualification=(
                snapshot["header"].get("qualification", contract.QUALIFICATION)
                if snapshot
                else contract.QUALIFICATION
            ),
            provider_requests=0,
            local_only=True,
            definition_revision=snapshot["definition_revision"] if snapshot else None,
            **legacy_directory_facets(directory, q),
        )

    def legacy_daily_routes(self, q, page):
        if self.daily_inventory is None or not page:
            return set()
        blocked = self.revoked_periods(q)
        routes = [
            dict(security_id=row["security_id"], official_id=official_id)
            for row in page
            if row["quote_channel"] == "standard"
            and (row["security_id"], "1d") not in blocked
            for official_id in row["resolved_official_ids"]
        ]
        if not routes:
            return set()
        holdings = self.daily_inventory(
            routes, cutoff=q["cutoff"], upper=q["upper"], upper_at=q["upper_at"]
        )
        return {security_id for _, security_id in holdings or ()}

    def legacy_facets(self, q):
        return legacy_directory_facets(self.legacy_directory_rows(q), q)

    def legacy_directory_rows(self, q):
        return self.fetch(
            """
            WITH events AS MATERIALIZED (
                SELECT e.*,c.event_summary->'route' route
                FROM __SCHEMA__.index_effective_event_ids(
                    %(vid)s,%(cutoff)s,%(upper)s) e
                JOIN __SCHEMA__.index_coverage_event c
                    ON c.version_identity=e.version_identity AND c.event_id=e.event_id
                WHERE e.status='bars'
            ), incoming AS MATERIALIZED (
                SELECT DISTINCT ON (security_id) security_id,route
                FROM events ORDER BY security_id,checked_at,available_at,event_id
            ), identity_rows AS (
                SELECT e.security_id,e.official_id,e.record
                FROM __SCHEMA__.index_route_evidence e
                WHERE e.version_identity=%(vid)s
                    AND e.evidence_kind='official_identities'
                UNION
                SELECT e.security_id,r->>'official_id',r
                FROM events e CROSS JOIN LATERAL jsonb_array_elements(
                    coalesce(e.route->'official_identities','[]')) r
                WHERE NOT EXISTS(SELECT FROM __SCHEMA__.index_route_evidence old
                    WHERE old.version_identity=%(vid)s AND old.security_id=e.security_id
                    AND old.evidence_kind='official_identities'
                    AND old.official_id=e.official_id)
            ), identities AS MATERIALIZED (
                SELECT security_id,jsonb_agg(record ORDER BY official_id) records
                FROM identity_rows GROUP BY security_id
            ), directory AS MATERIALIZED (
                SELECT d.security_id,d.instrument,d.name,d.market,
                    d.quote_channel,d.quote_market,d.category_hints,
                    d.record->'candidate_routes' candidate_routes
                FROM __SCHEMA__.index_directory_row d
                WHERE d.version_identity=%(vid)s
                UNION ALL
                SELECT i.security_id,i.route->>'instrument',i.route->>'name',
                    (i.route->>'market')::integer,i.route->>'quote_channel',
                    (i.route->>'quote_market')::integer,
                    ARRAY(SELECT jsonb_array_elements_text(
                        coalesce(i.route->'category_hints','[]'))),
                    i.route->'candidate_routes'
                FROM incoming i WHERE NOT EXISTS(
                    SELECT FROM __SCHEMA__.index_directory_row d
                    WHERE d.version_identity=%(vid)s AND d.security_id=i.security_id)
            ), resolved AS MATERIALIZED (
                SELECT official_id,security_id,tested_periods
                FROM __SCHEMA__.index_resolved_routes(
                    %(vid)s,%(cutoff)s,%(upper)s)
            ), members AS MATERIALIZED (
                SELECT security_id,array_agg(DISTINCT official_id ORDER BY official_id)
                    official_ids
                FROM resolved GROUP BY security_id
            ), periods AS MATERIALIZED (
                SELECT security_id,array_agg(DISTINCT period ORDER BY period)
                    tested_periods
                FROM resolved CROSS JOIN LATERAL unnest(tested_periods) period
                GROUP BY security_id
            )
            SELECT d.*,coalesce(i.records,'[]') official_identities,
                coalesce(p.tested_periods,'{}'::text[]) tested_periods,
                coalesce(m.official_ids,'{}'::text[]) resolved_official_ids
            FROM directory d
            LEFT JOIN identities i USING(security_id)
            LEFT JOIN periods p USING(security_id)
            LEFT JOIN members m USING(security_id)
            """,
            q,
        )

    @staticmethod
    def coverage_summary(groups):
        periods = {
            p: dict.fromkeys((*contract.STATUSES, "not_sampled", "native_available"), 0)
            for p in contract.PERIODS
        }
        denominator = 0
        for row in groups or []:
            periods[row["period"]][row["status"]] = row["count"]
            periods[row["period"]]["native_available"] += row["native_available"]
            if row["period"] == "1d":
                denominator += row["count"]
        return dict(denominator=denominator, periods=periods)

    def official_coverage_facts(self, q):
        # Recheck the same guards used by the effective-event resolver before
        # any reuse. Natural publication/withdrawal and snapshot/projection
        # generations invalidate the immutable query facts, even for fixed as_of.
        generation = self.fetch(
            """SELECT CASE WHEN %(vid)s::text IS NOT NULL THEN
            __SCHEMA__.index_assert_applicability(%(vid)s) END,
            EXISTS(SELECT FROM __SCHEMA__.index_coverage_event
                WHERE event_summary IS NULL) missing_summary,
            (SELECT jsonb_agg(jsonb_build_array(identity,xmin::text,ctid::text)
                ORDER BY identity) FROM __SCHEMA__.index_publication) publications,
            (SELECT jsonb_agg(jsonb_build_array(version_identity,xmin::text,ctid::text)
                ORDER BY version_identity) FROM __SCHEMA__.index_snapshot) snapshots,
            (SELECT jsonb_build_array(resolver_sha256,ready_sha256,
                xmin::text,ctid::text)
                FROM __SCHEMA__.index_applicability_state WHERE singleton
                ) applicability,
            (SELECT jsonb_agg(jsonb_build_array(version_identity,available_at)
                ORDER BY version_identity)
                FROM __SCHEMA__.index_eligible_snapshots(%(cutoff)s)) timeline
            """,
            q,
        )[0]
        if generation["missing_summary"]:
            raise IndexRelationalUnavailable("index_event_summary_not_ready")
        # The SQL resolver depends on eligibility and first usable time, not the
        # cutoff itself when those facts match. Keep the requested cutoff for
        # page evidence and response. A future-effective change has its own token.
        publication_token = (
            tuple(tuple(r) for r in generation["publications"] or ()),
            tuple(tuple(r) for r in generation["snapshots"] or ()),
            tuple(generation["applicability"] or ()),
            tuple(tuple(r) for r in generation["timeline"] or ()),
        )
        token = q["vid"], q["upper"], publication_token
        with self._official_lock:
            if token not in self._official_cache:
                raw = self.fetch(
                    """
                    SELECT
                    (SELECT jsonb_agg(to_jsonb(n)) FROM
                     __SCHEMA__.index_native_states(%(vid)s,%(cutoff)s,%(upper)s,NULL)
                     n) native,
                    (SELECT jsonb_agg(to_jsonb(r)) FROM (
                      SELECT b.*,
                      NULL::boolean AS daily_available
                      FROM __SCHEMA__.index_resolved_routes(
                          %(vid)s,%(cutoff)s,%(upper)s)
                      b) r) routes
                    """,
                    q,
                )[0]
                native, routes = defaultdict(list), defaultdict(list)
                for row in raw["native"] or ():
                    native[row["official_id"]].append(row)
                for row in raw["routes"] or ():
                    routes[row["official_id"]].append(row)
                self._official_cache[token] = (
                    native,
                    routes,
                    self.coverage_tallies(raw["native"] or ()),
                )
            self._official_cache.move_to_end(token)
            if len(self._official_cache) > 4:
                self._official_cache.popitem(last=False)
            return self._official_cache[token]

    @staticmethod
    def coverage_tallies(rows):
        count = Counter()
        available = Counter()
        for row in rows:
            key = row["period"], row["status"]
            count[key] += 1
            available[key] += row["native_available"]
        return [
            dict(
                period=period,
                status=status,
                count=n,
                native_available=available[period, status],
            )
            for (period, status), n in count.items()
        ]

    def official(self, q):
        native, routes, catalog_coverage = self.official_coverage_facts(q)
        coverage_ids = None
        if q["coverage_status"] != "all":
            coverage_ids = [
                oid
                for oid, rows in native.items()
                if any(
                    r["period"] == q["coverage_period"]
                    and r["status"] == q["coverage_status"]
                    for r in rows
                )
            ]
        search_ids = q["search_ids"]
        if q["search_route"]:
            search_ids = [
                oid
                for oid, group in routes.items()
                if any(r["security_id"] == q["search_route"] for r in group)
            ]
        facts = self.official_facts(
            dict(q, coverage_ids=coverage_ids, search_ids=search_ids)
        )
        filtered = facts["filtered_ids"] or []
        visible = {oid: routes[oid] for oid in filtered if oid in routes}
        inventory_recorded = False
        if self.daily_inventory is not None and visible and not q["metadata_only"]:
            blocked = self.revoked_periods(q)
            holdings = self.daily_inventory(
                [
                    route
                    for group in visible.values()
                    for route in group
                    if (route["security_id"], "1d") not in blocked
                ],
                cutoff=q["cutoff"],
                upper=q["upper"],
                upper_at=q["upper_at"],
            )
            if holdings is not None:
                inventory_recorded = True
                visible = {
                    oid: [
                        dict(
                            route,
                            daily_available=(oid, route["security_id"]) in holdings,
                        )
                        for route in group
                    ]
                    for oid, group in visible.items()
                }
        counts = facts["counts"]
        counts.update(
            quote_bound_count=len(visible),
            quote_route_count=sum(map(len, visible.values())),
            quote_tested_count=sum(
                any(r["tested_periods"] for r in group) for group in visible.values()
            ),
            quote_eligible_count=sum(
                any(r["tested_periods"] or r["daily_available"] for r in group)
                for group in visible.values()
            ),
            official_only_count=len(filtered) - len(visible),
        )
        page = filtered[q["offset"] : q["offset"] + q["limit"]]
        return dict(
            counts=counts,
            catalog_coverage=catalog_coverage,
            filtered_coverage=self.coverage_tallies(
                r for oid in filtered for r in native.get(oid, ())
            ),
            page_ids=page,
            page_routes=[r for oid in page for r in visible.get(oid, ())],
            daily_inventory_status="RECORDED" if inventory_recorded else "NOT_QUERIED",
            page_native_states=[r for oid in page for r in native.get(oid, ())],
        )

    def official_facts(self, q):
        return self.fetch(
            """
            WITH searched AS MATERIALIZED (
            SELECT p.official_id, p.member_ordinal,
            p.index_category,
            (SELECT count(*) FROM __SCHEMA__.index_membership m
            WHERE m.version_identity=p.version_identity AND
            m.official_id=p.official_id)
            memberships,
            CASE WHEN EXISTS(SELECT FROM __SCHEMA__.index_source_record sr
            WHERE sr.version_identity=p.version_identity AND
            sr.official_id=p.official_id
            AND sr.source_kind='source_members' AND sr.series=%(series)s)
            THEN (SELECT s.source_category FROM __SCHEMA__.index_source_record s
            WHERE s.version_identity=p.version_identity AND
            s.official_id=p.official_id
            AND s.source_kind='source_members' AND s.series=%(series)s
            ORDER BY s.source_ordinal DESC LIMIT 1) ELSE p.index_category END
            category
            FROM __SCHEMA__.index_primary p WHERE p.version_identity=%(vid)s AND
            (%(official_id)s::text IS NULL OR p.official_id=%(official_id)s) AND
            (%(search_ids)s::text[] IS NULL OR p.official_id=ANY(%(search_ids)s))
            ), by_series AS MATERIALIZED (
            SELECT s.*, CASE WHEN category IS NULL OR btrim(category) IN
            ('',
            '-',
            '--')
            THEN 'unclassified' ELSE category END category_filter
            FROM searched s WHERE %(series)s='all' OR EXISTS(
            SELECT FROM __SCHEMA__.index_membership m WHERE
            m.version_identity=%(vid)s
            AND m.official_id=s.official_id AND m.series=%(series)s)
            ), compilers AS MATERIALIZED (
            SELECT s.official_id,btrim(p.operator) organization
            FROM by_series s JOIN __SCHEMA__.index_primary p USING(official_id)
            WHERE p.version_identity=%(vid)s
            AND NULLIF(btrim(p.operator),'') IS NOT NULL
            UNION
            SELECT s.official_id,btrim(o.organization_name)
            FROM by_series s JOIN __SCHEMA__.index_organization o USING(official_id)
            WHERE o.version_identity=%(vid)s AND o.organization_role='joint_developer'
            AND NULLIF(btrim(o.organization_name),'') IS NOT NULL
            ), filtered AS MATERIALIZED (
            SELECT s.* FROM by_series s WHERE (%(index_category)s='all' OR
            %(index_category)s IN (s.category, s.category_filter))
            AND (%(compiler)s::text IS NULL OR EXISTS(
                 SELECT FROM compilers c WHERE c.official_id=s.official_id
                 AND c.organization=%(compiler)s))
            AND (%(coverage_ids)s::text[] IS NULL OR
                 s.official_id=ANY(%(coverage_ids)s))
            ), totals AS (
            SELECT count(*) total, coalesce(sum(CASE WHEN
            %(series)s='all'
            THEN
            memberships ELSE 1 END), 0) series_entries FROM filtered
            )
            SELECT jsonb_build_object(
            'total', t.total, 'catalog_count',
            t.total,
            'series_options',
            jsonb_build_array(jsonb_build_object('value',
            'all',
            'label', '全部', 'count', (SELECT
            count(*)
            FROM
            searched)))||
            (SELECT jsonb_agg(jsonb_build_object('value', v,
            'label',
            label,
            'count',
            (SELECT count(*) FROM searched s JOIN __SCHEMA__.index_membership m
            USING(official_id)
            WHERE m.version_identity=%(vid)s AND m.series=v)) ORDER BY ord)
            FROM (VALUES ('sse', '上证', 1),
            ('szse',
            '深证',
            2),
            ('bse',
            '北证', 3), ('csi',
            '中证', 4), ('cni', '国证',
            5))
            labels(v,
            label,
            ord)),
            'category_options',
            jsonb_build_array(jsonb_build_object('value',
            'all',
            'label', '全部', 'count', (SELECT
            count(*)
            FROM
            by_series)))||
            coalesce((SELECT jsonb_agg(jsonb_build_object('value',
            category_filter,
            'label', CASE WHEN category_filter='unclassified' THEN
            '未知类别'
            ELSE
            category_filter END, 'count', n) ORDER BY
            category_filter)
            FROM (SELECT category_filter, count(*) n FROM by_series GROUP
            BY
            category_filter) cats), '[]'),
            'compiler_options',
            jsonb_build_array(jsonb_build_object('value','all','label','全部',
                'count',(SELECT count(*) FROM by_series)))||
            coalesce((SELECT jsonb_agg(jsonb_build_object('value',organization,
                'label',organization,'count',n) ORDER BY organization)
                FROM (SELECT organization,count(*) n FROM compilers
                      GROUP BY organization) cg),'[]'),
            'identity_counts', jsonb_build_object(
            'catalog', jsonb_build_object('independent_indices',
            (SELECT
            count(*)
            FROM
            __SCHEMA__.index_primary WHERE version_identity=%(vid)s),
            'series_entries', (SELECT count(*) FROM
            __SCHEMA__.index_membership
            WHERE
            version_identity=%(vid)s)),
            'filtered', jsonb_build_object('independent_indices',
            t.total,
            'series_entries', t.series_entries)),
            'coverage_summary', jsonb_build_object('catalog',
            null,
            'filtered',
            null)
            ) counts,
            (SELECT jsonb_agg(official_id ORDER BY member_ordinal) FROM filtered)
            filtered_ids
            FROM totals t
            """,
            q,
        )[0]

    def page(self, q, ids, data):
        if not ids:
            return []
        params = dict(q, ids=ids)
        members = self.fetch(
            """
            SELECT official_id, official_code, official_name,
            series,
            index_category,
            return_type, currency, market_scope,
            base_date,
            base_point,
            publish_date, operator,
            source_url, full_name, short_name,
            official_page_url,
            methodology_url,
            jsonb_typeof(record->'base_point') base_point_type,
            record ? 'related_returns' has_related_returns,
            record ? 'series_memberships' has_series_memberships,
            CASE WHEN %(projection)s='summary' THEN
            (SELECT coalesce(jsonb_object_agg(key,value),'{}'::jsonb)
             FROM jsonb_each(record) WHERE key IN
             ('source_official_ids','identity_policy')) ELSE
            record - ARRAY['official_id', 'official_code',
            'official_name',
            'series',
            'index_category',
            'return_type', 'currency', 'market_scope',
            'base_date',
            'base_point',
            'publish_date', 'operator',
            'source_url', 'full_name', 'short_name',
            'official_page_url',
            'methodology_url',
            'aliases', 'route_ids', 'related_codes',
            'related_returns',
            'source_official_ids', 'series_memberships', 'series_label',
            'source_only_versions', 'evidence_records',
            'source_members',
            'joint_developers'] END AS extension
            FROM __SCHEMA__.index_primary WHERE version_identity=%(vid)s AND
            official_id=ANY(%(ids)s::text[])
            """,
            params,
        )
        sources = self.fetch(
            """
            SELECT official_id, source_kind,
            CASE WHEN %(projection)s='summary' THEN
            jsonb_build_object('series',series,'index_category',source_category)
            ELSE record END record FROM
            __SCHEMA__.index_source_record
            WHERE version_identity=%(vid)s AND official_id=ANY(%(ids)s::text[])
            AND (%(projection)s='full' OR source_kind='source_members')
            ORDER BY
            source_ordinal
            """,
            params,
        )
        memberships = self.fetch(
            """
            SELECT official_id, series FROM __SCHEMA__.index_membership
            WHERE version_identity=%(vid)s AND official_id=ANY(%(ids)s::text[])
            """,
            params,
        )
        codes = self.fetch(
            """
            SELECT official_id, relation_kind, code,
            return_type,
            name, record
            FROM
            __SCHEMA__.index_related_code
            WHERE version_identity=%(vid)s AND official_id=ANY(%(ids)s::text[])
            ORDER BY
            relation_ordinal
            """,
            params,
        )
        organizations = self.fetch(
            """
            SELECT official_id, organization_role,
            organization_name
            FROM
            __SCHEMA__.index_organization
            WHERE version_identity=%(vid)s AND official_id=ANY(%(ids)s::text[])
            ORDER BY
            organization_ordinal
            """,
            params,
        )
        bindings = self.fetch(
            """
            SELECT official_id, security_id FROM __SCHEMA__.index_route
            WHERE version_identity=%(vid)s AND official_id=ANY(%(ids)s::text[])
            ORDER BY route_ordinal
            """,
            params,
        )
        route_rows = data["page_routes"] or []
        native_rows = self.native_page(params, data["page_native_states"])
        if q["projection"] == "summary":
            self.prepare_summary_routes(params, route_rows)
        else:
            self.prepare_routes(params, route_rows)
        event_ids = list(
            {n["native"]["event_id"] for n in native_rows if n["native"]["event_id"]}
        )
        details = (
            self.fetch(
                """
            SELECT DISTINCT ON (c.event_id) c.event_id, c.record->'attempts'
            attempts
            FROM __SCHEMA__.index_coverage_event c
            JOIN __SCHEMA__.index_eligible_snapshots(%(cutoff)s) e
            USING(version_identity)
            WHERE c.event_id=ANY(%(event_ids)s::text[])
            ORDER BY c.event_id, e.available_at, c.version_identity
            """,
                dict(params, event_ids=event_ids),
            )
            if event_ids and q["projection"] == "full"
            else []
        )
        attempts = {d["event_id"]: d["attempts"] for d in details}
        natives = {}
        for n in native_rows:
            native = n["native"]
            if native["event_id"] and q["projection"] == "full":
                native["attempts"] = attempts[native["event_id"]]
            natives.setdefault(n["official_id"], {})[n["period"]] = native
        built = {}
        for m in members:
            oid = m["official_id"]
            extension = m.pop("extension")
            base_point_type = m.pop("base_point_type")
            has_related_returns = m.pop("has_related_returns")
            has_series_memberships = m.pop("has_series_memberships")
            for field in ("base_date", "publish_date"):
                if m[field] is not None:
                    m[field] = m[field].isoformat()
            if m["base_point"] is not None and base_point_type == "number":
                try:
                    import json

                    m["base_point"] = json.loads(m["base_point"])
                except ValueError:
                    pass
            member = dict(extension, **m)
            families = [r["series"] for r in memberships if r["official_id"] == oid]
            families.sort(
                key=lambda f: (f != member["series"], list(contract.SERIES).index(f))
            )
            member["series_label"] = " / ".join(contract.SERIES[f] for f in families)
            if has_series_memberships:
                member["series_memberships"] = families
            for kind in ("evidence_records", "source_members"):
                values = [
                    s["record"]
                    for s in sources
                    if s["official_id"] == oid and s["source_kind"] == kind
                ]
                if values or kind == "evidence_records":
                    member[kind] = values
            for kind in (
                "aliases",
                "related_codes",
                "related_returns",
                "source_official_ids",
                "source_only_versions",
            ):
                values = [
                    c["code"]
                    if kind in ("aliases", "related_codes", "source_official_ids")
                    else (
                        dict(code=c["code"], return_type=c["return_type"])
                        | (dict(name=c["name"]) if c["name"] is not None else {})
                        if kind == "related_returns"
                        else dict(c["record"], code=c["code"])
                    )
                    for c in codes
                    if c["official_id"] == oid and c["relation_kind"] == kind
                ]
                if (
                    values
                    or kind in ("aliases", "related_codes")
                    or kind == "related_returns"
                    and has_related_returns
                ):
                    member[kind] = values
            developers = [
                o["organization_name"]
                for o in organizations
                if o["official_id"] == oid
                and o["organization_role"] == "joint_developer"
            ]
            if developers:
                member["joint_developers"] = developers
            routes = []
            for r in route_rows:
                if r["official_id"] != oid:
                    continue
                route = self.route_page_row(params, r["security_id"])
                routes.append(route)
            routes.sort(
                key=lambda r: (
                    -len(r["tested_periods"]),
                    r["quote_channel"] != "standard",
                    r["security_id"],
                )
            )
            active = {r["security_id"] for r in routes}
            member_route_ids = [
                r["security_id"]
                for r in bindings
                if r["official_id"] == oid and r["security_id"] in active
            ]
            for sid in params["route_event_order"].get(oid, []):
                if sid in active and sid not in member_route_ids:
                    member_route_ids.append(sid)
            require(set(member_route_ids) == active, "index_route_projection_missing")
            if routes:
                base = routes[0]
            elif q["projection"] == "summary":
                base = dict(
                    security_id="official:" + oid,
                    instrument=member["official_code"],
                    quote_market=None,
                    quote_category=None,
                    quote_market_name=None,
                    identity_status="OFFICIAL_CATALOG_MATCH",
                )
            else:
                base = contract.unbound(member)
            row = dict(base, **member)
            row.update(
                name=member["official_name"],
                daily_available=(
                    any(route["daily_available"] for route in routes)
                    if routes and routes[0]["daily_available"] is not None
                    else None
                ),
                tested_periods=routes[0]["tested_periods"] if routes else [],
                route_ids=member_route_ids,
                quote_routes=[
                    {
                        k: r.get(k)
                        for k in (
                            "security_id",
                            "quote_channel",
                            "quote_market",
                            "quote_market_name",
                            "quote_category",
                            "daily_available",
                            "tested_periods",
                        )
                    }
                    for r in routes
                ],
                native_kline=natives[oid],
            )
            if q["series"] != "all":
                for s in member.get("source_members", []):
                    if s["series"] == q["series"]:
                        row["index_category"] = s.get("index_category")
            if "related_returns" in member:
                row["matched_related_returns"] = [
                    r
                    for r in member["related_returns"]
                    if q["search"] and q["search"].casefold() == r["code"].casefold()
                ]
            if member.get("source_only_versions"):
                row["matched_source_versions"] = [
                    r
                    for r in member["source_only_versions"]
                    if q["search"] and q["search"].casefold() == r["code"].casefold()
                ]
            built[oid] = row
        return [
            summary_row(built[oid]) if q["projection"] == "summary" else built[oid]
            for oid in ids
        ]

    def native_page(self, q, states):
        # Qualification is already resolved by the shared index_native_states
        # CTE used for counts/filtering. Enrich those exact page states rather
        # than rerun eligibility/applicability for the same request. This SQL
        # only presents evidence; selection remains in the shared resolver.
        return self.fetch(
            """
            WITH n AS (SELECT * FROM jsonb_to_recordset(%(native_states)s) AS n(
                official_id text, period text, status text, native_available boolean,
                native_source text, event_version_identity text, event_id text,
                source_snapshot_id text, checked_at timestamptz,
                available_at timestamptz, positive_version_identity text,
                positive_event_id text, retained_security_id text,
                retained_observation_ordinal integer, withdrawn boolean))
            SELECT n.official_id,n.period,n.status,n.native_available,
            jsonb_build_object(
                'status',n.status,'native_available',n.native_available,
                'native_source',n.native_source,
                'native_evidence_ref',CASE WHEN pos.event_id IS NOT NULL
                    THEN to_jsonb(pos.evidence_ref)
                    WHEN retained.security_id IS NOT NULL THEN
                    retained.record-ARRAY(SELECT k FROM
                        jsonb_object_keys(retained.record) k
                        WHERE k NOT IN ('wire_sha256','response_sha256'))
                    ELSE NULL END,
                'received_at',last.event_summary->'received_at',
                'available_at',__SCHEMA__.index_available_text(n.available_at),
                'evidence_ref',last.event_summary->'evidence_ref',
                'evidence_root',last.event_summary->'evidence_root',
                'reason',last.event_summary->'reason','event_id',n.event_id,
                'checked_at',last.event_summary->'checked_at',
                'snapshot_id',n.source_snapshot_id,'attempts',NULL,
                'attempted_route',__SCHEMA__.index_route_brief(
                    last.event_summary->'route'),
                'route',__SCHEMA__.index_route_brief(
                    CASE WHEN pos.event_id IS NOT NULL THEN pos.event_summary->'route'
                    WHEN retained.security_id IS NOT NULL THEN jsonb_build_object(
                        'security_id',r.security_id,'quote_channel',r.quote_channel,
                        'quote_market',r.quote_market,'quote_category',r.quote_category,
                        'instrument',r.instrument,'name',r.name)
                    WHEN n.withdrawn THEN NULL ELSE last.event_summary->'route' END)
            ) native
            FROM n LEFT JOIN __SCHEMA__.index_coverage_event last
                ON last.version_identity=n.event_version_identity
                AND last.event_id=n.event_id
            LEFT JOIN __SCHEMA__.index_coverage_event pos
                ON pos.version_identity=n.positive_version_identity
                AND pos.event_id=n.positive_event_id
            LEFT JOIN __SCHEMA__.index_quote_observation retained
                ON retained.version_identity=%(vid)s
                AND retained.security_id=n.retained_security_id
                AND retained.observation_kind='quote_observations'
                AND retained.observation_ordinal=n.retained_observation_ordinal
            LEFT JOIN __SCHEMA__.index_route r ON r.version_identity=%(vid)s
                AND r.official_id=n.official_id AND r.security_id=n.retained_security_id
            """,
            dict(q, native_states=Jsonb(states or [])),
        )

    def prepare_summary_routes(self, q, routes):
        """Read route columns and event order, without original evidence payloads."""
        q["route_cache"], q["route_event_order"] = {}, {}
        if not routes:
            return
        params = dict(q, sids=list({r["security_id"] for r in routes}))
        originals = self.fetch(
            """SELECT security_id, market, instrument, quote_channel, quote_market,
            quote_category, quote_market_name, identity_status
            FROM __SCHEMA__.index_directory_row WHERE version_identity=%(vid)s
            AND security_id=ANY(%(sids)s::text[])""",
            params,
        )
        events = self.fetch(
            """SELECT e.official_id, e.security_id,
            c.event_summary#>>'{route,quote_market_name}' quote_market_name
            FROM __SCHEMA__.index_effective_event_ids(
                %(vid)s,%(cutoff)s,%(upper)s) e
            JOIN __SCHEMA__.index_coverage_event c
            ON c.version_identity=e.version_identity AND c.event_id=e.event_id
            WHERE e.security_id=ANY(%(sids)s::text[]) AND e.status='bars'
            ORDER BY e.checked_at,e.available_at,e.event_id""",
            params,
        )
        for event in events:
            ordered = q["route_event_order"].setdefault(event["official_id"], [])
            if event["security_id"] not in ordered:
                ordered.append(event["security_id"])
        stored = {r["security_id"]: r for r in originals}
        for route in routes:
            sid = route["security_id"]
            value = dict(stored.get(sid, {}), **route)
            if value.get("identity_status") != "TDX_LOCAL_SERIES" and any(
                e["security_id"] == sid for e in events
            ):
                value["identity_status"] = "OFFICIAL_CATALOG_MATCH"
            if sid not in stored:
                value.update(
                    market=route["quote_market"],
                    quote_market_name=next(
                        e["quote_market_name"]
                        for e in events
                        if e["security_id"] == sid
                    ),
                    identity_status="OFFICIAL_CATALOG_MATCH",
                )
            q["route_cache"][sid] = value

    def revoked_periods(self, q):
        """A later positive never reinstates a revoked original observation."""
        cached = q.get("revoked_pairs")
        if cached is not None:
            return cached
        rows = self.fetch(
            """
            SELECT e.period, v.record rev FROM
            __SCHEMA__.index_effective_event_ids(%(vid)s, %(cutoff)s, %(upper)s) e
            JOIN __SCHEMA__.index_coverage_evidence v
            ON v.version_identity=e.version_identity AND v.event_id=e.event_id
            AND v.evidence_kind='identity_revocations'
            """,
            q,
        )
        blocked = set()
        for row in rows:
            _, _, channel, market, category, code = row["rev"]
            sid = (
                f"index:{market}:{code}"
                if channel == "standard"
                else f"tdx-ex:{market}:{category}:{code}"
            )
            blocked.add((sid, row["period"]))
        q["revoked_pairs"] = blocked
        return blocked

    def prepare_routes(self, q, routes):
        """Fetch originals for selected routes only, once per response."""
        by_id = {r["security_id"]: r for r in routes}
        q["route_cache"] = {}
        q["route_event_order"] = {}
        if not by_id:
            return
        params = dict(q, sids=list(by_id))
        originals = self.fetch(
            """
            SELECT d.security_id, d.instrument, d.name,
            d.market,
            d.quote_channel,
            d.quote_market, d.quote_category, d.quote_market_name,
            d.security_type, d.category_hints, d.sdk, d.origin,
            d.record ? 'quote_observation_history' has_history,
            d.record-ARRAY['quote_observations', 'quote_observation_history']
            extension
            FROM __SCHEMA__.index_directory_row d WHERE d.version_identity=%(vid)s
            AND d.security_id=ANY(%(sids)s::text[])
            """,
            params,
        )
        observations = self.fetch(
            """
            SELECT security_id, observation_kind, record-'rows' record
            FROM __SCHEMA__.index_quote_observation WHERE version_identity=%(vid)s
            AND security_id=ANY(%(sids)s::text[]) ORDER BY observation_ordinal
            """,
            params,
        )
        incoming = self.fetch(
            """
            SELECT a.security_id, a.event,
            ((e.record->'observation')-'rows')||jsonb_build_object(
            'evidence_ref', a.event->'evidence_ref', 'available_at',
            a.event->'available_at',
            'coverage_event_id', a.event_id, 'directory_snapshot_id',
            a.directory_version_identity) observation
            FROM __SCHEMA__.index_applicable_events(%(vid)s, %(cutoff)s,
            %(upper)s)
            a
            JOIN __SCHEMA__.index_coverage_event e ON
            e.version_identity=a.version_identity
            AND e.event_id=a.event_id
            WHERE a.security_id=ANY(%(sids)s::text[]) AND a.status='bars'
            ORDER BY a.checked_at, a.available_at, a.event_id
            """,
            params,
        )
        for item in incoming:
            event = item["event"]
            ordered = q["route_event_order"].setdefault(event["official_id"], [])
            if item["security_id"] not in ordered:
                ordered.append(item["security_id"])
        stored, has_history = {}, {}
        for row in originals:
            has_history[row["security_id"]] = row.pop("has_history")
            stored[row["security_id"]] = dict(row.pop("extension"), **row)
        blocked = self.revoked_periods(params)
        for sid, route in by_id.items():
            events = [e for e in incoming if e["security_id"] == sid]
            value = (
                dict(stored[sid])
                if sid in stored
                else dict(events[0]["event"]["route"])
            )
            identities = list(value.get("official_identities", []))
            for e in events:
                event = e["event"]
                if not any(
                    m["official_id"] == event["official_id"] for m in identities
                ):
                    identities.extend(event["route"]["official_identities"])
            value["official_identities"] = identities
            value = contract.decorate(value)
            if (
                q.get("enumeration")
                and value.get("operation") == "GetCode"
                and value["market"] in (0, 1)
            ):
                value["termination"] = "PAGE_TERMINATED_COUNT_MATCH"
            value["daily_available"] = route["daily_available"]
            value["tested_periods"] = route["tested_periods"]
            observed = [
                o
                for o in observations
                if o["security_id"] == sid
                and (sid, o["record"]["period"]) not in blocked
            ]
            kind = (
                "quote_observation_history"
                if events and has_history.get(sid, False)
                else "quote_observations"
            )
            before = [o["record"] for o in observed if o["observation_kind"] == kind]
            if events:
                merged = contract.combine_observations(
                    before, [e["observation"] for e in events]
                )
                latest = {o["period"]: o for o in merged}
                evidence = list(latest.values())
            else:
                evidence = before
            value["quote_evidence"] = [
                o for o in evidence if o["period"] in value["tested_periods"]
            ]
            q["route_cache"][sid] = value

    @staticmethod
    def route_page_row(q, sid):
        return dict(q["route_cache"][sid])


def index_catalog_session(schema, *, connector=None):
    """Assemble the host reader on its existing DEV PostgreSQL binding."""
    validate_schema(schema)
    if connector is None:
        from market_data_foundation.storage.tdx_p0 import connect

        connector = connect

    from psycopg.errors import InsufficientPrivilege, UndefinedTable

    from market_data_foundation.historical.index_kline_store import Store

    store = Store(schema)

    @contextmanager
    def read():
        with connector() as connection, connection.transaction():
            connection.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            ledger = PostgresLedger(connection, schema)

            def daily_inventory(routes, **scope):
                try:
                    with connection.transaction():
                        return store.daily_holdings(connection, routes, **scope)
                except (
                    IndexRelationalUnavailable,
                    InsufficientPrivilege,
                    UndefinedTable,
                ):
                    return None

            yield RelationalIndexCatalogReader(
                ledger, clock=ledger.server_now, daily_inventory=daily_inventory
            )

    return read
