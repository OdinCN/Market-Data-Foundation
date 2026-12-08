"""Read policy for retained native stock weeks and their publication evidence."""

import re
from datetime import date
from decimal import Decimal

from market_data_foundation.canonical.model import instant, require

PERIODS = ("1w", "week")
EXCHANGES = ("SZ", "SH", "BJ")
PRICE_FIELDS = ("open", "high", "low", "close")
INVALID = "tdx_stock_weekly_parameters"
RETAINED_WEEKLY_FIELDS = (
    "raw_sha256",
    "sdk",
    "source_event_time",
    "source_request_offset",
    "source_count",
    "expected_sessions",
    "native_context",
    "native_context_reference",
    "native_context_summary",
    "native_context_checks",
    "price_qualification",
    "bar_state",
    "daily_reconciliation",
)


def retained_weekly_fields(item):
    """Project only present retained facts; a release digest is not a receipt hash."""
    fields = {key: item[key] for key in RETAINED_WEEKLY_FIELDS if key in item}
    if item.get("native_context_summary"):
        fields["native_context_checks"] = item["native_context_summary"]
    return fields


def legacy_weekly_result(result, parameters):
    """Old query envelope over the same selected public facts, without a job store."""
    result = dict(result)
    rows = []
    for item in result["rows"]:
        row = dict(item)
        if row.get("received_at_raw") is not None:
            row["received_at"] = row["received_at_raw"]
        # These are newer read-model columns, not fields of the retained old row.
        for key in (
            "code",
            "content_digest",
            "received_at_raw",
            "source_native_day",
            "publication_id",
            "name",
            "source",
            "volume_shares",
            "native_price_unit",
            "native_volume_unit",
            "native_amount_unit",
        ):
            row.pop(key, None)
        rows.append(row)
    result.update(
        rows=rows,
        coverage=None,
        execution_scope=None,
        execution_request_id=None,
        missing=dict(
            assessed=False,
            rows=[],
            total=0,
            offset=parameters.get("missing_offset", 0),
            limit=parameters.get("missing_limit", 100),
            next_offset=None,
        ),
        read_mode="temporary_readthrough"
        if result.get("read_mode") == "temporary_readthrough"
        else "restricted_local"
        if {"as_of", "version", "request_id"}.intersection(parameters)
        else "local_only",
    )
    result.pop("calendar", None)
    result.pop("catalog_version", None)
    return result


def stock_code(market, instrument):
    return EXCHANGES[market].lower() + instrument


def _scaled(value):
    return str(Decimal(value) / 1000) if value is not None else None


def public_bar(item, *, legacy=False):
    market, instrument = item["market"], item["instrument"]
    code = stock_code(market, instrument)
    row = {
        key: item.get(key)
        for key in (
            "market",
            "instrument",
            "trading_day",
            "week_start",
            "week_end",
            "source_trading_day",
            "received_at",
            "received_at_raw",
            "is_final",
            "first_available_at",
            "snapshot_available_at",
            "raw_sha256",
            "content_digest",
            "native_price_unit",
            "native_volume_unit",
            "native_amount_unit",
        )
    }
    row.update(
        code=code,
        security_id="stock:" + code,
        exchange=EXCHANGES[market],
        security_type="stock",
        period="1w",
        price_basis="native",
        storage="persisted",
        version=item["version_identity"],
        available_at=item["first_available_at"],
        is_complete=item["is_final"],
        bar_state="closed" if item["is_final"] else "partial",
    )
    row.update(retained_weekly_fields(item))
    if legacy and "raw_sha256" not in item:
        row.pop("raw_sha256", None)
    for field in (*PRICE_FIELDS, "volume", "amount"):
        row[field] = item.get(field + "_native")
    units = (
        item.get("native_price_unit") == "0.001 CNY",
        item.get("native_volume_unit") == "lot",
        item.get("native_amount_unit") == "0.001 CNY",
    )
    price_verified, volume_verified, amount_verified = units
    if price_verified:
        row.update(
            price_unit="元",
            prices={field: _scaled(row[field]) for field in PRICE_FIELDS},
        )
    if volume_verified:
        row.update(
            volume_lots=row["volume"],
            volume_shares=row["volume"] * 100 if row["volume"] is not None else None,
        )
    if amount_verified:
        row["amount_yuan"] = _scaled(row["amount"])
    if all(units):
        row["economic_units"] = "go-v1.0.0-native-weekly-r1"
    elif any(units):
        row["economic_units"] = "PARTIAL"
    else:
        row["economic_units"] = "UNVERIFIED"
    return row


class StockWeekly:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def snapshot(self, period, as_of, version, market, offset, limit, maximum):
        require(
            period in PERIODS
            and (market is None or type(market) is int and market in (0, 1, 2))
            and 0 <= offset <= 2147483647
            and 1 <= limit <= maximum,
            INVALID,
        )
        cutoff = as_of or self.clock()
        instant(cutoff)
        if version is not None:
            require(
                self.store.version(cutoff, version) is not None,
                "tdx_stock_weekly_version_unavailable",
            )
        return cutoff

    def page(self, data, cutoff, version, offset, limit):
        # The store reports one version only if it covers the entire match.
        matched_version = data.pop("version")
        if version is None:
            version = matched_version
            if data["total"] == 0:
                # Preserve the release metadata of legacy empty responses.
                version = self.store.version(cutoff, None)
        return dict(
            data,
            period="1w",
            as_of=cutoff,
            version=version,
            offset=offset,
            limit=limit,
            next_offset=offset + limit if offset + limit < data["total"] else None,
            local_only=True,
            provider_requests=0,
        )

    def query(
        self,
        *,
        period="1w",
        market=None,
        instrument=None,
        start=None,
        end=None,
        day=None,
        latest="false",
        as_of=None,
        version=None,
        order="desc",
        offset=0,
        limit=100,
        local_only="true",
        security_type="stock",
        basis="native",
        missing_offset=0,
        missing_limit=100,
        include_retained_evidence=False,
    ):
        require(
            local_only in ("true", "false", "0", "1")
            and security_type == "stock"
            and basis == "native"
            and order in ("desc", "asc")
            and latest in ("true", "false")
            and (
                instrument is None
                or market is not None
                and re.fullmatch(r"[0-9]{6}", instrument)
            ),
            INVALID,
        )
        require(
            type(missing_offset) is int
            and 0 <= missing_offset <= 2147483647
            and type(missing_limit) is int
            and 1 <= missing_limit <= 1000,
            INVALID,
        )
        if day is not None:
            require(all(value in (None, day) for value in (start, end)), INVALID)
            start = end = day
        require(
            all(
                value is None
                or type(value) is date
                and date(1990, 1, 1) <= value <= date(2100, 12, 31)
                for value in (start, end)
            )
            and (start is None or end is None or start <= end)
            and (latest == "false" or instrument and start is None and end is None),
            INVALID,
        )
        cutoff = self.snapshot(period, as_of, version, market, offset, limit, 1000)
        data = self.store.bars(
            cutoff,
            version,
            market,
            instrument,
            start,
            end,
            latest=latest == "true",
            order=order,
            offset=offset,
            limit=limit,
        )
        if include_retained_evidence and data["rows"]:
            data["rows"] = self.store.weekly_evidence(data["rows"])
        data["rows"] = [
            public_bar(row, legacy=include_retained_evidence) for row in data["rows"]
        ]
        return self.page(
            dict(
                data,
                coverage={
                    "state": "LOCAL_OBSERVATIONS_ONLY",
                    "historical_membership": "UNKNOWN",
                },
                missing=dict(
                    assessed=False,
                    rows=[],
                    total=0,
                    offset=missing_offset,
                    limit=missing_limit,
                    next_offset=None,
                ),
                read_mode="restricted_local",
            ),
            cutoff,
            version,
            offset,
            limit,
        )

    def instruments(
        self,
        *,
        period="1w",
        market=None,
        search="",
        as_of=None,
        version=None,
        offset=0,
        limit=100,
    ):
        require(
            isinstance(search, str)
            and re.fullmatch(r"(?:(?:sz|sh|bj)?[0-9]{0,6})", search.strip().lower()),
            INVALID,
        )
        cutoff = self.snapshot(period, as_of, version, market, offset, limit, 100)
        data = self.store.instruments(
            cutoff,
            version,
            market,
            search=search.strip().lower(),
            offset=offset,
            limit=limit,
        )
        for row in data["rows"]:
            row.update(
                code=stock_code(row["market"], row["instrument"]),
                identity_evidence="retained_identity",
            )
        return self.page(data, cutoff, version, offset, limit)
