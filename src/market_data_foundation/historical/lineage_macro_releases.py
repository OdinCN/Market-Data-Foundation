"""Read-only lineage adapters for the deployed Claims, M3 and daily products.

No schema preparation, source acquisition, credential discovery or publication.
The caller owns the connection and the REPEATABLE READ READ ONLY transaction.
"""

import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from market_data_foundation.historical.bls_cpi_material_store import BUCKET
from market_data_foundation.historical.claims_contract import ASSET_ID as CLAIMS_ASSET
from market_data_foundation.historical.claims_contract import BY_ID as CLAIMS_METRICS
from market_data_foundation.historical.claims_store import SCHEMA as CLAIMS_SCHEMA
from market_data_foundation.historical.claims_timeseries import (
    ClaimsObservation,
    _derive,
)
from market_data_foundation.historical.financial_daily import DATASET_ID as DAILY_ASSET
from market_data_foundation.historical.financial_daily import SERIES_IDS as DAILY_SERIES
from market_data_foundation.historical.financial_daily_service import credit_bp
from market_data_foundation.historical.financial_daily_store import (
    SCHEMA as DAILY_SCHEMA,
)
from market_data_foundation.historical.m3_capital_goods import SERIES as M3_SERIES
from market_data_foundation.historical.m3_capital_goods_store import SCHEMA as M3_SCHEMA
from market_data_foundation.historical.m3_contract import M3_DEFINITION

_SHA = re.compile(r"[0-9a-f]{64}")
_FAMILIES = {
    "claims-weekly": (
        CLAIMS_SCHEMA,
        "week_ending",
        "provider_extra",
        "claims-timeseries",
    ),
    "m3-capital-goods": (M3_SCHEMA, "month", "source", "m3-capital-goods"),
    "financial-daily": (
        DAILY_SCHEMA,
        "observation_date",
        "provider_extra",
        "financial-conditions-daily",
    ),
}
ROUTES = tuple(_FAMILIES)
_BASE_COLUMNS = (
    "series_id",
    "period",
    "revision",
    "value",
    "observed_at",
    "available_at",
    "batch_id",
    "extra",
    "raw_sha256",
    "raw_locator",
)


def _instant(value):
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(at, datetime) and at.utcoffset() is not None:
            return at
    except ValueError:
        pass
    raise ValueError("lineage_aware_cutoff_required")


def _day(value):
    if type(value) is date:
        return value
    try:
        if isinstance(value, str) and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value
        ):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ValueError("lineage_date_required")


def _month(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
        value += "-01"
    result = _day(value)
    if result.day != 1:
        raise ValueError("lineage_month_required")
    return result


def _positive_revision(value):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError("lineage_positive_revision_required")
    return value


def _row(conn, family, key, cutoff, revision=None):
    """Target one business key; retain each deployed reader's pending rule."""
    schema, period, extra, _ = _FAMILIES[family]
    columns = list(_BASE_COLUMNS)
    select = (
        f"r.series_id,r.{period},r.revision,r.value,r.observed_at,r.available_at,"
        f"r.batch_id,r.{extra},b.raw_sha256,b.raw_locator"
    )
    if family == "m3-capital-goods":
        select += ",b.request,b.captured_from,b.captured_to"
        columns += ["request", "captured_from", "captured_to"]
    elif family == "financial-daily":
        select += ",b.origin,b.metadata_sha256,b.metadata_locator"
        select += ",b.metadata_observed_at,b.request"
        columns += [
            "origin",
            "metadata_sha256",
            "metadata_locator",
            "metadata_observed_at",
            "request",
        ]
    else:
        select += ",b.request"
        columns.append("request")
    predicates = " AND ".join(f"r.{k}=%({k})s" for k in key)
    params = dict(key, cutoff=_instant(cutoff))
    if _positive_revision(revision) is not None:
        predicates += " AND r.revision=%(revision)s"
        params["revision"] = revision
    else:
        same_key = " AND ".join(f"u.{k}=r.{k}" for k in key)
        pending = ""
        if family == "claims-weekly":
            pending = " AND u.revision>r.revision"
        elif family == "m3-capital-goods":
            # _select in m3_capital_goods_store blocks only when the newest
            # observed candidate is pending, within this dataset and key.
            newer_key = " AND ".join(f"n.{k}=u.{k}" for k in key)
            pending = (
                f" AND NOT EXISTS (SELECT 1 FROM {schema}.revisions n WHERE "
                f"{newer_key} AND n.revision>u.revision AND n.observed_at<=%(cutoff)s)"
            )
        # Financial project() treats ANY pending candidate as commit_pending.
        predicates += (
            f" AND NOT EXISTS (SELECT 1 FROM {schema}.revisions u WHERE {same_key}"
            f" AND u.available_at IS NULL AND u.observed_at<=%(cutoff)s{pending})"
        )
    found = conn.execute(
        f"SELECT {select} FROM {schema}.revisions r "
        f"LEFT JOIN {schema}.batches b USING(batch_id) WHERE {predicates} "
        "AND r.available_at<=%(cutoff)s ORDER BY r.revision DESC LIMIT 1",
        params,
    ).fetchone()
    return None if found is None else dict(zip(columns, found, strict=True))


def _original(locator, sha, prefix, selector, role="provider_original"):
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return []
    if locator != f"mdf-s3://{BUCKET}/macro/{prefix}/r1/{sha}/raw-response.bin":
        return []
    return [
        dict(
            backend="garage",
            locator=locator,
            sha256=sha,
            selector=selector,
            role=role,
            representation="bytes",
        )
    ]


def _missing_original(role):
    return dict(
        backend="garage",
        locator=None,
        sha256=None,
        selector=None,
        representation="bytes",
        role=role,
    )


def _fact(family, key, row):
    _, _, _, prefix = _FAMILIES[family]
    extra = row["extra"] or {}
    asset = {
        "claims-weekly": CLAIMS_ASSET,
        "m3-capital-goods": M3_DEFINITION.identity,
        "financial-daily": DAILY_ASSET,
    }[family]
    selector = {"date": str(row["period"]), "series_id": row["series_id"]}
    if family == "claims-weekly":
        selector = dict(
            collection="observations",
            match={"date": str(row["period"])},
            series_id_from_batch_request=row["series_id"],
        )
    originals = _original(row["raw_locator"], row["raw_sha256"], prefix, selector)
    if family == "m3-capital-goods":
        # This object is a capture envelope, NOT a standalone provider response.
        for original in originals:
            original["role"] = "capture_envelope"
            original["selector"] = {"schema": "mdf.m3.capture-batch.r1"}
        raw_sha = extra.get("raw_sha256")
        if originals and isinstance(raw_sha, str) and _SHA.fullmatch(raw_sha):
            originals.append(
                dict(
                    backend="garage",
                    locator=row["raw_locator"],
                    sha256=raw_sha,
                    role="provider_original",
                    representation="bytes",
                    container=dict(
                        sha256=row["raw_sha256"], encoding="snapshots[].raw_base64"
                    ),
                    selector=dict(
                        dataset=key["dataset"],
                        month=str(row["period"])[:7],
                        category_code=extra.get("category_code"),
                        data_type_code=extra.get("data_type_code"),
                        time_slot_id=extra.get("time_slot_id"),
                        retained_source_pointer=extra.get("source_pointer"),
                        pointer_basis="parser_named_rows_not_raw_JSON_pointer",
                    ),
                )
            )
    if family == "financial-daily":
        origin = row["origin"]
        role = {
            "mdf_derived": "derivation_manifest",
            "federal_reserve_board": "policy_projection_source",
            "credit_archive": "pinned_credit_archive",
            "controlled_fixture": "controlled_fixture",
        }.get(origin, "provider_original")
        for original in originals:
            original["role"] = role
            original["selector"] = dict(selector, origin=origin)
            protocol = {
                "fred": dict(
                    collection="observations", match={"date": str(row["period"])}
                ),
                "new_york_fed": dict(
                    collection="refRates",
                    match={
                        "type": row["series_id"],
                        "effectiveDate": str(row["period"]),
                    },
                ),
                "us_treasury": dict(
                    collection="Atom entry/m:properties",
                    date_field="NEW_DATE",
                    value_field=extra.get("native_field"),
                ),
                "credit_archive": dict(
                    date_column="observation_date",
                    value_column=row["series_id"],
                    archive_commit=extra.get("archive_commit"),
                ),
                "mdf_derived": dict(
                    collection="observations", match={"date": str(row["period"])}
                ),
            }.get(origin, {})
            original["selector"].update(protocol)
            if origin == "federal_reserve_board":
                original["selector"]["policy_effective_date"] = extra.get(
                    "policy_effective_date"
                )
            if origin == "us_treasury":
                original["selector"]["native_field"] = extra.get("native_field")
        originals += _original(
            row["metadata_locator"],
            row["metadata_sha256"],
            prefix,
            None,
            "provider_metadata" if origin == "fred" else "binding_metadata",
        )
    expected = 2 if family in {"m3-capital-goods", "financial-daily"} else 1
    metadata_state = (
        "response_metadata_retained"
        if len(originals) == expected
        else "partial_original_metadata"
        if originals
        else "no_original_metadata"
    )
    if len(originals) != expected:
        # A verified envelope/metadata file cannot mask a missing provider raw.
        originals.append(_missing_original("required_original_metadata_missing"))
    fact = dict(
        asset=asset,
        key=key,
        revision=row["revision"],
        publication_id=None,
        job_id=None,
        batch_id=row["batch_id"],
        observed_at=row["observed_at"],
        received_at=None,
        available_at=row["available_at"],
        value=None if row["value"] is None else str(row["value"]),
        source_fields=extra,
        originals=originals,
        originals_state=metadata_state,
    )
    if family == "m3-capital-goods":
        request = row["request"]
        fact["collection_id"] = (
            request.get("collection_id") if isinstance(request, dict) else None
        )
        fact["capture_interval"] = dict(
            start=row["captured_from"], end=row["captured_to"]
        )
    if family == "financial-daily":
        fact["origin"] = row["origin"]
        fact["metadata_observed_at"] = row["metadata_observed_at"]
    if family != "m3-capital-goods":
        fact["source_request"] = row["request"]
    return fact


def _base(conn, family, key, cutoff, revision=None):
    row = _row(conn, family, key, cutoff, revision)
    return None if row is None else _fact(family, key, row)


def _attach_derivation(fact, *, metric, formula, inputs, value, reason=None, **fields):
    fact["derivation"] = dict(
        metric=metric,
        formula=formula,
        value=value,
        missing_reason=reason,
        inputs=inputs,
        **fields,
    )
    # evidence_report verifies the complete operand chain, not just the manifest.
    for operand in inputs:
        if operand:
            for original in operand["originals"]:
                if original not in fact["originals"]:
                    fact["originals"].append(original)
    if any(
        x is None or x["originals_state"] != "response_metadata_retained"
        for x in inputs
    ):
        fact["originals_state"] = "operand_evidence_incomplete"
        fact["originals"].append(_missing_original("required_operand_evidence_missing"))
    return fact


def lookup_claims(
    conn, *, series_id, week_ending, cutoff, revision=None, metric="value"
):
    week = _day(week_ending)
    if series_id not in CLAIMS_METRICS or week.weekday() != 5:
        raise ValueError("lineage_claims_key_invalid")
    metrics = {
        "value",
        "weekly_change",
        "weekly_change_ratio",
        "local_four_week_average",
    }
    if metric not in metrics or (
        metric == "local_four_week_average"
        and CLAIMS_METRICS[series_id].statistic != "weekly_level"
    ):
        raise ValueError("lineage_claims_metric_invalid")
    fact = _base(
        conn,
        "claims-weekly",
        dict(series_id=series_id, week_ending=week),
        cutoff,
        revision,
    )
    if fact is None or metric == "value":
        return fact
    count = 4 if metric == "local_four_week_average" else 2
    inputs = [dict(fact, originals=list(fact["originals"]))]
    for n in range(1, count):
        inputs.append(
            _base(
                conn,
                "claims-weekly",
                dict(series_id=series_id, week_ending=week - timedelta(weeks=n)),
                cutoff,
            )
        )
    observations = [
        None
        if x is None
        else ClaimsObservation(
            series_id,
            x["key"]["week_ending"].isoformat(),
            None if x["value"] is None else Decimal(x["value"]),
            x["observed_at"],
            x["available_at"],
            x["revision"],
            batch_id=x["batch_id"],
        )
        for x in inputs
    ]
    operation = {
        "weekly_change": "difference",
        "weekly_change_ratio": "ratio",
        "local_four_week_average": "average",
    }[metric]
    calculated = _derive(observations, operation)
    return _attach_derivation(
        fact,
        metric=metric,
        formula={
            "difference": "value(t)-value(t-7d)",
            "ratio": "value(t)/value(t-7d)-1",
            "average": "mean(value(t),value(t-7d),value(t-14d),value(t-21d))",
        }[operation],
        inputs=inputs,
        value=calculated["value"],
        reason=calculated["missing_reason"],
        cutoff=_instant(cutoff),
    )


def lookup_m3(
    conn, *, dataset, series_id, month, cutoff, revision=None, metric="value"
):
    month = _month(month)
    if dataset not in {"m3", "advm3"} or series_id not in M3_SERIES.values():
        raise ValueError("lineage_m3_key_invalid")
    if metric not in {"value", "mom_percent"}:
        raise ValueError("lineage_m3_metric_invalid")
    key = dict(dataset=dataset, series_id=series_id, month=month)
    fact = _base(conn, "m3-capital-goods", key, cutoff, revision)
    if fact is None or metric == "value":
        return fact
    previous = (month - timedelta(days=1)).replace(day=1)
    prior = _base(conn, "m3-capital-goods", dict(key, month=previous), cutoff)
    denominator = prior["value"] if prior else None
    reason = (
        "current_missing"
        if fact["value"] is None
        else "missing_denominator"
        if denominator is None
        else "zero_denominator"
        if Decimal(denominator) == 0
        else None
    )
    value = (
        None
        if reason
        else str(
            ((Decimal(fact["value"]) / Decimal(denominator) - 1) * 100).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_EVEN
            )
        )
    )
    return _attach_derivation(
        fact,
        metric=metric,
        formula="(value(t)/value(t-1m)-1)*100",
        inputs=[dict(fact, originals=list(fact["originals"])), prior],
        value=value,
        reason=reason,
        cutoff=_instant(cutoff),
    )


def _treasury_derivation(conn, fact, cutoff):
    extra = fact["source_fields"]
    inputs, reason = [], None
    try:
        at = _instant(extra["cutoff"])
        if at > _instant(cutoff) or at > fact["observed_at"]:
            raise ValueError
        legs = extra["inputs"]
        if [x["series_id"] for x in legs] != ["DGS10", "DFII10"]:
            raise ValueError
        for leg in legs:
            if _day(leg["observation_date"]) != fact["key"]["observation_date"]:
                raise ValueError
            key = dict(
                series_id=leg["series_id"],
                observation_date=fact["key"]["observation_date"],
            )
            leg_revision = _positive_revision(leg["revision"])
            if leg_revision is None:
                raise ValueError
            operand = _base(conn, "financial-daily", key, at, leg_revision)
            inputs.append(operand)
            if (
                operand is None
                or operand["origin"] != "us_treasury"
                or leg.get("origin") != "us_treasury"
                or leg.get("state") != "observed"
                or operand["value"] is None
                or Decimal(operand["value"]) != Decimal(leg["value"])
                or operand["batch_id"] != leg["batch_id"]
                or operand["available_at"] != _instant(leg["available_at"])
            ):
                raise ValueError
        if Decimal(fact["value"]) != Decimal(inputs[0]["value"]) - Decimal(
            inputs[1]["value"]
        ):
            raise ValueError
    except ValueError, KeyError, TypeError, ArithmeticError:
        reason = "persisted_derivation_inputs_mismatch"
    if reason:
        fact["originals"].append(_missing_original("unproven_derivation_inputs"))
    return _attach_derivation(
        fact,
        metric="treasury_10y_compensation",
        formula="DGS10 - DFII10",
        inputs=inputs,
        value=fact["value"] if reason is None else None,
        reason=reason,
        cutoff=extra.get("cutoff"),
        identity="MDF_derived_not_FRED_T10YIE",
    )


def lookup_financial(
    conn, *, series_id, observation_date, cutoff, revision=None, metric="value"
):
    if series_id not in DAILY_SERIES:
        raise ValueError("lineage_financial_series_invalid")
    if metric not in {"value", "basis_points"} or (
        metric == "basis_points" and series_id not in {"BAMLC0A0CM", "BAMLH0A0HYM2"}
    ):
        raise ValueError("lineage_financial_metric_invalid")
    fact = _base(
        conn,
        "financial-daily",
        dict(series_id=series_id, observation_date=_day(observation_date)),
        cutoff,
        revision,
    )
    if fact is None:
        return None
    # The stored origin decides the protocol. An alias never triggers fallback.
    if fact["origin"] == "mdf_derived":
        return _treasury_derivation(conn, fact, cutoff)
    if metric == "basis_points":
        return _attach_derivation(
            fact,
            metric=metric,
            formula="native_percent * 100",
            inputs=[dict(fact, originals=list(fact["originals"]))],
            value=credit_bp(Decimal(fact["value"]))
            if fact["value"] is not None
            else None,
            reason="provider_missing" if fact["value"] is None else None,
            cutoff=_instant(cutoff),
        )
    return fact


def register_routes(subparsers, *, revision_type) -> None:
    """Register distinct routes on the shared CLI's existing subparsers."""
    claims = subparsers.add_parser(
        "claims-weekly", help="retained weekly claims revision"
    )
    claims.add_argument("series_id", choices=tuple(CLAIMS_METRICS))
    claims.add_argument("week_ending", type=_day)
    claims.add_argument(
        "--metric",
        choices=(
            "value",
            "weekly_change",
            "weekly_change_ratio",
            "local_four_week_average",
        ),
        default="value",
    )
    m3 = subparsers.add_parser("m3-capital-goods", help="advance/full M3 revision")
    m3.add_argument("dataset", choices=("advm3", "m3"))
    m3.add_argument("series_id", choices=tuple(M3_SERIES.values()))
    m3.add_argument("month", type=_month)
    m3.add_argument("--metric", choices=("value", "mom_percent"), default="value")
    daily = subparsers.add_parser(
        "financial-daily", help="retained daily source or derivation"
    )
    daily.add_argument("series_id", choices=DAILY_SERIES)
    daily.add_argument("observation_date", type=_day)
    daily.add_argument("--metric", choices=("value", "basis_points"), default="value")
    for route in (claims, m3, daily):
        route.set_defaults(lineage_lookup=lookup)
        route.add_argument("--revision", type=revision_type)


def lookup(conn, args):
    """Shared-CLI dispatch: return an evidence_report-compatible fact or None."""
    common = dict(
        series_id=args.series_id,
        cutoff=args.as_of,
        revision=args.revision,
        metric=getattr(args, "metric", "value"),
    )
    if args.asset == "claims-weekly":
        return lookup_claims(conn, week_ending=args.week_ending, **common)
    if args.asset == "m3-capital-goods":
        return lookup_m3(conn, dataset=args.dataset, month=args.month, **common)
    if args.asset == "financial-daily":
        return lookup_financial(conn, observation_date=args.observation_date, **common)
    raise ValueError("lineage_macro_release_route_unsupported")
