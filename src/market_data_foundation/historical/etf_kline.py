"""Local ETF read policy. No provider, collection or write dependency."""

import re
from datetime import date
from decimal import Decimal

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.tdx_derived_weekly_query import (
    BAR_FIELDS,
    FIRST,
    LAST,
    combined_weeks,
    cross_section_week,
    derived_weeks,
    week_bounds,
)
from market_data_foundation.historical.tdx_stock_weekly import retained_weekly_fields

PERIODS = {"1d": "1d", "day": "1d", "1w": "1w", "week": "1w"}


class EtfReadUnavailable(RuntimeError):
    def __init__(self, classification="tdx_etf_read_unavailable"):
        self.classification = classification
        super().__init__(classification)


def public_bar(item, period, *, legacy=False):
    """Only the inspected public SQL columns are response inputs."""
    row = {
        key: item.get(key)
        for key in (
            "market",
            "instrument",
            "trading_day",
            "available_at",
            "source",
            "sdk",
            "source_event_time",
            "content_digest",
            "name",
            "native_price_unit",
            "native_volume_unit",
            "native_amount_unit",
        )
    }
    row.update(
        version=item["version_identity"],
        period=period,
        storage="persisted",
        security_type="etf",
        price_basis="native",
    )
    row["exchange"] = "SH" if row["market"] == 1 else "SZ"
    # Identity is exchange/code. Daily source IDs remain evidence, never index IDs.
    row["security_id"] = item.get("security_id") or (
        "etf:" + row["exchange"].lower() + row["instrument"]
    )
    for field in ("open", "high", "low", "close", "volume", "amount"):
        row[field] = item.get(field + "_native")
    qualified = (
        item.get("native_price_unit") == "0.001 CNY"
        and item.get("native_volume_unit") == "lot"
        and item.get("native_amount_unit") == "0.001 CNY"
    )
    row["economic_units"] = (
        ("go-v1.0.0-native-weekly-r1" if period == "1w" else "go-v1.0.0-daily-r1")
        if qualified
        else "UNVERIFIED"
    )
    if qualified:
        row.update(
            price_unit="元",
            prices={
                k: str(Decimal(row[k]) / 1000) if row[k] is not None else None
                for k in ("open", "high", "low", "close")
            },
            volume_lots=row["volume"],
            volume_shares=row["volume"] * 100 if row["volume"] is not None else None,
            amount_yuan=str(Decimal(row["amount"]) / 1000)
            if row["amount"] is not None
            else None,
        )
    if period == "1w":
        # Day-function columns need not exist in a native weekly record. Preserve
        # absence here so the old endpoint does not manufacture null facts.
        if legacy:
            for key in ("source_event_time", "sdk"):
                if key not in item:
                    row.pop(key, None)
        for key in (
            "week_start",
            "week_end",
            "source_native_day",
            "received_at",
            "received_at_raw",
            "is_final",
            "first_available_at",
            "publication_id",
        ):
            row[key] = item.get(key)
        row.update(
            source_trading_day=item["source_native_day"],
            snapshot_available_at=item["available_at"],
            available_at=item["first_available_at"],
            is_complete=item["is_final"],
            bar_state="closed" if item["is_final"] else "partial",
        )
        row.update(retained_weekly_fields(item))
    return row


def derived_bar(item, basis):
    row = public_bar(
        {
            **basis,
            **{field + "_native": item[field] for field in BAR_FIELDS},
            "version_identity": None,
            "content_digest": None,
            "source_event_time": None,
            "sdk": None,
            "trading_day": item["week_end"],
            "is_final": item["is_complete"],
            "available_at": item["available_at"],
            "first_available_at": item["available_at"],
            "source_native_day": None,
        },
        "1w",
    )
    row.update(item, storage="derived")
    if row["economic_units"] != "UNVERIFIED":
        row["economic_units"] = "daily-derived-r1"
    return row


def projected_bar(row):
    if "open" in row:
        return derived_bar(row, row)
    return dict(
        row,
        trading_day=row["week_end"],
        period="1w",
        storage="derived",
        version=None,
        is_final=False,
        **dict.fromkeys(BAR_FIELDS),
    )


class EtfKline:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def has_data(self):
        return self.store.has_data(self.clock())

    def context(self, as_of, catalog_version):
        cutoff = as_of or self.clock()
        instant(cutoff)
        require(
            catalog_version is None or 0 < len(catalog_version) <= 160,
            "tdx_etf_catalog_version",
        )
        return cutoff, self.store.catalog(cutoff, catalog_version)

    def query(
        self,
        *,
        period="1d",
        as_of=None,
        version=None,
        catalog_version=None,
        market=None,
        instrument=None,
        start=None,
        end=None,
        day=None,
        order="desc",
        offset=0,
        limit=100,
        search="",
        security_type="etf",
        local_only="true",
        basis="native",
        latest="false",
        missing_offset=0,
        missing_limit=100,
        include_retained_evidence=False,
        weekly_source="auto",
    ):
        require(period in PERIODS, "tdx_etf_period")
        period = PERIODS[period]
        require(weekly_source in ("auto", "native"), "tdx_etf_weekly_source")
        require(latest == "false", "tdx_weekly_latest")
        require(security_type == "etf" and basis == "native", "tdx_etf_kind")
        require(local_only in ("true", "false", "0", "1"), "tdx_etf_local_only")
        require(
            market is None or type(market) is int and market in (0, 1), "tdx_etf_market"
        )
        require(
            instrument is None
            or market is not None
            and re.fullmatch(r"[0-9]{6}", instrument),
            "tdx_etf_identity",
        )
        if day is not None:
            require(
                period == "1w" and all(v in (None, day) for v in (start, end)),
                "tdx_etf_range",
            )
            start = end = day
        require(
            all(
                value is None
                or type(value) is date
                and date(1990, 1, 1) <= value <= date(2100, 12, 31)
                for value in (start, end)
            )
            and (start is None or end is None or start <= end)
            and (period == "1w" or (start is None) == (end is None)),
            "tdx_etf_range",
        )
        # Existing ETF day/week local page limits; never load bars to page in Python.
        require(
            type(offset) is int
            and 0 <= offset <= 2147483647
            and type(limit) is int
            and 1 <= limit <= (10000 if period == "1d" else 1000)
            and order in ("asc", "desc"),
            "tdx_etf_page",
        )
        require(
            0 <= missing_offset <= 2147483647 and 1 <= missing_limit <= 1000,
            "tdx_etf_missing_page",
        )
        require(
            isinstance(search, str) and len(search) <= 100 and "\x00" not in search,
            "tdx_etf_search",
        )
        require(
            version is None or 0 < len(version) <= 160 and "\x00" not in version,
            "tdx_etf_version_unavailable",
        )
        cutoff, catalog = self.context(as_of, catalog_version)
        args = dict(
            period=period,
            cutoff=cutoff,
            version=version,
            catalog=catalog,
            market=market,
            instrument=instrument,
            start=start,
            end=end,
            offset=offset,
            limit=limit,
            search=search,
            order=order,
        )
        derived = []
        week = (
            cross_section_week(start, end)
            if period == "1w"
            and weekly_source == "auto"
            and instrument is None
            and version is None
            and local_only in ("true", "1")
            and not search
            and not include_retained_evidence
            and hasattr(self.store, "projected_week")
            else None
        )
        projection = self.store.projected_week(week, args) if week is not None else None
        can_derive = (
            weekly_source == "auto"
            and getattr(self.store, "daily_derivation_enabled", False) is True
            and period == "1w"
            and instrument is not None
            and version is None
            and local_only in ("true", "1")
            and not include_retained_evidence
            and hasattr(self.store, "weekly_daily_inputs")
        )
        if can_derive:
            lower, upper = week_bounds(start or FIRST, end or LAST)
            daily, trading = self.store.weekly_daily_inputs(args, lower, upper)
            by_day = {str(row["trading_day"]): row for row in daily}
            derived = [
                derived_bar(row, by_day[row["source_trading_day"].isoformat()])
                for row in derived_weeks(daily, trading, cutoff)
            ]
        if projection:
            result = dict(
                rows=[projected_bar(row) for row in projection["rows"]],
                total=projection["total"],
                version=None,
                source_mode="derived_daily",
                projection_state="ready",
                projection_version=projection["version"],
                projection_published_at=projection["published_at"],
                projection_source_cutoff=projection["source_cutoff"],
                projection_scope=projection["scope"],
            )
        elif derived:
            result = self.store.page(
                **(args | {"offset": 0, "limit": (upper - lower).days // 7 + 2})
            )
            page = combined_weeks(
                derived,
                [public_bar(row, period) for row in result["rows"]],
                order=order,
                offset=offset,
                limit=limit,
            )
            result.update(page, version=None)
        else:
            result = self.store.page(**args)
            items = result["rows"]
            if period == "1w" and include_retained_evidence and items:
                items = self.store.weekly_evidence(items)
            result["rows"] = [
                public_bar(row, period, legacy=include_retained_evidence)
                for row in items
            ]
            if can_derive or week is not None:
                result["source_mode"] = "native_retained"
                for row in result["rows"]:
                    row["source_mode"] = "native_retained"
            if week is not None:
                state = getattr(self.store, "projection_status", None)
                result["projection_state"] = (
                    "unbound" if state and state() == "unbound" else "missing_or_stale"
                )
        schedule = (
            self.store.schedule(start, end, cutoff, period) if start and end else None
        )
        return dict(
            result,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < result["total"] else None,
            as_of=cutoff,
            period=period,
            catalog_version=catalog,
            provider_requests=0,
            local_only=True,
            read_mode="restricted_local",
            calendar=schedule,
            coverage=dict(
                state="LOCAL_OBSERVATIONS_ONLY",
                reason="未核实采集计划；返回行数不证明范围或全市场完整覆盖",
                historical_membership="UNKNOWN",
            ),
            missing=dict(
                assessed=False,
                rows=[],
                total=0,
                offset=missing_offset,
                limit=missing_limit,
                next_offset=None,
            ),
        )

    def instruments(
        self,
        *,
        period="1d",
        as_of=None,
        catalog_version=None,
        version=None,
        search="",
        offset=0,
        limit=100,
    ):
        require(period in PERIODS, "tdx_etf_period")
        require(
            type(offset) is int
            and 0 <= offset <= 2147483647
            and type(limit) is int
            and 1 <= limit <= 100,
            "tdx_etf_page",
        )
        require(len(search) <= 100 and "\x00" not in search, "tdx_etf_search")
        require(
            version is None or 0 < len(version) <= 160 and "\x00" not in version,
            "tdx_etf_version_unavailable",
        )
        cutoff, catalog = self.context(as_of, catalog_version)
        result = self.store.instruments(
            PERIODS[period], cutoff, catalog, version, search, offset, limit
        )
        return dict(
            result,
            as_of=cutoff,
            catalog_version=catalog,
            period=PERIODS[period],
            provider_requests=0,
            local_only=True,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < result["total"] else None,
        )
