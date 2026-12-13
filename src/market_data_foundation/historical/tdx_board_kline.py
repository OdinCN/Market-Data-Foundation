"""Local read policy for retained ordinary TDX board quotes."""

import re
from datetime import date
from decimal import Decimal

from market_data_foundation.canonical.model import instant, require
from market_data_foundation.historical.tdx_derived_weekly_query import (
    BAR_FIELDS,
    combined_weeks,
    cross_section_week,
    derived_weeks,
    week_bounds,
)

PERIODS = {"1d": "1d", "day": "1d", "1w": "1w", "week": "1w"}
CATEGORIES = ("industry", "concept", "style", "region")
PRICE_FIELDS = ("open", "high", "low", "close")
NATIVE_UNITS = ("0.001 index point", "lot", "0.001 CNY")
# Copy only public evidence fields, never an opaque provenance/extra payload.
WEEKLY_EVIDENCE = (
    "memberships",
    "observed_at",
    "batch_observed_at",
    "observation_day",
    "phase",
    "source",
    "source_event_time",
    "source_request_offset",
    "source_count",
    "native_context_checks",
    "native_context_summary",
    "daily_reconciliation",
)


# The old published row was its retained acquisition fields plus this native
# and clock projection. Keep the current public row and directory identifiers
# on the modern endpoint, and never copy an opaque retained JSON object.
LEGACY_RETAINED_FIELDS = (
    "security_id",
    "security_type",
    "expected_sessions",
    "daily_reconciliation",
    "source_event_time",
    "price_qualification",
    "native_context",
    "native_context_reference",
    "native_context_summary",
    "source_request_offset",
    "source_count",
    "sdk",
    "memberships",
)
LEGACY_PROJECTED_FIELDS = (
    "market",
    "instrument",
    "exchange",
    "period",
    "trading_day",
    "week_start",
    "week_end",
    "source_trading_day",
    "available_at",
    "first_available_at",
    "snapshot_available_at",
    "version",
    "storage",
    "is_final",
    "is_complete",
    "bar_state",
    "price_basis",
    "raw_sha256",
    *PRICE_FIELDS,
    "volume",
    "amount",
    "price_unit",
    "prices",
    "volume_lots",
    "amount_yuan",
    "economic_units",
)


def board_identity(value):
    if value is None:
        return None
    require(
        re.fullmatch(r"(?:(?:tdx:board:)?sh:?)?[0-9]{6}", value)
        or re.fullmatch(
            r"tdx:(?:industry|concept|style|region):[a-z0-9_.-]{1,80}:[0-9]{6}", value
        ),
        "tdx_board_kline_identity",
    )
    return "tdx:board:sh:" + value[-6:]


def public_bar(item, period, category):
    row = {
        key: item.get(key)
        for key in (
            "sector_id",
            "quote_code",
            "name",
            "trading_day",
            "native_price_unit",
            "native_volume_unit",
            "native_amount_unit",
        )
    }
    row.update(
        market=1,
        exchange="SH",
        period=period,
        storage="persisted",
        price_basis="native",
    )
    for field in (*PRICE_FIELDS, "volume", "amount"):
        row[field] = item.get(field + "_native")
    row["identity_evidence"] = item.get("identity_evidence", "retained_identity")
    price_verified, volume_verified, amount_verified = (
        item.get("native_" + kind + "_unit") == unit
        for kind, unit in zip(("price", "volume", "amount"), NATIVE_UNITS, strict=True)
    )
    if price_verified:
        row.update(
            price_unit="点",
            prices={field: _scaled(row[field]) for field in PRICE_FIELDS},
        )
    if volume_verified:
        row["volume_lots"] = row["volume"]
    if amount_verified:
        row["amount_yuan"] = _scaled(row["amount"])
    if price_verified and volume_verified and amount_verified:
        row["economic_units"] = "go-v1.0.0-native-board-r1"
    elif price_verified or volume_verified or amount_verified:
        row["economic_units"] = "PARTIAL"
    else:
        row["economic_units"] = "UNVERIFIED"
    if period == "1d":
        row.update(
            {
                key: item.get(key)
                for key in (
                    "legacy_id",
                    "category",
                    "snapshot_id",
                    "available_at",
                    "source",
                    "bar_received_at",
                    "evidence_snapshot_id",
                    "evidence_available_at",
                    "batch_observed_at",
                    "evidence_sha256",
                )
            },
            version=item["snapshot_id"],
        )
    else:
        extra = item.get("extra")
        extra = extra if isinstance(extra, dict) else {}
        row.update(
            {
                key: item.get(key)
                for key in (
                    "categories",
                    "snapshot_available_at",
                    "first_available_at",
                    "week_start",
                    "week_end",
                    "source_native_day",
                    "received_at",
                    "received_at_raw",
                    "is_final",
                    "raw_sha256",
                    "content_digest",
                )
            },
            category=category or next(iter(item["categories"]), None),
            instrument=item["sector_id"][-6:],
            snapshot_id=item["version_identity"],
            version=item["version_identity"],
            available_at=item["first_available_at"],
            source_trading_day=item["source_native_day"],
            is_complete=item.get("is_final"),
            bar_state=(
                None
                if item.get("is_final") is None
                else "closed"
                if item["is_final"]
                else "partial"
            ),
        )
        row.update({key: item.get(key, extra.get(key)) for key in WEEKLY_EVIDENCE})
        for key in ("is_complete", "bar_state"):
            row[key] = item.get(key, extra.get(key, row[key]))
        if row["native_context_checks"] is None:
            row["native_context_checks"] = row["native_context_summary"]
    return row


def legacy_weekly_bar(item, category, evidence):
    modern = public_bar(item, "1w", category)
    row = {key: modern[key] for key in LEGACY_PROJECTED_FIELDS if key in modern}
    retained = evidence.get("extra", item.get("extra"))
    retained = retained if isinstance(retained, dict) else {}
    row.update(
        {key: retained[key] for key in LEGACY_RETAINED_FIELDS if key in retained}
    )
    for key in ("is_complete", "bar_state"):
        if key in retained:
            row[key] = retained[key]
    row["received_at"] = retained.get("received_at", modern["received_at_raw"])
    if row["received_at"] is None:
        row["received_at"] = modern["received_at"]
    if row.get("economic_units") == "go-v1.0.0-native-board-r1":
        row["economic_units"] = "go-v1.0.0-native-weekly-r1"
    for key in ("first_available_at", "snapshot_available_at"):
        if evidence.get(key) is not None:
            row[key] = evidence[key]
    row["available_at"] = row["first_available_at"]
    row["native_context_checks"] = (
        retained.get("native_context_summary")
        or retained.get("native_context_checks")
        or evidence.get("native_context_checks")
    )
    return row


def weekly_row_key(row):
    return row["version_identity"], row["ordinal"]


def derived_bar(item, basis):
    row = public_bar(
        {
            **basis,
            **{field + "_native": item[field] for field in BAR_FIELDS},
            "categories": [basis["category"]] if basis.get("category") else [],
            "version_identity": None,
            "content_digest": None,
            "trading_day": item["week_end"],
            "is_final": item["is_complete"],
            "first_available_at": item["available_at"],
            "source_native_day": None,
        },
        "1w",
        basis.get("category"),
    )
    row.update(item, storage="derived")
    if row["economic_units"] == "go-v1.0.0-native-board-r1":
        row["economic_units"] = "daily-derived-r1"
    return row


def projected_bar(row):
    if "open" in row:
        return derived_bar(row, dict(row, quote_code=row["code"]))
    return dict(
        row,
        trading_day=row["week_end"],
        period="1w",
        quote_code=row["code"],
        storage="derived",
        version=None,
        is_final=False,
        **dict.fromkeys(BAR_FIELDS),
    )


def _scaled(value):
    return str(Decimal(str(value)) / 1000) if value is not None else None


class BoardKline:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def has_data(self):
        return self.store.has_data(self.clock())

    def context(
        self,
        period,
        category,
        as_of,
        day,
        board_version,
        snapshot_id,
        version,
        sector_id,
        *,
        select_version=True,
    ):
        require(period in PERIODS, "tdx_board_kline_period")
        require(category in ("all", *CATEGORIES), "tdx_board_kline_category")
        require(
            snapshot_id is None or version is None or snapshot_id == version,
            "tdx_board_kline_version_unavailable",
        )
        cutoff = as_of or self.clock()
        instant(cutoff)
        sector_id = board_identity(sector_id)
        params = dict(
            period=PERIODS[period],
            category=None if category == "all" else category,
            cutoff=cutoff,
            day=day,
            sector_id=sector_id,
        )
        catalog = self.store.catalog(cutoff, day, board_version)
        params["catalog"] = catalog
        if sector_id:
            require(not self.store.is_statistics(params), "tdx_board_kline_identity")
        params["version"] = (
            self.store.selected_version(params, snapshot_id or version)
            if select_version
            else None
        )
        return params

    def page(self, params, response, offset, limit):
        return dict(
            response,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < response["total"] else None,
            as_of=params["cutoff"],
            search_as_of=params["cutoff"],
            board_version=params["catalog"],
            snapshot_id=params["version"],
            version=params["version"],
            period=params["period"],
            category=params["category"] or "all",
            provider_requests=0,
            local_only=True,
        )

    def query(
        self,
        *,
        period="1d",
        category="all",
        sector_id=None,
        start=None,
        end=None,
        day=None,
        as_of=None,
        board_version=None,
        snapshot_id=None,
        version=None,
        offset=0,
        limit=100,
        order="desc",
        local_only="true",
        legacy_weekly=False,
        weekly_source="auto",
    ):
        require(local_only in ("true", "false", "0", "1"), "tdx_board_kline_local_only")
        require(weekly_source in ("auto", "native"), "tdx_board_weekly_source")
        if day is not None and PERIODS.get(period) == "1w":
            require(
                all(value in (None, day) for value in (start, end)),
                "tdx_board_kline_range",
            )
            start = end = day
            day = None
        require(
            (start is None) == (end is None) and (start is None or start <= end),
            "tdx_board_kline_range",
        )
        require(
            all(
                value is None
                or type(value) is date
                and date(1990, 1, 1) <= value <= date(2100, 12, 31)
                for value in (day, start, end)
            ),
            "tdx_board_kline_range",
        )
        require(
            0 <= offset <= 2147483647
            and 1 <= limit <= 1000
            and order in ("asc", "desc"),
            "tdx_board_kline_page",
        )
        week = (
            cross_section_week(start, end)
            if not legacy_weekly
            and weekly_source == "auto"
            and PERIODS.get(period) == "1w"
            and sector_id is None
            and category == "all"
            and snapshot_id is None
            and version is None
            and hasattr(self.store, "projected_week")
            else None
        )
        params = self.context(
            period,
            category,
            as_of,
            day,
            board_version,
            snapshot_id,
            version,
            sector_id,
            select_version=week is None,
        )
        if week is not None:
            projection = self.store.projected_week(
                week, params["cutoff"], board_version, offset=offset, limit=limit
            )
            if projection:
                params.update(
                    version=None, catalog=projection["scope"]["catalog_version"]
                )
                response = dict(
                    rows=[projected_bar(row) for row in projection["rows"]],
                    total=projection["total"],
                    source_mode="derived_daily",
                    projection_state="ready",
                    projection_version=projection["version"],
                    projection_published_at=projection["published_at"],
                    projection_source_cutoff=projection["source_cutoff"],
                    projection_scope=projection["scope"],
                )
                return self.page(params, response, offset, limit)
            params["version"] = self.store.selected_version(params, None)
        can_derive = (
            not legacy_weekly
            and getattr(self.store, "daily_derivation_enabled", False) is True
            and weekly_source == "auto"
            and params["period"] == "1w"
            and params["sector_id"] is not None
            and snapshot_id is None
            and version is None
            and hasattr(self.store, "weekly_daily_inputs")
        )
        derived = []
        if can_derive:
            daily_args = params | {"period": "1d", "version": None}
            derive_start, derive_end = start, end
            if derive_start is None:
                latest = self.store.bars(
                    daily_args, start=None, end=None, offset=0, limit=1, order="desc"
                )["rows"]
                if latest:
                    day_value = latest[0]["trading_day"]
                    derive_start = derive_end = (
                        date.fromisoformat(day_value)
                        if isinstance(day_value, str)
                        else day_value
                    )
            if derive_start is not None:
                lower, upper = week_bounds(derive_start, derive_end)
                daily, trading = self.store.weekly_daily_inputs(
                    daily_args, lower, upper
                )
                by_day = {str(row["trading_day"]): row for row in daily}
                derived = [
                    derived_bar(row, by_day[row["source_trading_day"].isoformat()])
                    for row in derived_weeks(daily, trading, params["cutoff"])
                ]
        if derived:
            native = self.store.bars(
                params,
                start=derive_start,
                end=derive_end,
                offset=0,
                limit=(upper - lower).days // 7 + 2,
                order=order,
            )
            response = combined_weeks(
                derived,
                [public_bar(row, "1w", params["category"]) for row in native["rows"]],
                order=order,
                offset=offset,
                limit=limit,
            )
            params["version"] = None
            return self.page(params, response, offset, limit)

        response = self.store.bars(
            params, start=start, end=end, offset=offset, limit=limit, order=order
        )
        if legacy_weekly:
            require(params["period"] == "1w", "tdx_board_kline_period")
            evidence = self.store.legacy_weekly_evidence(response["rows"])
            response["rows"] = [
                legacy_weekly_bar(
                    row,
                    params["category"],
                    evidence.get(weekly_row_key(row), {}) if evidence else {},
                )
                for row in response["rows"]
            ]
        else:
            response["rows"] = [
                public_bar(row, params["period"], params["category"])
                for row in response["rows"]
            ]
            if can_derive or week is not None:
                response["source_mode"] = "native_retained"
                for row in response["rows"]:
                    row["source_mode"] = "native_retained"
            if week is not None:
                state = getattr(self.store, "projection_status", None)
                response["projection_state"] = (
                    "unbound" if state and state() == "unbound" else "missing_or_stale"
                )
        return self.page(params, response, offset, limit)

    def instruments(
        self,
        *,
        period="1d",
        category="all",
        selection=None,
        sector_id=None,
        day=None,
        as_of=None,
        board_version=None,
        snapshot_id=None,
        version=None,
        search="",
        offset=0,
        limit=100,
        local_only="true",
    ):
        require(local_only in ("true", "false", "0", "1"), "tdx_board_kline_local_only")
        require(
            day is None
            or type(day) is date
            and date(1990, 1, 1) <= day <= date(2100, 12, 31),
            "tdx_board_kline_range",
        )
        require(
            selection is None
            or sector_id is None
            or board_identity(selection) == board_identity(sector_id),
            "tdx_board_kline_identity",
        )
        require(len(search) <= 100 and "\x00" not in search, "tdx_board_kline_search")
        require(0 <= offset <= 2147483647 and 1 <= limit <= 100, "tdx_board_kline_page")
        params = self.context(
            period,
            category,
            as_of,
            day,
            board_version,
            snapshot_id,
            version,
            selection or sector_id,
        )
        response = self.store.instruments(
            params, search=search, offset=offset, limit=limit
        )
        return self.page(params, response, offset, limit)
