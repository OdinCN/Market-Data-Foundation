"""Canonical publication and public read projection for the isolated ETF list."""

import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime

from market_data_foundation.canonical.kernel import CanonicalKernel
from market_data_foundation.canonical.model import (
    AcquisitionOccurrence,
    DataRun,
    DatasetVersion,
    Decision,
    EvidenceMaterial,
    EvidenceRequirement,
    FiniteScope,
    Grade,
    OutputMapping,
    PublicationRequest,
    RunKind,
    Scope,
    Transform,
    digest,
    require,
)
from market_data_foundation.canonical.postgres import PostgresLedger, validate_schema
from market_data_foundation.historical.daily_bars import (
    RAW_DAILY_BARS,
    TDX_R1_DAILY_BINDING,
    TDX_R1_DAILY_SOURCE,
)
from market_data_foundation.historical.fund_roster import (
    FundReadUnavailable,
    FundRosterReader,
)
from market_data_foundation.historical.fund_roster_contract import DEFINITION
from market_data_foundation.historical.tdx_p0_source import encoded

KIND = "etf-list"
OFFLINE_REPLAY = "offline_replay"
STRATEGY = "tdx-live-" + KIND
FUND_SCHEMA = "mdf.tdx.fund-directory.r1"
VERIFIED = {
    "VERIFIED",
    "VERIFIED_EMPTY",
    "VERIFIED_NATIVE",
    "VERIFIED_EQUIVALENT",
    "VERIFIED_EXCHANGE_EQUIVALENT",
}

# Exact contract retained by the existing live-workbench ledger. Reusing it is
# explicit; neither a same-key arbitrary definition nor a silent fallback is safe.
LEGACY_DEFINITION = replace(
    RAW_DAILY_BARS,
    identity=DEFINITION.identity,
    revision="r1",
    domain_contract="ETF list; bounded offline candidate",
    purpose="Independent ETF identity evidence and retained native observations",
    key_semantics="security_type=etf + exchange + code; day for daily",
    unit_semantics="SDK native values; no economic conversion",
    completeness_semantics="selected members/observed rows; no full market claim",
)


def postgres_etf_list_ledger(connector, schema):
    """Use a separately provisioned canonical namespace and explicit connector."""
    validate_schema(schema)
    require(
        schema.startswith("mdf_p3_canonical_kernel_r1_tdx_live_etf_"),
        "tdx_etf_list_isolated_schema_required",
    )

    @contextmanager
    def scope():
        with connector() as connection:
            require(connection.autocommit, "tdx_etf_list_autocommit_required")
            require(
                connection.execute("SELECT inet_server_addr() IS NULL").fetchone()[0],
                "tdx_etf_list_unix_socket_required",
            )
            yield PostgresLedger(connection, schema)

    return scope


@contextmanager
def canonical_fund_reader(ledger_scope, clock):
    with ledger_scope() as ledger:
        postgres = isinstance(ledger, PostgresLedger)
        with ledger.connection.transaction() if postgres else nullcontext():
            if postgres:
                ledger.connection.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                at = ledger.connection.execute(
                    "SELECT transaction_timestamp()"
                ).fetchone()[0]
            else:
                at = clock()
            yield FundRosterReader(CanonicalFundStore(ledger), clock=lambda: at)


def validate_value(value, previous):
    require(
        value.get("fund_directory_schema") == FUND_SCHEMA, "tdx_fund_directory_schema"
    )
    rows = value["rows"]
    require(0 < len(rows) <= 10000, "tdx_fund_member_budget")
    identities = set()
    for row in rows:
        market, code = row["market"], row["instrument"]
        require(
            type(market) is int
            and market in (0, 1)
            and isinstance(code, str)
            and len(code) == 6
            and code.isascii()
            and code.isdecimal()
            and row["security_id"]
            in {
                f"{prefix}:{'SH' if market else 'SZ'}:{code}"
                for prefix in ("fund", "etf")
            }
            and isinstance(row["name"], str)
            and bool(row["name"])
            and (market, code) not in identities,
            "tdx_fund_member_identity",
        )
        identities.add((market, code))
    sources = value["classification_sources"]
    for report in (sources["exchange"], sources["tdx"]):
        require(
            type(report.get("http_attempts")) is int and report["http_attempts"] >= 0,
            "tdx_fund_source_report",
        )
    exchange, native = sources["exchange"], sources["tdx"]
    require(
        exchange.get("complete") is True
        and all(
            exchange.get(k, True) is True for k in ("coverage_complete", "publishable")
        )
        and exchange.get("status") not in {"FAILED", "INCOMPLETE"},
        "tdx_fund_source_incomplete",
    )
    require(
        not native.get("exception_classification")
        and native.get("status") not in {"SOURCE_UNAVAILABLE", "FAILED", "INCOMPLETE"},
        "tdx_fund_native_source_unavailable",
    )
    prior = (previous or {}).get("classification_sources", {}).get("tdx", {})
    require(
        all(
            verification_status(native.get(collection, {}).get(name, {})) in VERIFIED
            for collection in ("groups", "labels")
            for name, fact in prior.get(collection, {}).items()
            if verification_status(fact) in VERIFIED
        ),
        "tdx_fund_native_group_source_lost_requires_review",
    )


def verification_status(fact):
    return fact.get("verification") or fact.get("status")


def published_value(ledger, cutoff, fixed=None):
    """Select the same eligible canonical version for readback and comparison."""
    kernel = CanonicalKernel(ledger, lambda: cutoff)
    candidates = []
    for version in ledger.versions_for_definition(DEFINITION.key):
        if (fixed is not None and version.identity != fixed) or not kernel.eligible(
            version, cutoff
        ):
            continue
        available = min(
            p.usable_at
            for p in ledger.publications_for_version(version.key)
            if p.request.decision == Decision.PUBLISH and p.usable_at <= cutoff
        )
        candidates.append((available, version.identity, version))
    if not candidates:
        require(fixed is None, "tdx_etf_version_unavailable")
        return None, None
    available, identity, version = max(candidates)
    content = ledger.get_content(version.key)
    require(
        content is not None and digest(content) == version.content_digest,
        "tdx_etf_content_missing",
    )
    return dict(version=identity, available_at=available), json.loads(content)


def publish(
    ledger, clock, value, provenance, identity, requests, *, retained_contract=None
):
    """Use the archived occurrence identity with the public canonical ledger."""
    token = f"{STRATEGY}-{identity}"
    retained = provenance.get("mode") == OFFLINE_REPLAY
    now = datetime.fromisoformat(provenance["normalized_at"])
    source = replace(
        TDX_R1_DAILY_SOURCE,
        identity="mdf.source.tdx.live-workbench." + KIND,
        contract_revision="r1",
        operation=KIND,
        variant="bounded-live-workbench",
        build_revision=provenance["sdk_commit"],
        acquisition_mode="live",
        completeness_contract=(
            "explicit bounded identities and pages; never full market"
        ),
        freshness_contract=(
            "fund-directory source observation and response times; "
            "membership visible at publication"
        ),
    )
    binding = replace(
        TDX_R1_DAILY_BINDING,
        identity="mdf.binding.tdx.live-workbench." + KIND,
        revision="r1",
        source=source.key,
        mappings=(
            OutputMapping(
                KIND,
                DEFINITION.key,
                "r1",
                "local-date-r1",
                Scope(),
                EvidenceRequirement(frozenset({Grade.NORMALIZED})),
            ),
        ),
        compatibility_policy="pinned SDK, exact endpoint and bounded live driver",
        limitations=("no provider fallback", "bounded coverage", "native units"),
    )
    definition = DEFINITION
    if retained_contract is not None:
        require(
            isinstance(retained_contract, tuple) and len(retained_contract) == 3,
            "tdx_etf_list_retained_contract_mismatch",
        )
        retained_source, retained_definition, retained_binding = retained_contract
        require(
            retained_source
            == replace(
                source,
                freshness_contract=(
                    "actual request/receipt times; completed daily bars only"
                ),
            )
            and retained_definition == LEGACY_DEFINITION
            and retained_binding == binding
            and all(ledger.get(record.key) == record for record in retained_contract),
            "tdx_etf_list_retained_contract_mismatch",
        )
        source, definition, binding = retained_contract
    transform = Transform("mdf.tdx.live-workbench.normalize", "r1", (("kind", KIND),))
    observations = provenance["requests"]
    run = DataRun(
        token + "-run",
        RunKind.COLLECT,
        Scope(),
        datetime.fromisoformat(observations[0]["requested_at"]),
        now,
        "success",
        binding=binding.key,
        transform=transform,
        trigger="retained_fund_directory" if retained else "live_workbench",
        budget=requests,
    )
    acquisition = AcquisitionOccurrence(
        token + "-acquisition",
        run.key,
        identity,
        source.key,
        binding.key,
        KIND,
        Scope(),
        (("peer", provenance["peer"]), ("driver_sha256", provenance["driver_sha256"])),
        run.started_at,
        now,
        None,
        None,
        "release_capture" if retained else "historical_query",
        "bounded_observed",
        "retained_original_response" if retained else "actual_live_receipt",
        "success",
        external_receipt=provenance["artifact"],
        provider_data_attempts=requests,
        pagination="bounded_pages; exhaustion unknown",
        recovery_summary="retained replay; zero new provider calls"
        if retained
        else "unknown",
    )
    content = encoded(
        dict(
            value,
            schema="mdf.tdx.live-workbench.r1",
            kind="list",
            sdk="go-v1.0.0",
            source_build=provenance["sdk_commit"],
            source=source.identity,
            raw_sha256=provenance.get("raw_sha256"),
            received_at=observations[-1].get("received_at"),
            provenance=provenance,
            qualification=dict(
                live="NOT_ATTEMPTED" if retained else "BOUNDED_ADMITTED",
                market_coverage="BOUNDED_OBSERVED",
                economic_units="NOT_CONVERTED",
            ),
        )
    )
    material = EvidenceMaterial(
        token + "-material",
        Grade.NORMALIZED,
        digest(content),
        Scope(),
        acquired_from=acquisition.key,
        controlled_ref=provenance["artifact"],
        named_class="retained_normalized_projection"
        if retained
        else "live_normalized_projection",
    )
    version = DatasetVersion(
        token,
        definition.key,
        FiniteScope(tuple(row["security_id"] for row in value["rows"])),
        Scope(),
        now,
        run.key,
        digest(content),
        binding=binding.key,
        mapping=KIND,
        acquisitions=(acquisition.key,),
        materials=(material.key,),
        transform=transform,
        completeness="bounded_observed",
    )
    kernel = CanonicalKernel(ledger, clock)
    for record in (source, definition, binding, run, acquisition, material):
        kernel.add(record)
    kernel.persist_version(version, content)
    kernel.publish(
        PublicationRequest(
            token + "-publication",
            token + "-occurrence",
            version.key,
            "tdx-live-workbench-r1",
            Decision.PUBLISH,
            Scope(),
            (material.key,),
            frozenset({Grade.NORMALIZED}),
            "bounded retained replay" if retained else "bounded live collection",
            required_completeness="bounded_observed",
        )
    )
    return token


class CanonicalFundStore:
    """Adapt a published list payload to the existing fund query projection."""

    def __init__(self, ledger):
        self.ledger = ledger

    def funds(self, cutoff, fixed):
        release, value = published_value(self.ledger, cutoff, fixed)
        if not release:
            return None, [], "no_publication"
        rows = []
        for original in value["rows"]:
            row = dict(original)
            row.setdefault("access_scope", "listed")
            if not row.get("member_evidence") and row.get("category_source"):
                row["member_evidence"] = [
                    dict(
                        source_url=row["category_source"],
                        raw_sha256=row.get("category_sha256"),
                        source_observed_at=row.get("category_observed_at"),
                        raw_exchange_type=row.get("fund_type"),
                    )
                ]
            rows.append(row)
        return release, rows, "canonical_publication"

    def indices(self, cutoff, fixed):
        if fixed not in (None, "none"):
            raise FundReadUnavailable("fund_roster_index_binding_missing")
        return None, []

    def detail(self, cutoff, fixed, row):
        return {}

    def etf_daily_ranges(self, cutoff):
        raise FundReadUnavailable("tdx_etf_reader_not_assembled")


def business_projection(value):
    """Keep classification changes, exclude renewed source receipts and digests."""
    sources = value["classification_sources"]
    return dict(
        rows=[
            {
                k: v
                for k, v in r.items()
                if k
                not in {
                    "category_source",
                    "category_sha256",
                    "category_observed_at",
                    "classification_evidence",
                    "directory_material",
                    "directory_sha256",
                    "directory_observed_at",
                    "row_locator",
                    "last_price",
                }
            }
            for r in value["rows"]
        ],
        groups={
            name: {
                k: facts.get(k)
                for k in (
                    "status",
                    "verification",
                    "members",
                    "exchange_matched",
                    "outside_exchange",
                )
            }
            for name, facts in sources["tdx"]["groups"].items()
        },
        options=value["options"],
        labels={
            provider: {
                name: {
                    k: facts.get(k)
                    for k in (
                        "status",
                        "members",
                        "exchange_matched",
                        "outside_exchange",
                        "definition",
                        "components",
                        "menu_equivalence",
                        "business_dates",
                    )
                }
                for name, facts in sources[provider].get("labels", {}).items()
            }
            for provider in ("exchange", "tdx")
        },
        # Exchange verification changes must also create a new version.
        exchange_status=_status_projection(sources["exchange"]),
    )


def _status_projection(value):
    if isinstance(value, dict):
        return {
            k: _status_projection(v)
            for k, v in value.items()
            if k
            in {
                "status",
                "complete",
                "coverage_complete",
                "classifications",
                "sources",
                "categories",
                "markets",
                "count",
                "total",
                "groups",
                "verification",
            }
            or isinstance(v, (dict, list))
        }
    if isinstance(value, list):
        return [_status_projection(v) for v in value if isinstance(v, (dict, list))]
    return value
