"""Read projection over already published funds and exact official index facts.

The store owns temporal selection. This module never imports source clients,
collectors, publication writers, migrations or runtime job machinery.
"""

from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from urllib.parse import urlsplit

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.fund_roster_contract import PRODUCT_GROUPS
from market_data_foundation.historical.index_picker import search_route
from market_data_foundation.historical.tdx_roster import name_keys, search_text

GROUP_BY_TYPE = {
    "ETF": "etf",
    "交易型货币基金": "etf",
    "LOF": "lof",
    "分级LOF": "lof",
    "封闭式基金": "closed",
    "不动产基金（REITs）": "reits",
    "不动产基金": "reits",
    "公募REITs": "reits",
}
DIMENSIONS = ("investment_direction", "management_style", "investment_scope")
# Explicit output projection excludes private original documents/runtime paths.
FIELDS = {
    "market",
    "instrument",
    "exchange",
    "security_id",
    "security_type",
    "name",
    "full_name",
    "category",
    "fund_type",
    "fund_type_raw",
    "access_scope",
    "tags",
    "trading_rules",
    "investment_direction",
    "management_style",
    "investment_scope",
    "limit_20pct",
    "limit_20pct_status",
    "turnaround_status",
    "financing_status",
    "financing_source_status",
    "turnaround_source_status",
    "tdx_matched",
    "metadata_status",
    "product_group",
    "performance_benchmark",
    "tracking_method",
    "classification_available_at",
    "subtype_available_at",
    "subtype_effective_from",
    "subtype_evidence_grade",
    "classification_review_state",
    "fund_subtypes",
    "fund_classification_tags",
    "target_etf",
    "available_at",
}
EVIDENCE_FIELDS = {
    "source_url",
    "source_role",
    "source_id",
    "raw_sha256",
    "raw_exchange_type",
    "raw_exchange_subtype",
    "source_observed_at",
    "received_at",
    "announced_on",
}
TARGET_FIELDS = {
    "target_type",
    "code",
    "name",
    "index_id",
    "raw_code",
    "raw_name",
    "resolution",
}


class FundReadUnavailable(RuntimeError):
    def __init__(self, classification="fund_roster_read_unavailable"):
        self.classification = classification
        super().__init__(classification)


def evidence(items):
    result = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        record = {k: v for k, v in item.items() if k in EVIDENCE_FIELDS}
        if record.get("source_url"):
            url = urlsplit(record["source_url"])
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
            ):
                record.pop("source_url")
        if record:
            result.append(record)
    return result


def visible(value, cutoff):
    if not value:
        return False
    at = datetime.fromisoformat(value) if isinstance(value, str) else value
    instant(at)
    return at <= cutoff


def project(original, cutoff):
    row = {k: deepcopy(v) for k, v in original.items() if k in FIELDS}
    require(row.get("market") in (0, 1), "fund_roster_member_identity")
    code = row.get("instrument", "")
    require(
        len(code) == 6 and code.isascii() and code.isdecimal(),
        "fund_roster_member_identity",
    )
    row["fund_id"] = f"fund:{'SH' if row['market'] else 'SZ'}:{code}"
    row.setdefault("fund_type_raw", row.get("fund_type"))
    row.setdefault("access_scope", "unknown")
    row["product_group"] = (
        GROUP_BY_TYPE.get(row.get("fund_type"))
        if row["access_scope"] == "listed"
        else None
    )
    for field in DIMENSIONS:
        row[field] = list(row.get(field) or [])
    for field in ("tags", "trading_rules", "fund_subtypes", "fund_classification_tags"):
        row.setdefault(field, [])
    row.setdefault("turnaround_status", "unknown")
    row.setdefault("limit_20pct_status", "unknown")
    row["member_evidence"] = evidence(original.get("member_evidence"))
    # A legacy row without publication evidence cannot establish a tracking link.
    timed = any(
        visible(row.get(k), cutoff)
        for k in ("classification_available_at", "subtype_available_at")
    )
    require(
        all(
            not row.get(k) or visible(row[k], cutoff)
            for k in ("classification_available_at", "subtype_available_at")
        ),
        "fund_roster_future_classification",
    )
    row["strategy_disclosures"] = evidence(
        original.get("strategy_disclosures", original.get("classification_evidence"))
    )
    row["subtype_evidence"] = evidence(original.get("subtype_evidence"))
    target = original.get("tracking_target") or {}
    row["source_tracking_target"] = {
        k: deepcopy(v) for k, v in target.items() if k in TARGET_FIELDS
    }
    row["tracking_target"] = dict(row["source_tracking_target"]) or None
    if "主动" in row["management_style"]:
        row["tracking_target"] = None
    row["tracking_evidence_visible"] = timed and any(
        item.get("source_url")
        for item in (*row["strategy_disclosures"], *row["subtype_evidence"])
    )
    return row


def resolve_index(row, members):
    """Use exact official identities/codes; routes and fuzzy names never qualify."""
    result = dict(official_id=None, status="unverified")
    styles = row["management_style"]
    if "主动" in styles:
        return result | dict(status="active_not_applicable")
    target = row["tracking_target"] or {}
    if (
        not row["tracking_evidence_visible"]
        or len(styles) != 1
        or styles[0] not in ("被动", "指数增强")
    ):
        return result | dict(status="insufficient_evidence")
    if row.get("tracking_method") not in (None, "direct"):
        return result | dict(status="indirect_or_non_index")
    if target.get("resolution") in {
        "family_only",
        "publisher_code",
        "publisher_or_official_source_code",
    }:
        return result | dict(status="external_index_namespace")
    if target.get("target_type") != "指数" or not target.get("code"):
        return result | dict(status="no_index_target")
    source_id = target.get("index_id")
    known_ids = {
        identity
        for m in members
        for identity in (m["official_id"], *m.get("source_official_ids", []))
    }
    if source_id and source_id not in known_ids:
        return result | dict(status="unverified_source_identity")
    code = target["code"].casefold()
    matches = []
    for member in members:
        codes = {
            str(c).casefold()
            for c in [member["official_code"], *member.get("codes", [])]
        }
        ids = [member["official_id"], *member.get("source_official_ids", [])]
        if code in codes and (not source_id or source_id in ids):
            matches.append(member)
    unique = {m["official_id"]: m for m in matches}
    if len(unique) != 1:
        return result | dict(
            status="ambiguous" if unique else "not_in_official_snapshot"
        )
    member = next(iter(unique.values()))
    return dict(
        official_id=member["official_id"],
        official_code=member["official_code"],
        official_name=member["official_name"],
        status="verified_exact",
    )


def rank(row, term):
    if not term:
        return 0
    keys = [row["instrument"], row["fund_id"].lower()]
    for name in (row.get("name"), row.get("full_name")):
        if name:
            keys.extend(name_keys(name))
    for tier, predicate in enumerate(
        (lambda k: k == term, lambda k: k.startswith(term), lambda k: term in k)
    ):
        if any(predicate(key) for key in keys):
            return tier
    return None


class FundRosterReader:
    def __init__(self, store, *, clock=lambda: datetime.now(UTC)):
        self.store, self.clock = store, clock

    def query(
        self,
        *,
        as_of=None,
        version=None,
        index_snapshot_id=None,
        security_type="etf",
        access_scope="all",
        market=None,
        instrument=None,
        search="",
        fund_type=None,
        product_group=None,
        fund_subtype=None,
        fund_classification_tags=None,
        management_style=None,
        investment_direction=None,
        investment_scope=None,
        tag=None,
        trading_rule=None,
        turnaround_status=None,
        limit_20pct_status=None,
        limit_20pct=None,
        offset=0,
        limit=50,
        order="asc",
        projection="summary",
    ):
        cutoff = as_of or self.clock()
        instant(cutoff)
        require(
            security_type in ("etf", "fund", "all")
            and access_scope in ("all", "listed", "subscription", "unknown"),
            "fund_roster_scope",
        )
        require(market in (None, 0, 1), "fund_roster_market")
        require(product_group in (None, *PRODUCT_GROUPS), "fund_roster_product_group")
        require(
            type(offset) is int
            and 0 <= offset <= 2147483647
            and type(limit) is int
            and 1 <= limit <= 100,
            "fund_roster_page",
        )
        require(
            order in ("asc", "desc") and projection in ("summary", "detail"),
            "fund_roster_projection",
        )
        require(
            projection != "detail"
            or market is not None
            and instrument is not None
            and limit == 1
            and offset == 0,
            "fund_roster_detail_identity",
        )
        require(
            turnaround_status in (None, "yes", "no", "unknown", "not_applicable"),
            "fund_roster_turnaround",
        )
        require(
            limit_20pct_status
            in (None, "applies", "not_applies", "unknown", "not_applicable"),
            "fund_roster_limit",
        )
        require(limit_20pct in (None, "true", "false", "unknown"), "fund_roster_limit")
        require(
            instrument is None
            or len(instrument) == 6
            and instrument.isascii()
            and instrument.isdecimal(),
            "fund_roster_code",
        )
        for value in (
            search,
            fund_type,
            management_style,
            investment_direction,
            investment_scope,
            tag,
            trading_rule,
            fund_subtype,
            fund_classification_tags,
        ):
            require(
                value is None or isinstance(value, str) and len(value) <= 100,
                "fund_roster_filter",
            )
        required_tags = set((fund_classification_tags or "").split(",")) - {""}
        require(
            fund_classification_tags is None
            or all(fund_classification_tags.split(",")),
            "fund_roster_filter",
        )
        require(tag != "20%涨跌幅限制", "fund_roster_raw_tag_not_supported")
        publication, originals, compatibility = self.store.funds(cutoff, version)
        require(not version or publication is not None, "tdx_etf_version_unavailable")
        index_version, members = self.store.indices(cutoff, index_snapshot_id)
        require(
            not index_snapshot_id or index_snapshot_id == (index_version or "none"),
            "fund_roster_index_snapshot_unavailable",
        )
        rows = [project(r, cutoff) for r in originals]
        require(
            len({r["fund_id"] for r in rows}) == len(rows),
            "fund_roster_duplicate_member",
        )
        counts = Counter(r["product_group"] for r in rows)
        stats = Counter(r["access_scope"] for r in rows)
        options = {k: sorted({v for r in rows for v in r[k]}) for k in DIMENSIONS}
        options["fund_type"] = sorted(
            {r["fund_type"] for r in rows if r.get("fund_type")}
        )
        options["tag"] = sorted({v for r in rows for v in r["tags"]})
        options["trading_rule"] = sorted({v for r in rows for v in r["trading_rules"]})
        for field, column in (
            ("fund_subtype", "fund_subtypes"),
            ("fund_classification_tags", "fund_classification_tags"),
        ):
            labels = {item["value"]: item["label"] for r in rows for item in r[column]}
            options[field] = [
                dict(value=value, label=labels[value]) for value in sorted(labels)
            ]
        term = search_text(search)
        route = search_route(term)
        term_market = None
        if (
            route
            and route.startswith(("index:0:", "index:1:"))
            and not term.startswith("index:")
        ):
            _, raw_market, term = route.split(":")
            term_market = int(raw_market)
        selected = []
        legacy_limit = {
            "true": "applies",
            "false": "not_applies",
            "unknown": "unknown",
        }.get(limit_20pct)
        for row in rows:
            score = rank(row, term)
            t0 = {"eligible": "yes", "ineligible": "no"}.get(
                row["turnaround_status"], row["turnaround_status"]
            )
            if score is None or any(
                (
                    security_type == "etf"
                    and not (row.get("fund_type") == row.get("category") == "ETF"),
                    access_scope != "all" and row["access_scope"] != access_scope,
                    market is not None and row["market"] != market,
                    term_market is not None and row["market"] != term_market,
                    instrument is not None and row["instrument"] != instrument,
                    fund_type is not None
                    and fund_type
                    not in (row.get("fund_type"), row.get("fund_type_raw")),
                    product_group is not None and row["product_group"] != product_group,
                    fund_subtype is not None
                    and fund_subtype
                    not in {item["value"] for item in row["fund_subtypes"]},
                    not required_tags.issubset(
                        {item["value"] for item in row["fund_classification_tags"]}
                    ),
                    turnaround_status is not None and turnaround_status != t0,
                    limit_20pct_status is not None
                    and row["limit_20pct_status"] != limit_20pct_status,
                    legacy_limit is not None
                    and row["limit_20pct_status"] != legacy_limit,
                    tag is not None
                    and tag not in row["tags"]
                    and tag not in row["trading_rules"],
                    trading_rule is not None
                    and trading_rule not in row["trading_rules"],
                    *(
                        value is not None and value not in row[key]
                        for key, value in (
                            ("management_style", management_style),
                            ("investment_direction", investment_direction),
                            ("investment_scope", investment_scope),
                        )
                    ),
                )
            ):
                continue
            selected.append((score, row))
        selected.sort(
            key=lambda item: (item[1]["market"], item[1]["instrument"]),
            reverse=order == "desc",
        )
        selected.sort(key=lambda item: item[0])
        page = [r for _, r in selected[offset : offset + limit]]
        for row in page:
            row["index_link"] = resolve_index(row, members)
            row["index_link"]["snapshot_id"] = index_version
            if row["tracking_target"]:
                # Preserve the historical field with a verified canonical ID.
                row["tracking_target"]["index_id"] = row["index_link"]["official_id"]
            row.pop("tracking_evidence_visible")
        return dict(
            rows=page,
            total=len(selected),
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < len(selected) else None,
            version=publication["version"] if publication else None,
            available_at=publication["available_at"] if publication else None,
            index_snapshot_id=index_version or "none",
            as_of=cutoff,
            status="READY" if publication else "NO_PUBLICATION",
            security_type=security_type,
            access_scope=access_scope,
            options=options,
            filters=deepcopy(options),
            stats=dict(
                all=len(rows),
                **{k: stats[k] for k in ("listed", "subscription", "unknown")},
            ),
            product_group_counts={k: counts[k] for k in PRODUCT_GROUPS},
            projection=projection,
            compatibility=compatibility,
            provider_requests=0,
            local_only=True,
        )

    def filters(self, **params):
        result = self.query(**params)
        for field in ("rows", "offset", "limit", "next_offset"):
            result.pop(field)
        result["total"] = result["stats"]["all"]
        return result
