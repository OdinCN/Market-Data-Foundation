"""Retained BLS/BEA business revisions; no provider, configuration or write IO.

The monthly SQL follows PostgresTimeSeriesStore's available read, including its
pending-revision barrier. GDP keeps its own quarter key and Garage namespace.
BEA Results projections are supporting material, never HTTP originals.
"""

import argparse
from datetime import date
from decimal import Decimal

from market_data_foundation.domain_contracts.macro import BLS_PPI_FINAL_DEMAND
from market_data_foundation.historical.bea_pce import PCE_DEFINITION
from market_data_foundation.historical.bls_timeseries_profile import (
    CONSUMPTION_PROFILE,
    EMPLOYMENT_PROFILE,
    JOLTS_PROFILE,
    PCE_PROFILE,
    PPI_PROFILE,
)
from market_data_foundation.historical.consumption_contract import (
    CONSUMPTION_DEFINITION,
)
from market_data_foundation.historical.cpi_timeseries import (
    _annualized,
    _difference,
    _metrics,
    _rate,
    _ratio,
    month_at,
    month_number,
)
from market_data_foundation.historical.cpi_timeseries_store import (
    EVENT_COLUMNS,
    _revision_columns,
    _row_document,
    raw_locator,
)
from market_data_foundation.historical.employment_contract import BLS_EMPLOYMENT
from market_data_foundation.historical.gdp_contract import (
    ASSET_ID as GDP_ASSET,
)
from market_data_foundation.historical.gdp_contract import (
    METRICS as GDP_METRICS,
)
from market_data_foundation.historical.gdp_contract import (
    SERIES_IDS as GDP_SERIES,
)
from market_data_foundation.historical.gdp_contract import (
    GdpSourceError,
    quarter_start,
)
from market_data_foundation.historical.gdp_store import SCHEMA as GDP_SCHEMA
from market_data_foundation.historical.gdp_store import (
    instant as gdp_instant,
)
from market_data_foundation.historical.gdp_store import (
    raw_locator as gdp_raw_locator,
)
from market_data_foundation.historical.jolts_contract import JOLTS_DEFINITION
from market_data_foundation.historical.lineage_macro import (
    _is_digest,
    _parameters,
    _record,
)

PROFILES = {
    p.key: p
    for p in (
        PPI_PROFILE,
        EMPLOYMENT_PROFILE,
        JOLTS_PROFILE,
        PCE_PROFILE,
        CONSUMPTION_PROFILE,
    )
}
ASSETS = {
    "ppi": BLS_PPI_FINAL_DEMAND.identity,
    "employment": BLS_EMPLOYMENT.identity,
    "jolts": JOLTS_DEFINITION.identity,
    "pce": PCE_DEFINITION.identity,
    "consumption": CONSUMPTION_DEFINITION.identity,
    "gdp": GDP_ASSET,
}
ROUTES = {
    "bls-ppi": "ppi",
    "bls-employment": "employment",
    "bls-jolts": "jolts",
    "bea-pce": "pce",
    "bea-consumption-income": "consumption",
    "bea-gdp": "gdp",
}


def _select_sql(family):
    """Identifiers come exclusively from the existing, fixed product bindings."""
    if family == "gdp":
        schema, period = GDP_SCHEMA, "quarter"
        columns = (
            "series_id,quarter,revision,observed_at,batch_id,value,provider_extra,"
            "available_at"
        )
        fields = ",".join("r." + c for c in columns.split(",")) + ",b.raw_sha256"
    else:
        profile = PROFILES[family]
        schema, period = profile.schema, "month"
        fields = (
            ",".join("r." + c for c in _revision_columns(profile).split(","))
            + ",b.raw_sha256,"
            + ",".join("r." + c for c in EVENT_COLUMNS.split(","))
        )
    return f"""
SELECT {fields}, b.observed_at, b.provider_attempts
FROM {schema}.revisions AS r
JOIN {schema}.batches AS b USING (batch_id)
WHERE r.series_id = %(series_id)s AND r.{period} = %(period)s
  AND r.available_at <= %(cutoff)s
  AND (%(revision)s::integer IS NULL OR r.revision = %(revision)s)
  AND (%(revision)s::integer IS NOT NULL OR NOT EXISTS (
      SELECT 1 FROM {schema}.revisions AS pending
      WHERE pending.series_id = r.series_id AND pending.{period} = r.{period}
        AND pending.revision > r.revision AND pending.available_at IS NULL
        AND pending.observed_at <= %(cutoff)s
  ))
ORDER BY r.revision DESC
LIMIT 1
"""


def _source_selectors(family, series_id, period, document):
    if family in {"ppi", "employment", "jolts"}:
        return [
            {
                "seriesID": series_id,
                "year": f"{period.year:04d}",
                "period": f"M{period.month:02d}",
            }
        ]
    if family == "gdp":
        metric = next(m for m in GDP_METRICS if m.series_id == series_id)
        table, line, container = metric.table, metric.line, "/Results/Data"
        source_period = f"{period.year:04d}Q{(period.month - 1) // 3 + 1}"
    else:
        meta = PROFILES[family].series_metadata[series_id]
        table, line = meta["table_name"], meta["line_number"]
        source_period = f"{period.year:04d}M{period.month:02d}"
        container = (
            "/second_table/Results/Data"
            if family == "consumption" and table == "T20806"
            else "/Results/Data"
        )
    selectors = [
        {
            "container": container,
            "TableName": table,
            "LineNumber": line,
            "SeriesCode": series_id,
            "TimePeriod": source_period,
            "field": "DataValue",
        }
    ]
    if family == "pce" and document.get("bea_pct_1m") is not None:
        selectors.append(
            dict(
                selectors[0],
                container="/official_mom/Results/Data",
                TableName="T20807",
                SeriesCode="DPCERGM" if series_id == "DPCERG" else "DPCCRGM",
            )
        )
    return selectors


def _fact(conn, family, series_id, period, cutoff, revision=None):
    row = conn.execute(
        _select_sql(family),
        dict(series_id=series_id, period=period, cutoff=cutoff, revision=revision),
    ).fetchone()
    if row is None:
        return None
    if family == "gdp":
        sid, quarter, rev, observed, bid, value, extra, available, sha = row[:-2]
        # GDP's normal decoder constructs its locator eagerly. Preserve the
        # business row even when an old batch lacks a valid material digest.
        document = dict(
            series_id=sid,
            revision=rev,
            observed_at=gdp_instant(observed).isoformat(),
            batch_id=bid,
            value=None if value is None else str(value),
            available_at=gdp_instant(available).isoformat(),
            raw_sha256=sha,
            provider_extra=extra,
        )
    else:
        document = _row_document(row[:-2], profile=PROFILES[family])
    period_key = "quarter" if family == "gdp" else "month"
    status = document.get("version_status", "active")
    fact = _record(
        ASSETS[family],
        {"series_id": series_id, period_key: period},
        document["revision"],
        document["batch_id"],
        document["observed_at"],
        document["available_at"],
        [],
    )
    value = document.get("value", document.get("index_value"))
    if family == "gdp":
        metric = next(m for m in GDP_METRICS if m.series_id == series_id)
        metadata = {
            "value_unit": metric.value_unit,
            "statistic": metric.statistic,
            "table_name": metric.table,
            "line_number": metric.line,
            "unit_mult": metric.unit_mult,
            "chained_base": metric.chained_base,
            "seasonal_adjustment": metric.seasonal_adjustment,
        }
    else:
        metadata = dict(PROFILES[family].series_metadata[series_id])
        if family == "pce":
            metadata["value_unit"] = "index"
    fact.update(
        value=value,
        metadata=metadata,
        version_status=status,
        availability="withdrawn"
        if status == "withdrawn"
        else "source_unavailable"
        if value is None
        else "available",
        revision_semantics="changed_only_local_revision_not_official_vintage",
        job_id=None,
        batch={
            "batch_id": document["batch_id"],
            "observed_at": row[-2],
            "provider_attempts": row[-1],
        },
        retained_materials=[],
        gaps=["received_at_not_recorded", "job_batch_link_not_recorded"],
    )
    if family == "gdp":
        fact.update(
            estimate_kind="unknown",
            event_binding_status="unconfirmed",
            provider_extra=document["provider_extra"],
        )
    else:
        fact.update(
            provider_calculations=document["provider_calculations"],
            footnotes=document["footnotes"],
        )
    sha = document["raw_sha256"]
    is_projection = family in {"pce", "consumption", "gdp"} and status != "withdrawn"
    if is_projection:
        fact["gaps"].append("exact_http_original_not_retained")
    fact["original_metadata_status"] = (
        "missing"
        if not _is_digest(sha)
        else "projection_only"
        if is_projection
        else "available"
    )
    if is_projection or not _is_digest(sha):
        # A missing original remains a failed requested verification even if
        # other operands have originals. Null locators are intentional facts.
        fact["originals"].append(
            dict(
                backend="unknown" if is_projection else "garage",
                locator=None,
                sha256=None,
                selector=None,
                role="provider_original",
                representation="bytes",
                metadata_status="no_original_metadata",
            )
        )
    if not _is_digest(sha):
        fact["gaps"].append("no_original_metadata")
        return fact
    locator = (
        gdp_raw_locator(sha)
        if family == "gdp"
        else raw_locator(sha, profile=PROFILES[family])
    )
    selectors = (
        ["/evidence_url"]
        if status == "withdrawn"
        else _source_selectors(family, series_id, period, document)
    )
    material = dict(
        backend="garage",
        locator=locator,
        sha256=sha,
        selector=selectors[0] if len(selectors) == 1 else selectors,
        role="withdrawal_manifest"
        if status == "withdrawn"
        else "credential_free_results_projection"
        if is_projection
        else "provider_original",
        representation="bytes",
    )
    if is_projection:
        fact["retained_materials"].append(dict(material, exact_original_retained=False))
    else:
        fact["originals"].append(material)
    return fact


def _period(family, value):
    if family != "gdp":
        return date.fromisoformat(value + "-01") if isinstance(value, str) else value
    if isinstance(value, str):
        return quarter_start(value)
    if type(value) is not date or value.day != 1 or value.month not in (1, 4, 7, 10):
        raise ValueError("lineage_quarter_required")
    return value


def _comparison_period(period, lag, *, quarterly):
    number = month_number(period.strftime("%Y-%m")) - lag * (3 if quarterly else 1)
    return date.fromisoformat(month_at(number) + "-01")


def lookup(conn, args):
    """Return an evidence_report-compatible fact; caller owns the read transaction.

    --revision pins only the requested business row. Every comparison operand is
    independently selected at the same inclusive --as-of, as in the product read.
    """
    family = ROUTES.get(args.asset)
    if family is None:
        raise ValueError("lineage_agency_route_unsupported")
    series_ids = GDP_SERIES if family == "gdp" else PROFILES[family].series_ids
    if args.series_id not in series_ids:
        raise ValueError("lineage_agency_series_unsupported")
    period = _period(family, args.quarter if family == "gdp" else args.month)
    params = _parameters(period, args.as_of, args.revision)
    cutoff = params["cutoff"]
    fact = _fact(conn, family, args.series_id, period, cutoff, args.revision)
    if fact is None:
        return None
    metrics = (
        ((1, "change_1q_ratio"), (4, "change_4q_ratio"))
        if family == "gdp" and fact["metadata"]["statistic"] == "SAAR_level"
        else ()
        if family == "gdp"
        else _metrics(PROFILES[family], args.series_id)
    )
    operands, calculations = {}, {}
    for lag, name in metrics:
        previous = _comparison_period(period, lag, quarterly=family == "gdp")
        if previous not in operands:
            operands[previous] = _fact(conn, family, args.series_id, previous, cutoff)
        operand = operands[previous]
        reason = (
            "current_endpoint_unavailable"
            if fact["availability"] != "available"
            else "same_cutoff_endpoint_unavailable"
            if operand is None or operand["availability"] != "available"
            else "zero_denominator"
            if not name.startswith(("net_change", "change_1m_level"))
            and "percentage_points" not in name
            and name != "change_1m_hours"
            and Decimal(operand["value"]) == 0
            else None
        )
        formula = (
            "current - comparison"
            if name.startswith("net_change")
            or name in {"change_1m_level", "change_1m_hours"}
            or "percentage_points" in name
            else "(current / comparison) ** exponent - 1"
            if name.startswith("annualized_")
            else "(current / comparison - 1) * 100"
            if name in {"mom_pct", "yoy_pct"}
            else "current / comparison - 1"
        )
        value = None
        if reason is None:
            current, comparison = fact["value"], operand["value"]
            value = (
                _difference(current, comparison)
                if formula == "current - comparison"
                else _annualized(current, comparison, 4 if lag == 3 else 2)
                if name.startswith("annualized_")
                else _rate(current, comparison)
                if name in {"mom_pct", "yoy_pct"}
                else _ratio(current, comparison)
            )
        calculations[name] = dict(
            value=value,
            formula=formula,
            unit="ratio"
            if name.endswith("_ratio")
            else "percent"
            if name in {"mom_pct", "yoy_pct"}
            else "percentage_points"
            if "percentage_points" in name
            else fact["metadata"]["value_unit"],
            decimal_places=4
            if name.endswith("_ratio")
            else 2
            if name in {"mom_pct", "yoy_pct"}
            else None,
            rounding="ROUND_HALF_UP" if formula != "current - comparison" else None,
            comparison_key={
                "series_id": args.series_id,
                "quarter" if family == "gdp" else "month": previous,
            },
            reason=reason,
            **(
                {"exponent": 4 if lag == 3 else 2}
                if name.startswith("annualized_")
                else {}
            ),
        )
    fact["as_of"] = cutoff
    fact["calculations"] = calculations
    fact["operands"] = list(operands.values())
    # evidence_report verifies all referenced original bytes, including inputs.
    for operand in fact["operands"]:
        if operand:
            for field in ("originals", "retained_materials"):
                for material in operand[field]:
                    if material not in fact[field]:
                        fact[field].append(material)
    return fact


def _cli_period(family, value):
    try:
        return _period(family, value)
    except ValueError, GdpSourceError:
        raise argparse.ArgumentTypeError(
            "quarter must use YYYY-Qn" if family == "gdp" else "month must use YYYY-MM"
        ) from None


def register_routes(subparsers, *, revision_type) -> None:
    """Register six disjoint routes beneath the shared CLI's global options."""
    for route, family in ROUTES.items():
        parser = subparsers.add_parser(route, help=ASSETS[family])
        parser.set_defaults(lineage_lookup=lookup)
        parser.add_argument(
            "series_id",
            choices=GDP_SERIES if family == "gdp" else PROFILES[family].series_ids,
        )
        parser.add_argument(
            "quarter" if family == "gdp" else "month",
            type=lambda value, family=family: _cli_period(family, value),
        )
        parser.add_argument("--revision", type=revision_type)
