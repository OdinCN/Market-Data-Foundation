"""Opt-in DEV composition of capability-specific monthly time-series Hosts."""

from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request

from market_data_foundation.historical import (
    ashare_calendar,
    etf_kline_contract,
    fund_roster_contract,
    index_kline_contract,
    tdx_board_kline_contract,
    tdx_board_roster_contract,
)
from market_data_foundation.historical.bls_timeseries_profile import (
    CONSUMPTION_PROFILE,
    CPI_PROFILE,
    EMPLOYMENT_PROFILE,
    JOLTS_PROFILE,
    PCE_PROFILE,
    PPI_PROFILE,
)
from market_data_foundation.historical.cpi_release_schedule import CpiReleaseScheduler
from market_data_foundation.historical.cpi_timeseries import (
    DEFAULT_REQUEST_CONTROL_PATH,
    CpiTimeSeriesService,
    build_service,
    build_source,
)
from market_data_foundation.historical.cpi_timeseries_cli import (
    WorkerService,
    persisted_history_start,
)
from market_data_foundation.historical.cpi_timeseries_store import (
    PostgresTimeSeriesStore,
)
from market_data_foundation.historical.index_roster_contract import (
    CAPABILITY_ID as INDEX_ROSTER_CAPABILITY,
)
from market_data_foundation.historical.index_roster_contract import (
    PREFIX as INDEX_ROSTER_PREFIX,
)
from market_data_foundation.historical.pce_release_schedule import PceReleaseScheduler
from market_data_foundation.storage.postgres_runtime_config import load_pg_config
from market_data_foundation.web.cpi_api import create_app
from market_data_foundation.web.cpi_query import CpiQueryAccess
from market_data_foundation.web.cpi_timeseries_api import (
    PREFIXES,
    TimeSeriesHost,
    admitted_job,
    admitted_strategy,
    timeseries_router,
)
from market_data_foundation.web.cpi_timeseries_jobs import WebError
from market_data_foundation.web.package_catalog import (
    CredentialState,
    Eligibility,
    HistoryEvidence,
    PackageError,
)
from market_data_foundation.web.packages import PackageHost
from market_data_foundation.web.pce_api import add_read_routes
from market_data_foundation.web.pce_dev_host import CANDIDATE_ORIGIN, admitted
from market_data_foundation.web.pce_timeseries import PceTimeSeriesHost
from market_data_foundation.web.readonly_host import (
    ReadonlyRuntime,
    _clock,
    admitted_package_save,
    admitted_package_verify,
)


class LocalOnlySource:
    def fetch(self, *_args, **_kwargs):
        raise RuntimeError("local_only_source_required")


class TimeSeriesPackages(PackageHost):
    """CPI eligibility uses time-series evidence without inventing Publication."""

    def credential_states(self, package_id, record, *, source_ids=None):
        scoped = getattr(self, "scoped_credentials", None)
        if source_ids is None or scoped is None:
            return super().credential_states(package_id, record, source_ids=source_ids)
        # Keep reference precedence and failure handling in PackageHost while
        # restricting legacy credential inspection to this capability's source.
        isolated = PackageHost(
            self.store,
            self.environment_id,
            credentials=lambda environment, package, current: scoped(
                environment, package, current, source_ids=source_ids
            ),
            credential_replace_enabled=self.credential_replace_enabled,
        )
        return isolated.credential_states(package_id, record, source_ids=source_ids)

    def project(self, package_id, record, access):
        view = super().project(package_id, record, access)
        if package_id == "tdx":
            tdx = getattr(self, "tdx_runtime", None)
            assets = []
            for asset in view.assets:
                revisions = []
                for revision in asset.revisions:
                    if (
                        revision.definition_ref.identity
                        == fund_roster_contract.DEFINITION.identity
                        and getattr(self, "tdx_etf_list_write_bound", False)
                    ):
                        revision = revision.model_copy(
                            update={
                                "collect": Eligibility(
                                    allowed=None,
                                    reasons=[
                                        "tdx_etf_list_status_checks_worker_and_capability"
                                    ],
                                ),
                                "plan": Eligibility(
                                    allowed=None,
                                    reasons=["tdx_etf_list_strategy_read_required"],
                                ),
                            }
                        )
                    if revision.definition_ref.identity == ashare_calendar.ASSET:
                        write_bound = getattr(self, "calendar_write_bound", False)
                        revision = revision.model_copy(
                            update={
                                "collect": Eligibility(
                                    allowed=None if write_bound else False,
                                    reasons=[
                                        "calendar_status_checks_worker_and_capability"
                                        if write_bound
                                        else "calendar_write_not_bound"
                                    ],
                                ),
                                "upstream_read": Eligibility(
                                    allowed=False, reasons=["calendar_query_local_only"]
                                ),
                                "plan": Eligibility(
                                    allowed=None,
                                    reasons=["calendar_strategy_read_required"],
                                ),
                            }
                        )
                    if revision.definition_ref.identity in {
                        "mdf.market.tdx.stock.daily.native",
                        "mdf.market.tdx.stock.roster",
                    }:
                        revision = revision.model_copy(
                            update={
                                "collect": Eligibility(
                                    allowed=bool(tdx and tdx.options.allow_collect),
                                    reasons=["tdx_dev_explicit_opt_in"],
                                ),
                                "plan": Eligibility(
                                    allowed=bool(
                                        tdx
                                        and tdx.strategy is not None
                                        and tdx.strategy.read()["worker_online"]
                                    ),
                                    reasons=["tdx_resident_executor_observed"],
                                ),
                                "upstream_read": Eligibility(
                                    allowed=bool(
                                        tdx
                                        and tdx.options.allow_read
                                        and tdx.options.allow_source_query
                                        and tdx.options.origin
                                        == "http://192.168.10.20:18766"
                                        and revision.definition_ref.identity
                                        == "mdf.market.tdx.stock.daily.native"
                                    ),
                                    reasons=[
                                        "tdx_ephemeral_source_query_opt_in"
                                        if tdx
                                        and tdx.options.allow_source_query
                                        and revision.definition_ref.identity
                                        == "mdf.market.tdx.stock.daily.native"
                                        else "tdx_queries_local_only"
                                    ],
                                ),
                            }
                        )
                    revisions.append(revision)
                assets.append(asset.model_copy(update={"revisions": revisions}))
            calendar_visible = any(a.identity == ashare_calendar.ASSET for a in assets)
            return view.model_copy(
                update={
                    "assets": assets,
                    "capabilities": [
                        cap
                        for cap in view.capabilities
                        if cap.capability_id != ashare_calendar.CAPABILITY_ID
                        or calendar_visible
                    ],
                    "configuration_readonly_capability_ids": [
                        *view.configuration_readonly_capability_ids,
                        *([ashare_calendar.CAPABILITY_ID] if calendar_visible else []),
                    ],
                }
            )
        if package_id != "macro":
            return view
        hosts = self.timeseries_hosts
        definitions = {
            (c.definition_ref.identity, c.definition_ref.revision): hosts[
                c.capability_id
            ]
            for c in view.capabilities
            if c.capability_id in hosts
        }
        assets = []
        for asset in view.assets:
            revisions = []
            for revision in asset.revisions:
                host = definitions.get(
                    (revision.definition_ref.identity, revision.definition_ref.revision)
                )
                if host is None and revision.definition_ref.identity in {
                    "mdf.macro.bls.employment.ces-cps",
                    "mdf.macro.census.retail",
                    "mdf.macro.bea.consumption-income",
                    "mdf.macro.bea.gdp-growth",
                    "mdf.macro.dol.claims",
                    "mdf.macro.bls.jolts",
                    "mdf.macro.census.durable-capital-goods",
                }:
                    unavailable = Eligibility(
                        allowed=False,
                        reasons=[
                            "m3_timeseries_not_enabled"
                            if revision.definition_ref.identity
                            == "mdf.macro.census.durable-capital-goods"
                            else "jolts_timeseries_not_enabled"
                            if revision.definition_ref.identity == "mdf.macro.bls.jolts"
                            else "claims_timeseries_not_enabled"
                            if revision.definition_ref.identity
                            == "mdf.macro.dol.claims"
                            else "gdp_timeseries_not_enabled"
                            if revision.definition_ref.identity
                            == "mdf.macro.bea.gdp-growth"
                            else "consumption_timeseries_not_enabled"
                            if revision.definition_ref.identity
                            == "mdf.macro.bea.consumption-income"
                            else "retail_timeseries_not_enabled"
                            if revision.definition_ref.identity
                            == "mdf.macro.census.retail"
                            else "employment_timeseries_not_enabled"
                        ],
                    )
                    revision = revision.model_copy(
                        update={
                            key: unavailable
                            for key in (
                                "local_read",
                                "upstream_read",
                                "collect",
                                "plan",
                            )
                        }
                    )
                if (
                    revision.definition_ref.identity
                    == "mdf.macro.financial-conditions.daily"
                ):
                    financial = getattr(self, "financial_options", None)
                    periodic_available = bool(
                        financial
                        and financial.allow_read
                        and financial.allow_collect
                        and financial.allow_strategy
                        and financial.state_directory
                        and financial.window_path
                    )
                    revision = revision.model_copy(
                        update={
                            "collect": Eligibility(
                                allowed=bool(financial and financial.allow_collect),
                                reasons=["financial_manual_host_opt_in"],
                            ),
                            "upstream_read": Eligibility(
                                allowed=None,
                                reasons=[
                                    "financial_named_sources_checked_per_explicit_job"
                                ],
                            ),
                            "plan": Eligibility(
                                allowed=periodic_available,
                                reasons=[
                                    "financial_periodic_host_opt_in"
                                    if periodic_available
                                    else "financial_periodic_host_not_enabled"
                                ],
                            ),
                        }
                    )
                if host is not None:
                    source = host.source(record)
                    capabilities = host.capabilities(source)
                    upstream = host.upstream_access(source)
                    readable = (
                        revision.local_holding == "PRESENT"
                        and revision.metadata_view_permission == "allowed"
                        and capabilities["query"]
                    )
                    revision = revision.model_copy(
                        update={
                            "local_read": Eligibility(
                                allowed=readable,
                                reasons=[
                                    host.profile.key + "_timeseries_local_coverage"
                                    if readable
                                    else host.profile.key
                                    + "_timeseries_read_unavailable"
                                ],
                            ),
                            "upstream_read": Eligibility(
                                allowed=upstream["allowed"],
                                reasons=[
                                    upstream["reason"]
                                    or host.profile.key + "_local_first_gap_passthrough"
                                ],
                            ),
                            "collect": Eligibility(
                                allowed=capabilities["collect"],
                                reasons=[
                                    capabilities["reason"]
                                    or "host_and_package_authorized"
                                ],
                            ),
                            "plan": Eligibility(
                                allowed=False, reasons=["web_host_has_no_worker"]
                            ),
                        }
                    )
                revisions.append(revision)
            assets.append(asset.model_copy(update={"revisions": revisions}))
        return view.model_copy(update={"assets": assets})


class TimeSeriesRuntime(ReadonlyRuntime):
    def __init__(
        self,
        settings,
        *,
        schedule_path,
        job_directory,
        connector=None,
        clock=_clock,
        cpi_access=CpiQueryAccess(),
        pce_access=CpiQueryAccess(),
        allow_collect=False,
        read_service_factory=None,
        write_service_factory=None,
        max_collect_months=None,
        history_start="1999-01",
        query_service_factory=None,
        ppi_enabled=False,
        ppi_read_service_factory=None,
        ppi_write_service_factory=None,
        ppi_query_service_factory=None,
        ppi_schedule_path=None,
        ppi_job_directory=None,
        ppi_access=CpiQueryAccess(),
        ppi_allow_collect=False,
        ppi_history_start=None,
        pce_enabled=False,
        pce_read_service_factory=None,
        pce_write_service_factory=None,
        pce_query_service_factory=None,
        pce_schedule_path=None,
        pce_job_directory=None,
        pce_allow_collect=False,
        pce_history_start=None,
        pce_calendar_fetcher=None,
        pce_request_control_path=None,
        employment_enabled=False,
        employment_read_service_factory=None,
        employment_write_service_factory=None,
        employment_query_service_factory=None,
        employment_schedule_path=None,
        employment_job_directory=None,
        employment_history_start=None,
        employment_access=CpiQueryAccess(),
        employment_allow_collect=False,
        employment_calendar_fetcher=None,
        employment_reference_fetcher=None,
        consumption_enabled=False,
        consumption_read_service_factory=None,
        consumption_write_service_factory=None,
        consumption_query_service_factory=None,
        consumption_schedule_path=None,
        consumption_job_directory=None,
        consumption_history_start=None,
        consumption_access=CpiQueryAccess(),
        consumption_allow_collect=False,
        consumption_calendar_fetcher=None,
        retail_enabled=False,
        retail_schedule_path=None,
        retail_request_control_path=None,
        retail_calendar_fetcher=None,
        retail_access=CpiQueryAccess(),
        retail_allow_collect=False,
        retail_allow_source=False,
        retail_artifacts_path=None,
        retail_job_directory=None,
        retail_read_service_factory=None,
        retail_write_service_factory=None,
        retail_query_service_factory=None,
        gdp_options=None,
        claims_options=None,
        jolts_options=None,
        m3_query_host=None,
        m3_options=None,
    ):
        if m3_query_host is not None:
            from market_data_foundation.web.m3_query_api import M3QueryHost

            if not isinstance(m3_query_host, M3QueryHost):
                raise ValueError("m3_query_host_invalid")
        self.m3_query_host = m3_query_host
        super().__init__(
            settings,
            connector=connector,
            clock=clock,
            cpi_access=cpi_access,
            pce_access=pce_access,
        )
        if not isinstance(ppi_access, CpiQueryAccess):
            raise ValueError("readonly_explicit_access_required")
        if type(ppi_enabled) is not bool or type(ppi_allow_collect) is not bool:
            raise ValueError("explicit_timeseries_permissions_required")
        self.accesses["ppi"] = ppi_access
        self.employment_timeseries = None
        self.accesses["employment"] = employment_access
        if (
            not isinstance(employment_access, CpiQueryAccess)
            or type(employment_enabled) is not bool
            or type(employment_allow_collect) is not bool
        ):
            raise ValueError("explicit_timeseries_permissions_required")
        self.ppi_timeseries = None
        self.pce_timeseries = None
        if type(pce_enabled) is not bool or type(pce_allow_collect) is not bool:
            raise ValueError("explicit_timeseries_permissions_required")
        self.packages = TimeSeriesPackages(
            self.packages.store,
            settings.environment_id,
            authorize=self.authorize_package,
            credentials=self.credential_states,
            credential_loader=self.load_legacy_key,
            history=self.history,
            credential_replace_enabled=settings.package_config_save,
        )
        self.packages.scoped_credentials = self.scoped_credential_states
        self.retail_timeseries = None
        self.accesses["retail"] = retail_access
        self.retail_artifacts_path = retail_artifacts_path
        if any(
            type(v) is not bool
            for v in (retail_enabled, retail_allow_collect, retail_allow_source)
        ) or not isinstance(retail_access, CpiQueryAccess):
            raise ValueError("explicit_timeseries_permissions_required")
        from market_data_foundation.historical.cpi_request_control import (
            CpiRequestControl,
        )

        self.request_control = CpiRequestControl(
            DEFAULT_REQUEST_CONTROL_PATH
            if self.profile is not None
            else Path(schedule_path).with_name("request-control.json"),
            clock=clock,
        )
        self.timeseries = TimeSeriesHost(
            packages=self.packages,
            read_service_factory=read_service_factory or self.read_service,
            write_service_factory=write_service_factory or self.write_service,
            scheduler=CpiReleaseScheduler(
                WorkerService(self.worker_service),
                schedule_path,
                clock=clock,
                history_start=persisted_history_start(schedule_path, history_start),
                auto_mode=True,
            ),
            query_service_factory=query_service_factory or self.query_service,
            job_directory=job_directory,
            allow_collect=allow_collect,
            query_allowed=(
                cpi_access.metadata_permission == "allowed"
                and cpi_access.read_permission == "allowed"
            ),
            max_collect_months=max_collect_months,
            clock=clock,
        )
        self.packages.timeseries = self.timeseries
        self.packages.timeseries_hosts = {"cpi": self.timeseries}
        configured = ppi_enabled or any(
            factory is not None
            for factory in (
                ppi_read_service_factory,
                ppi_write_service_factory,
                ppi_query_service_factory,
            )
        )
        if configured:
            if ppi_schedule_path is None or ppi_job_directory is None:
                raise ValueError("ppi_independent_paths_required")
            if not all(
                Path(p).is_absolute() and ".." not in Path(p).parts
                for p in (ppi_schedule_path, ppi_job_directory)
            ):
                raise ValueError("ppi_independent_absolute_paths_required")
            if (
                Path(ppi_schedule_path).resolve() == Path(schedule_path).resolve()
                or Path(ppi_job_directory).resolve() == Path(job_directory).resolve()
            ):
                raise ValueError("ppi_independent_paths_required")
            baseline = ppi_history_start
            if baseline is None:
                raise ValueError("ppi_history_start_evidence_required")
            self.ppi_timeseries = TimeSeriesHost(
                profile=PPI_PROFILE,
                packages=self.packages,
                read_service_factory=ppi_read_service_factory or self.ppi_read_service,
                write_service_factory=ppi_write_service_factory
                or (self.ppi_write_service if ppi_enabled else None),
                query_service_factory=ppi_query_service_factory
                or (self.ppi_query_service if ppi_enabled else None),
                scheduler=CpiReleaseScheduler(
                    WorkerService(self.ppi_worker_service, profile=PPI_PROFILE),
                    ppi_schedule_path,
                    profile=PPI_PROFILE,
                    clock=clock,
                    history_start=persisted_history_start(ppi_schedule_path, baseline),
                    auto_mode=True,
                ),
                job_directory=ppi_job_directory,
                allow_collect=ppi_allow_collect,
                query_allowed=ppi_access.metadata_permission == "allowed"
                and ppi_access.read_permission == "allowed",
                max_collect_months=max_collect_months,
                clock=clock,
            )
            self.packages.timeseries_hosts["ppi"] = self.ppi_timeseries

        pce_configured = pce_enabled or any(
            factory is not None
            for factory in (
                pce_read_service_factory,
                pce_write_service_factory,
                pce_query_service_factory,
            )
        )
        if pce_configured:
            from market_data_foundation.historical.pce_timeseries_source import (
                BeaRequestControl,
            )

            control_path = Path(
                pce_request_control_path
                or (settings.config_directory / "bea-timeseries-request-control.json")
            )
            if not control_path.is_absolute() or ".." in control_path.parts:
                raise ValueError("bea_absolute_request_control_path_required")
            if control_path.resolve() == self.request_control.state_path.resolve():
                raise ValueError("bea_independent_request_control_required")
            self.bea_request_control = BeaRequestControl(control_path.resolve())
            if pce_schedule_path is None or pce_job_directory is None:
                raise ValueError("pce_independent_paths_required")
            new_paths = (pce_schedule_path, pce_job_directory)
            if not all(
                Path(p).is_absolute() and ".." not in Path(p).parts for p in new_paths
            ):
                raise ValueError("pce_independent_absolute_paths_required")
            existing_paths = [schedule_path, job_directory]
            if configured:
                existing_paths.extend((ppi_schedule_path, ppi_job_directory))
            resolved = [Path(p).resolve() for p in new_paths]
            existing = [Path(p).resolve() for p in existing_paths]
            if any(
                left == right or left in right.parents or right in left.parents
                for left, right in [
                    (resolved[0], resolved[1]),
                    *((left, right) for left in resolved for right in existing),
                ]
            ):
                raise ValueError("pce_independent_paths_required")
            from market_data_foundation.historical.cpi_timeseries import month_at

            now = clock().astimezone(ZoneInfo("Asia/Shanghai"))
            # Match the 240-month preset ending in Beijing's previous month.
            baseline = pce_history_start or month_at(
                now.year * 12 + now.month - 2 - 239
            )
            scheduler_options = {}
            if pce_calendar_fetcher is not None:
                scheduler_options["calendar_fetcher"] = pce_calendar_fetcher
            self.pce_timeseries = PceTimeSeriesHost(
                packages=self.packages,
                read_service_factory=pce_read_service_factory or self.pce_read_service,
                write_service_factory=pce_write_service_factory
                or (self.pce_write_service if pce_enabled else None),
                query_service_factory=pce_query_service_factory
                or (self.pce_query_service if pce_enabled else None),
                scheduler=PceReleaseScheduler(
                    WorkerService(self.pce_worker_service, profile=PCE_PROFILE),
                    pce_schedule_path,
                    clock=clock,
                    history_start=persisted_history_start(pce_schedule_path, baseline),
                    **scheduler_options,
                ),
                job_directory=pce_job_directory,
                allow_collect=pce_allow_collect,
                query_allowed=pce_access.metadata_permission == "allowed"
                and pce_access.read_permission == "allowed",
                max_collect_months=max_collect_months,
                clock=clock,
            )
            self.packages.timeseries_hosts["pce"] = self.pce_timeseries

        self.consumption_timeseries = None
        self.accesses["consumption"] = consumption_access
        if not isinstance(consumption_access, CpiQueryAccess) or any(
            type(v) is not bool
            for v in (consumption_enabled, consumption_allow_collect)
        ):
            raise ValueError("explicit_timeseries_permissions_required")
        if consumption_enabled or any(
            factory is not None
            for factory in (
                consumption_read_service_factory,
                consumption_write_service_factory,
                consumption_query_service_factory,
            )
        ):
            from market_data_foundation.historical.consumption_schedule import (
                ConsumptionReleaseScheduler,
            )
            from market_data_foundation.historical.cpi_timeseries import month_at
            from market_data_foundation.historical.pce_timeseries_source import (
                BeaRequestControl,
            )
            from market_data_foundation.web.consumption_timeseries import (
                ConsumptionTimeSeriesHost,
            )

            paths = [consumption_schedule_path, consumption_job_directory]
            prior = [
                schedule_path,
                job_directory,
                ppi_schedule_path,
                ppi_job_directory,
                pce_schedule_path,
                pce_job_directory,
                employment_schedule_path,
                employment_job_directory,
                retail_schedule_path,
                retail_job_directory,
            ]
            prior += [
                Path(p).with_name(name)
                for p, name in (
                    (schedule_path, "strategy.json"),
                    (ppi_schedule_path, "ppi-strategy.json"),
                    (pce_schedule_path, "pce-strategy.json"),
                    (employment_schedule_path, "employment-strategy.json"),
                    (retail_schedule_path, "retail-strategy.json"),
                )
                if p is not None
            ]
            if any(
                p is None or not Path(p).is_absolute() or ".." in Path(p).parts
                for p in paths
            ):
                raise ValueError("consumption_independent_absolute_paths_required")
            resolved = [Path(p).resolve() for p in paths]
            if any(
                a == b or a in b.parents or b in a.parents
                for a, b in [
                    (resolved[0], resolved[1]),
                    *(
                        (a, Path(b).resolve())
                        for a in resolved
                        for b in prior
                        if b is not None
                    ),
                ]
            ):
                raise ValueError("consumption_independent_paths_required")
            if not hasattr(self, "bea_request_control"):
                control = Path(
                    pce_request_control_path
                    or settings.config_directory / "bea-timeseries-request-control.json"
                )
                if not control.is_absolute() or ".." in control.parts:
                    raise ValueError("bea_absolute_request_control_path_required")
                if control.resolve() == self.request_control.state_path.resolve():
                    raise ValueError("bea_independent_request_control_path_required")
                self.bea_request_control = BeaRequestControl(control)
            if any(
                a == self.bea_request_control.state_path.resolve()
                or a in self.bea_request_control.state_path.resolve().parents
                for a in resolved
            ):
                raise ValueError("consumption_independent_paths_required")
            now = clock().astimezone(ZoneInfo("Asia/Shanghai"))
            baseline = consumption_history_start or month_at(
                now.year * 12 + now.month - 2 - 239
            )
            scheduler_options = (
                {"calendar_fetcher": consumption_calendar_fetcher}
                if consumption_calendar_fetcher is not None
                else {}
            )
            self.consumption_timeseries = ConsumptionTimeSeriesHost(
                packages=self.packages,
                read_service_factory=consumption_read_service_factory
                or self.consumption_read_service,
                write_service_factory=consumption_write_service_factory
                or (self.consumption_write_service if consumption_enabled else None),
                query_service_factory=consumption_query_service_factory
                or (self.consumption_query_service if consumption_enabled else None),
                scheduler=ConsumptionReleaseScheduler(
                    WorkerService(
                        self.consumption_worker_service, profile=CONSUMPTION_PROFILE
                    ),
                    consumption_schedule_path,
                    clock=clock,
                    history_start=persisted_history_start(
                        consumption_schedule_path, baseline
                    ),
                    **scheduler_options,
                ),
                job_directory=consumption_job_directory,
                allow_collect=consumption_allow_collect,
                query_allowed=consumption_access.metadata_permission == "allowed"
                and consumption_access.read_permission == "allowed",
                max_collect_months=max_collect_months,
                clock=clock,
            )
            self.packages.timeseries_hosts["consumption"] = self.consumption_timeseries

        if self.pce_timeseries is not None or self.consumption_timeseries is not None:
            from market_data_foundation.historical.bea_shared_material import (
                calendar_fetcher,
            )

            shared_dir = self.bea_request_control.state_path.parent
            shared_calendar = calendar_fetcher(
                shared_dir / "bea-pio-calendar.json", clock=clock
            )
            from market_data_foundation.historical.pce_release_schedule import (
                fetch_official_html,
                parse_official_html,
            )

            shared_backup = calendar_fetcher(
                shared_dir / "bea-pio-calendar-html.json",
                fetcher=fetch_official_html,
                parser=parse_official_html,
                clock=clock,
            )
            for host, explicit in (
                (self.pce_timeseries, pce_calendar_fetcher),
                (self.consumption_timeseries, consumption_calendar_fetcher),
            ):
                if host is not None:
                    host.material_state_path = (
                        shared_dir / "bea-pio-material-acquisition.json"
                    )
                    if explicit is None:
                        host.scheduler.calendar_fetcher = shared_calendar
                        host.scheduler.fallback_fetcher = shared_backup

        if employment_enabled:
            paths = (employment_schedule_path, employment_job_directory)
            existing = [
                schedule_path,
                job_directory,
                ppi_schedule_path,
                ppi_job_directory,
                pce_schedule_path,
                pce_job_directory,
            ]
            if any(
                p is None or not Path(p).is_absolute() or ".." in Path(p).parts
                for p in paths
            ):
                raise ValueError("employment_independent_absolute_paths_required")
            resolved = [Path(p).resolve() for p in paths]
            prior = [Path(p).resolve() for p in existing if p is not None]
            if any(
                a == b or a in b.parents or b in a.parents
                for a, b in [
                    (resolved[0], resolved[1]),
                    *((a, b) for a in resolved for b in prior),
                ]
            ):
                raise ValueError("employment_independent_paths_required")
            from market_data_foundation.historical.cpi_timeseries import month_at

            now = clock().astimezone(ZoneInfo("Asia/Shanghai"))
            baseline = employment_history_start or month_at(
                now.year * 12 + now.month - 2 - 239
            )
            scheduler_options = {}
            if employment_calendar_fetcher is not None:
                scheduler_options["calendar_fetcher"] = employment_calendar_fetcher
            if employment_reference_fetcher is not None:
                scheduler_options["reference_fetcher"] = employment_reference_fetcher
            from market_data_foundation.historical.employment_release_schedule import (
                EmploymentReleaseScheduler,
            )
            from market_data_foundation.web.employment_timeseries import (
                EmploymentTimeSeriesHost,
            )

            self.employment_timeseries = EmploymentTimeSeriesHost(
                packages=self.packages,
                read_service_factory=employment_read_service_factory
                or self.employment_read_service,
                write_service_factory=employment_write_service_factory
                or self.employment_write_service,
                query_service_factory=employment_query_service_factory
                or self.employment_query_service,
                scheduler=EmploymentReleaseScheduler(
                    WorkerService(
                        self.employment_worker_service, profile=EMPLOYMENT_PROFILE
                    ),
                    employment_schedule_path,
                    clock=clock,
                    history_start=persisted_history_start(
                        employment_schedule_path, baseline
                    ),
                    auto_mode=True,
                    **scheduler_options,
                ),
                job_directory=employment_job_directory,
                allow_collect=employment_allow_collect,
                query_allowed=employment_access.metadata_permission == "allowed"
                and employment_access.read_permission == "allowed",
                max_collect_months=max_collect_months,
                clock=clock,
            )
            self.packages.timeseries_hosts["employment"] = self.employment_timeseries

        if retail_enabled:
            from market_data_foundation.web.retail_timeseries_host import (
                RetailContinuousHost,
            )

            if retail_job_directory is None or retail_artifacts_path is None:
                raise ValueError("retail_explicit_paths_required")
            paths = [Path(retail_job_directory), Path(retail_artifacts_path)]
            prior = [
                Path(p)
                for p in (
                    job_directory,
                    schedule_path,
                    ppi_job_directory,
                    ppi_schedule_path,
                    pce_job_directory,
                    pce_schedule_path,
                    employment_job_directory,
                    employment_schedule_path,
                )
                if p is not None
            ]
            if (
                any(not p.is_absolute() or ".." in p.parts for p in paths)
                or "artifacts" not in paths[1].parts
            ):
                raise ValueError("retail_independent_artifacts_paths_required")
            resolved = [p.resolve() for p in paths]
            if any(
                a == b or a in b.parents or b in a.parents
                for a, b in [
                    (resolved[0], resolved[1]),
                    *((a, b.resolve()) for a in resolved for b in prior),
                ]
            ):
                raise ValueError("retail_independent_paths_required")
            from market_data_foundation.historical.retail_release_scheduler import (
                calendar_fetcher,
            )

            retail_schedule_path = Path(
                retail_schedule_path
                or Path(retail_job_directory).parent / "retail-schedule.json"
            )
            retail_request_control_path = Path(
                retail_request_control_path
                or Path(retail_job_directory).parent
                / "retail-census-request-control.json"
            )
            new_files = [
                retail_schedule_path,
                retail_request_control_path,
                retail_schedule_path.with_name("retail-strategy.json"),
            ]
            isolated = (
                resolved
                + [p.resolve() for p in prior]
                + [self.request_control.state_path.resolve()]
            )
            isolated += [
                Path(p).with_name(name).resolve()
                for p, name in (
                    (schedule_path, "strategy.json"),
                    (ppi_schedule_path, "ppi-strategy.json"),
                    (pce_schedule_path, "pce-strategy.json"),
                    (employment_schedule_path, "employment-strategy.json"),
                )
                if p is not None
            ]
            if hasattr(self, "bea_request_control"):
                isolated.append(self.bea_request_control.state_path.resolve())
            if (
                any(not p.is_absolute() or ".." in p.parts for p in new_files)
                or len({p.resolve() for p in new_files}) != len(new_files)
                or any(
                    a.resolve() == b or b in a.resolve().parents
                    for a in new_files
                    for b in isolated
                )
            ):
                raise ValueError("retail_independent_control_paths_required")
            self.retail_request_control = CpiRequestControl(
                retail_request_control_path, clock=clock
            )
            self.retail_timeseries = RetailContinuousHost(
                packages=self.packages,
                read_service_factory=retail_read_service_factory
                or self.retail_read_service,
                write_service_factory=(
                    retail_write_service_factory or self.retail_write_service
                )
                if retail_allow_collect
                else None,
                query_service_factory=(
                    retail_query_service_factory or self.retail_query_service
                )
                if retail_allow_source
                else None,
                schedule_path=retail_schedule_path,
                history_calendar_fetcher=(
                    calendar_fetcher(self.retail_request_control)
                    if retail_calendar_fetcher is None
                    else None
                ),
                calendar_fetcher=retail_calendar_fetcher
                or calendar_fetcher(self.retail_request_control),
                job_directory=retail_job_directory,
                clock=clock,
                query_allowed=retail_access.metadata_permission == "allowed"
                and retail_access.read_permission == "allowed",
                allow_collect=retail_allow_collect,
                allow_source=retail_allow_source,
            )
            self.packages.timeseries_hosts["retail"] = self.retail_timeseries

        from market_data_foundation.web.gdp_runtime import bind_gdp

        paths = [
            schedule_path,
            job_directory,
            ppi_schedule_path,
            ppi_job_directory,
            pce_schedule_path,
            pce_job_directory,
            employment_schedule_path,
            employment_job_directory,
            retail_schedule_path,
            retail_job_directory,
            consumption_schedule_path,
            consumption_job_directory,
        ]
        paths += [
            Path(p).with_name(name)
            for p, name in (
                (schedule_path, "strategy.json"),
                (ppi_schedule_path, "ppi-strategy.json"),
                (pce_schedule_path, "pce-strategy.json"),
                (employment_schedule_path, "employment-strategy.json"),
                (retail_schedule_path, "retail-strategy.json"),
                (consumption_schedule_path, "consumption-strategy.json"),
            )
            if p is not None
        ]
        bind_gdp(self, gdp_options, occupied_paths=paths)
        from market_data_foundation.web.claims_runtime import bind_claims

        if gdp_options is not None:
            paths += [
                gdp_options.schedule_path,
                gdp_options.job_directory,
                gdp_options.schedule_path.with_name("gdp-strategy.json"),
            ]
        bind_claims(self, claims_options, occupied_paths=paths)
        from market_data_foundation.web.jolts_runtime import bind_jolts

        if claims_options is not None:
            paths += [
                claims_options.schedule_path,
                claims_options.job_directory,
                claims_options.schedule_path.with_name("claims-strategy.json"),
                claims_options.artifacts_path,
                claims_options.request_control_path,
            ]
        bind_jolts(self, jolts_options, occupied_paths=paths)
        from market_data_foundation.web.m3_runtime import bind_m3

        if m3_query_host is not None and m3_options is not None:
            raise ValueError("m3_host_binding_conflict")
        bind_m3(self, m3_options, occupied_paths=paths)
        from market_data_foundation.web.source_verification import bind_source_verifier

        bind_source_verifier(self, claims_options)

    def retail_read_service(self):
        return self.retail_service()

    def retail_query_service(self, *, credential_loader):
        return self.retail_service(credential_loader=credential_loader)

    def retail_write_service(self, *, credential_loader):
        return self.retail_service(write=True, credential_loader=credential_loader)

    def retail_service(self, *, write=False, credential_loader=None):
        from market_data_foundation.historical.census_retail_timeseries_source import (
            CensusRetailRangeSource,
        )
        from market_data_foundation.historical.retail_timeseries import (
            RetailTimeSeriesService,
        )
        from market_data_foundation.historical.retail_timeseries_store import (
            FileRetailBatchArchive,
            PostgresRetailStore,
        )
        from market_data_foundation.web.retail_timeseries_host import RETAIL_SCHEMA

        if (
            load_pg_config(self.settings.config_directory / "runtime.toml")
            != self.profile
        ):
            raise WebError("postgres_profile_changed", 503)
        source = None
        if credential_loader is not None:
            from market_data_foundation.historical.census_retail_live import (
                ExactCensusTransport,
            )
            from market_data_foundation.historical.retail_release_scheduler import (
                CensusControlledTransport,
            )

            source = CensusRetailRangeSource(
                transport=CensusControlledTransport(
                    ExactCensusTransport(), self.retail_request_control
                ),
                enabled=True,
                credential=credential_loader(),
                clock=self.clock,
            )
        if write:
            password = self._secret("postgres", "password")
            if password is None:
                raise WebError("postgres_credential_missing", 503)
            connection = self.connector(
                **self.profile.connection_kwargs(),
                password=password,
                autocommit=True,
                connect_timeout=5,
                options="-c statement_timeout=10000",
            )
        else:
            connection = self.connect(
                **self.profile.connection_kwargs(),
                autocommit=True,
                connect_timeout=5,
                options="-c statement_timeout=3000",
            )
        try:
            archive = (
                FileRetailBatchArchive(self.retail_artifacts_path) if write else None
            )
            return RetailTimeSeriesService(
                PostgresRetailStore(
                    connection, archive, schema=RETAIL_SCHEMA, clock=self.clock
                ),
                source,
                allow_source=source is not None,
                clock=self.clock,
            )
        except BaseException:
            connection.close()
            raise

    def load_legacy_key(self, environment_id, package_id, source_id):
        if (
            source_id == "Census"
            and environment_id == self.settings.environment_id
            and package_id == "macro"
        ):
            return self._secret("census", "api_key")
        return super().load_legacy_key(environment_id, package_id, source_id)

    def employment_read_service(self):
        return self.read_service(profile=EMPLOYMENT_PROFILE)

    def employment_query_service(self, *, credential_loader):
        return self.query_service(
            credential_loader=credential_loader, profile=EMPLOYMENT_PROFILE
        )

    def employment_write_service(self, *, credential_loader):
        return self.write_service(
            credential_loader=credential_loader, profile=EMPLOYMENT_PROFILE
        )

    def employment_worker_service(self):
        return self._worker_write_service(self.employment_timeseries)

    def pce_worker_service(self):
        return self._worker_write_service(self.pce_timeseries)

    def credential_states(self, environment_id, package_id, record):
        sources = self.packages.catalog.credential_sources(package_id)
        return self.scoped_credential_states(
            environment_id, package_id, record, source_ids=sources
        )

    def scoped_credential_states(
        self, environment_id, package_id, record, *, source_ids
    ):
        states = []
        for source in sorted(source_ids):
            value = "unknown"
            if source in {"BEA", "BLS", "Census", "FRED"}:
                try:
                    value = (
                        "configured"
                        if self.load_legacy_key(environment_id, package_id, source)
                        is not None
                        else "missing"
                    )
                except PackageError:
                    pass
            states.append(CredentialState(source_id=source, credential_state=value))
        return states

    def consumption_read_service(self):
        return self.read_service(profile=CONSUMPTION_PROFILE)

    def consumption_query_service(self, *, credential_loader):
        service = self.consumption_read_service()
        try:
            service.source = build_source(
                credential_loader=credential_loader,
                profile=CONSUMPTION_PROFILE,
                request_control=self.bea_request_control,
                max_transport_attempts=1,
            )
            return service
        except BaseException:
            service.close()
            raise

    def consumption_write_service(self, *, credential_loader):
        config = self.settings.config_directory
        if load_pg_config(config / "runtime.toml") != self.profile:
            raise WebError("postgres_profile_changed", 503)
        return build_service(
            runtime_path=config / "runtime.toml",
            secret_path=config / "secret.toml",
            credential_loader=credential_loader,
            profile=CONSUMPTION_PROFILE,
            request_control=self.bea_request_control,
            max_transport_attempts=1,
        )

    def consumption_worker_service(self):
        return self._worker_write_service(self.consumption_timeseries)

    def pce_read_service(self):
        return self.read_service(profile=PCE_PROFILE)

    def pce_query_service(self, *, credential_loader):
        service = self.pce_read_service()
        try:
            service.source = build_source(
                credential_loader=credential_loader,
                max_transport_attempts=1,
                profile=PCE_PROFILE,
                request_control=self.bea_request_control,
            )
            return service
        except BaseException:
            service.close()
            raise

    def pce_write_service(self, *, credential_loader):
        config = self.settings.config_directory
        if load_pg_config(config / "runtime.toml") != self.profile:
            raise WebError("postgres_profile_changed", 503)
        return build_service(
            runtime_path=config / "runtime.toml",
            secret_path=config / "secret.toml",
            registered=True,
            credential_loader=credential_loader,
            max_transport_attempts=1,
            profile=PCE_PROFILE,
            request_control=self.bea_request_control,
        )

    def _worker_write_service(self, host):
        capabilities = host.capabilities(host.source())
        if not capabilities["collect"]:
            # This is a local admission decision, before a service is opened or
            # any provider/write operation is invoked. Do not lose this known
            # zero at the WorkerService -> scheduler exception boundary.
            error = WebError(capabilities["reason"], 403)
            error.provider_attempts = 0
            error.operation_phase = "admission"
            raise error
        return host.write_factory(credential_loader=host.effective_credential)

    def worker_service(self):
        return self._worker_write_service(self.timeseries)

    def ppi_worker_service(self):
        return self._worker_write_service(self.ppi_timeseries)

    def ppi_query_service(self, *, credential_loader):
        return self.query_service(
            credential_loader=credential_loader, profile=PPI_PROFILE
        )

    def ppi_write_service(self, *, credential_loader):
        return self.write_service(
            credential_loader=credential_loader, profile=PPI_PROFILE
        )

    def ppi_read_service(self):
        return self.read_service(profile=PPI_PROFILE)

    def query_service(self, *, credential_loader, profile=CPI_PROFILE):
        service = (
            self.read_service()
            if profile is CPI_PROFILE
            else self.read_service(profile=profile)
        )
        try:
            service.source = build_source(
                credential_loader=credential_loader,
                request_control=self.request_control,
                max_transport_attempts=1,
                profile=profile,
            )
            return service
        except BaseException:
            service.close()
            raise

    def write_service(self, *, credential_loader, profile=CPI_PROFILE):
        config = self.settings.config_directory
        if load_pg_config(config / "runtime.toml") != self.profile:
            raise WebError("postgres_profile_changed", 503)
        # Same core factory/configuration as CLI, but BLS authentication is
        # exclusively the effective PackageHost key. A replacement reference
        # takes precedence over legacy secret.toml and failure never falls back.
        return build_service(
            runtime_path=config / "runtime.toml",
            secret_path=config / "secret.toml",
            registered=True,
            credential_loader=credential_loader,
            request_control=self.request_control,
            max_transport_attempts=1,
            profile=profile,
        )

    def read_service(self, *, profile=CPI_PROFILE):
        # Dedicated connection with server-enforced session READ ONLY. Never call
        # build_service: GET does not require Garage/BLS credentials or clients.
        if self.profile is None:
            raise WebError("postgres_unbound", 503)
        connection = self.connect(
            **self.profile.connection_kwargs(),
            autocommit=True,
            connect_timeout=5,
            options="-c statement_timeout=3000",
        )
        try:
            connection.execute("SET TIME ZONE 'UTC'")
            return CpiTimeSeriesService(
                PostgresTimeSeriesStore(connection, None, profile=profile),
                LocalOnlySource(),
                profile=profile,
            )
        except BaseException:
            connection.close()
            raise

    def _history(self, capability, definition, at):
        if capability == "financial_daily":
            options = getattr(self, "financial_options", None)
            holding = "unknown"
            if options and options.allow_read:
                connection = None
                try:
                    from market_data_foundation.historical import financial_daily_store

                    schema = financial_daily_store.SCHEMA

                    connection = self.connect(
                        **self.profile.connection_kwargs(),
                        autocommit=True,
                        connect_timeout=5,
                        options="-c statement_timeout=3000",
                    )
                    row = connection.execute(
                        f"SELECT EXISTS(SELECT 1 FROM {schema}.revisions "
                        "WHERE available_at IS NOT NULL AND available_at <= %s)",
                        (at,),
                    ).fetchone()
                    holding = "present" if row[0] else "absent"
                except Exception:
                    pass
                finally:
                    if connection:
                        connection.close()
            return HistoryEvidence(
                manual_registered=bool(options and options.allow_read),
                definition_ref=definition,
                holding=holding,
                metadata_view_permission="allowed"
                if options and options.allow_read
                else "unknown",
                read_permission="allowed"
                if options and options.allow_read
                else "unknown",
                publication_readable=True if holding == "present" else None,
            )
        if capability not in {
            "cpi",
            "ppi",
            "pce",
            "employment",
            "retail",
            "consumption",
            "gdp",
            "claims",
            "jolts",
        } or (capability == "pce" and self.pce_timeseries is None):
            return super()._history(capability, definition, at)
        access = self.accesses[capability]
        host = {
            "cpi": self.timeseries,
            "ppi": self.ppi_timeseries,
            "pce": self.pce_timeseries,
            "employment": self.employment_timeseries,
            "retail": self.retail_timeseries,
            "consumption": self.consumption_timeseries,
            "gdp": self.gdp_timeseries,
            "claims": self.claims_timeseries,
            "jolts": self.jolts_timeseries,
        }[capability]
        holding = "unknown"
        if access.metadata_permission == "allowed" and host is not None:
            try:
                with host.service() as service:
                    holding = (
                        "present" if service.status()["observation_count"] else "absent"
                    )
            except Exception:
                pass
        if capability == "pce" and holding != "present":
            legacy = super()._history(capability, definition, at)
            if legacy.holding == "present":
                return legacy
        return HistoryEvidence(
            definition_ref=definition,
            holding=holding,
            metadata_view_permission=access.metadata_permission,
            read_permission=access.read_permission,
        )

    def history(self, environment_id, package_id, record):
        result = super().history(environment_id, package_id, record)
        if package_id == "tdx":
            evidence = {}
            index_roster = getattr(self, "index_roster_read_session", None)
            index_kline = getattr(self, "index_kline_read_session", None)
            fund_roster = getattr(self, "fund_roster_read_session", None)
            etf_kline = getattr(self, "etf_kline_read_session", None)
            board_roster = getattr(self, "board_roster_read_session", None)
            board_kline = getattr(self, "board_kline_read_session", None)
            tdx_runtime = getattr(self, "tdx_runtime", None)
            for cap in self.packages.catalog.package("tdx").capabilities:
                if cap.capability_id == ashare_calendar.CAPABILITY_ID and getattr(
                    self, "calendar_read_bound", False
                ):
                    evidence[cap.definition_ref.identity] = HistoryEvidence(
                        manual_registered=True,
                        definition_ref=cap.definition_ref,
                        holding="unknown",
                        metadata_view_permission="allowed",
                        read_permission="allowed",
                    )
                    continue
                session = {
                    INDEX_ROSTER_CAPABILITY: index_roster,
                    index_kline_contract.CAPABILITY_ID: index_kline,
                    fund_roster_contract.CAPABILITY_ID: fund_roster,
                    etf_kline_contract.CAPABILITY_ID: etf_kline,
                    tdx_board_roster_contract.CAPABILITY_ID: board_roster,
                    tdx_board_kline_contract.CAPABILITY_ID: board_kline,
                }.get(cap.capability_id)
                if session:
                    holding = "unknown"
                    try:
                        with session() as reader:
                            if cap.capability_id == fund_roster_contract.CAPABILITY_ID:
                                present = reader.filters()["version"] is not None
                            elif cap.capability_id == INDEX_ROSTER_CAPABILITY:
                                present = (
                                    reader.select(
                                        self.clock(), None, projection="summary"
                                    )
                                    is not None
                                )
                            else:
                                present = reader.has_data()
                        holding = "present" if present else "absent"
                    except Exception:
                        pass
                    evidence[cap.definition_ref.identity] = HistoryEvidence(
                        manual_registered=True,
                        definition_ref=cap.definition_ref,
                        holding=holding,
                        metadata_view_permission="allowed",
                        read_permission="allowed",
                        publication_readable=None
                        if holding == "unknown"
                        else holding == "present",
                    )
                    continue
                if not tdx_runtime or cap.capability_id not in {
                    "daily_native",
                    "stock_roster",
                }:
                    continue
                holding = "unknown"
                try:
                    present = (
                        self.tdx_runtime.store.universe(as_of=self.clock()) is not None
                        if cap.capability_id == "stock_roster"
                        else self.tdx_runtime.store.has_data(as_of=self.clock())
                    )
                    holding = "present" if present else "absent"
                except Exception:
                    pass
                evidence[cap.definition_ref.identity] = HistoryEvidence(
                    manual_registered=True,
                    definition_ref=cap.definition_ref,
                    holding=holding,
                    metadata_view_permission="allowed",
                    read_permission="allowed",
                    publication_readable=holding == "present",
                )
            return result.model_copy(
                update={
                    "history": [
                        evidence.get(h.definition_ref.identity, h)
                        for h in result.history
                    ]
                }
            )
        if package_id != "macro":
            return result
        capabilities = {
            (c.definition_ref.identity, c.definition_ref.revision): c
            for c in self.packages.catalog.package("macro").capabilities
            if c.capability_id
            in {
                "ppi",
                "employment",
                "retail",
                "consumption",
                "gdp",
                "claims",
                "jolts",
                "financial_daily",
            }
        }
        return result.model_copy(
            update={
                "history": [
                    self._history(
                        capabilities[
                            (e.definition_ref.identity, e.definition_ref.revision)
                        ].capability_id,
                        e.definition_ref,
                        self.clock(),
                    )
                    if (e.definition_ref.identity, e.definition_ref.revision)
                    in capabilities
                    else e
                    for e in result.history
                ]
            }
        )


def create_timeseries_preview(
    settings,
    *,
    enabled=False,
    ui_directory=None,
    worker_control=None,
    financial_options=None,
    tdx_runtime=None,
    release_read_profile=None,
    tdx_stock_local_read=False,
    index_roster_read_session=None,
    index_kline_read_session=None,
    fund_roster_read_session=None,
    etf_kline_read_session=None,
    etf_weekly_readthrough=None,
    board_roster_read_session=None,
    board_identity_directory=None,
    board_kline_read_session=None,
    board_statistics_read_session=None,
    stock_weekly_read_session=None,
    stock_weekly_projection_active_from=None,
    calendar_read_host=None,
    calendar_write_binding=None,
    archive_index_session=None,
    archive_stock_jobs=None,
    tdx_execution_read_session=None,
    tdx_workbench_read_session=None,
    tdx_execution_schema=None,
    tdx_workbench_schema=None,
    tdx_etf_list_isolated=False,
    tdx_etf_list_writer=None,
    dev_origin=CANDIDATE_ORIGIN,
    allow_unified_dev_macro_operations=False,
    **options,
):
    if enabled is not True:
        raise ValueError("cpi_timeseries_web_opt_in_required")
    from market_data_foundation.canonical.model import require
    from market_data_foundation.web.pce_dev_host import (
        FULL_WORKBENCH_READ_ORIGIN,
        UNIFIED_DEV_ORIGIN,
        isolated_etf_list_origin,
    )

    if settings.cpi_identity is None and release_read_profile is None:
        raise ValueError("readonly_pg_binding_required")
    if release_read_profile is not None:
        from market_data_foundation.web.release_profile import ReleaseReadProfile

        require(
            isinstance(release_read_profile, ReleaseReadProfile)
            and dev_origin == release_read_profile.origin
            and not tdx_etf_list_isolated,
            "release_read_profile_binding",
        )
    full_workbench_read_only = (
        release_read_profile is not None or dev_origin == FULL_WORKBENCH_READ_ORIGIN
    )
    if tdx_etf_list_isolated or tdx_etf_list_writer is not None:
        require(
            tdx_etf_list_isolated is True and isolated_etf_list_origin(dev_origin),
            "tdx_etf_list_write_requires_isolated_listener",
        )
        if tdx_etf_list_writer is not None:
            from market_data_foundation.web.tdx_etf_list_api import (
                PATHS as ETF_LIST_WRITE_PATHS,
            )
            from market_data_foundation.web.tdx_etf_list_api import (
                admitted_etf_list_write,
                etf_list_write_router,
            )
            from market_data_foundation.web.tdx_etf_list_write import EtfListWriter

            require(
                isinstance(tdx_etf_list_writer, EtfListWriter),
                "tdx_etf_list_writer_required",
            )
            require(
                fund_roster_read_session is None, "tdx_etf_list_read_binding_conflict"
            )
            fund_roster_read_session = tdx_etf_list_writer.fund_reader
    if type(tdx_stock_local_read) is not bool or (
        tdx_stock_local_read and not full_workbench_read_only
    ):
        raise ValueError("tdx_stock_local_read_requires_18768")
    if (full_workbench_read_only or tdx_etf_list_isolated) and (
        settings.package_config_save
        or tdx_runtime is not None
        or calendar_write_binding is not None
        or etf_weekly_readthrough is not None
        or worker_control is not None
        or any(
            options.get(name)
            for name in (
                "allow_collect",
                "ppi_allow_collect",
                "pce_allow_collect",
                "employment_allow_collect",
                "consumption_allow_collect",
                "retail_allow_collect",
                "retail_allow_source",
                "m3_query_host",
            )
        )
        or any(
            getattr(spec, permission, False)
            for spec in (
                financial_options,
                options.get("gdp_options"),
                options.get("claims_options"),
                options.get("jolts_options"),
                options.get("m3_options"),
            )
            for permission in ("allow_collect", "allow_source", "allow_strategy")
        )
    ):
        raise ValueError(
            "full_workbench_read_only_options"
            if full_workbench_read_only
            else "tdx_etf_list_isolated_options"
        )

    if calendar_write_binding is not None:
        from market_data_foundation.web.ashare_calendar_write import (
            CalendarWriteBinding,
        )

        if not isinstance(calendar_write_binding, CalendarWriteBinding):
            raise ValueError("calendar_write_binding_required")
        if calendar_read_host is not None:
            raise ValueError("calendar_bindings_conflict")

    if type(allow_unified_dev_macro_operations) is not bool or (
        allow_unified_dev_macro_operations and dev_origin != UNIFIED_DEV_ORIGIN
    ):
        raise ValueError("unified_dev_macro_operations_require_18766")
    runtime = TimeSeriesRuntime(settings, **options)
    if tdx_stock_local_read:
        from market_data_foundation.storage.tdx_p0 import PgStore
        from market_data_foundation.web.tdx_daily_api import LocalDailyRuntime

        tdx_runtime = LocalDailyRuntime(
            PgStore(
                partial(
                    runtime.connect,
                    **runtime.profile.connection_kwargs(),
                    autocommit=True,
                    connect_timeout=5,
                    options="-c statement_timeout=3000",
                )
            )
        )
    if full_workbench_read_only or (
        tdx_runtime is not None and dev_origin == UNIFIED_DEV_ORIGIN
    ):
        from market_data_foundation.web.native_package_store import NativePackageStore

        runtime.packages.store = NativePackageStore(
            settings.package_store_directory, runtime.packages.catalog
        )
    runtime.tdx_runtime = tdx_runtime
    runtime.index_roster_read_session = index_roster_read_session
    runtime.index_kline_read_session = index_kline_read_session
    runtime.fund_roster_read_session = fund_roster_read_session
    runtime.etf_kline_read_session = etf_kline_read_session
    runtime.board_roster_read_session = board_roster_read_session
    runtime.board_kline_read_session = board_kline_read_session
    runtime.packages.tdx_runtime = tdx_runtime
    runtime.calendar_read_bound = calendar_write_binding is not None or (
        calendar_read_host is not None and calendar_read_host.calendar_scope is not None
    )
    runtime.packages.calendar_write_bound = calendar_write_binding is not None
    runtime.packages.tdx_etf_list_write_bound = tdx_etf_list_writer is not None
    runtime.financial_options = financial_options
    runtime.packages.financial_options = financial_options
    # No legacy CPI scope is installed. Its old endpoint remains unconfigured;
    # new data never traverses the old canonical schema or publication model.
    app = create_app(package_host=runtime.packages)
    app.state.mdf_dev_read_origin = dev_origin
    app.state.mdf_release_read_profile = release_read_profile
    app.state.mdf_etf_list_isolated = tdx_etf_list_isolated
    app.state.tdx_etf_list_writer = tdx_etf_list_writer
    app.state.mdf_unified_dev_macro_operations = allow_unified_dev_macro_operations
    add_read_routes(app, runtime.scopes["pce"], runtime.clock, write_eligible=False)

    def prune(application):
        router = getattr(application, "router", None)
        if router is None:
            return
        router.routes[:] = [
            r
            for r in router.routes
            if getattr(r, "methods", None) is None
            or r.methods <= {"GET", "HEAD"}
            or (
                settings.package_config_save
                and (
                    (r.methods == {"PUT"} and r.path == "/api/r5/packages/{package_id}")
                    or (
                        r.methods == {"POST"}
                        and r.path
                        == "/api/r5/packages/{package_id}/sources/{source_id}/verify"
                    )
                )
            )
        ]
        for route in router.routes:
            prune(getattr(route, "app", None))

    prune(app)
    app.include_router(timeseries_router(runtime.timeseries))
    app.include_router(timeseries_router(runtime.ppi_timeseries, profile=PPI_PROFILE))
    app.include_router(timeseries_router(runtime.pce_timeseries, profile=PCE_PROFILE))
    app.include_router(
        timeseries_router(runtime.consumption_timeseries, profile=CONSUMPTION_PROFILE)
    )
    app.include_router(
        timeseries_router(runtime.employment_timeseries, profile=EMPLOYMENT_PROFILE)
    )
    from market_data_foundation.web.retail_timeseries import admitted_retail_job
    from market_data_foundation.web.retail_timeseries import (
        timeseries_router as retail_router,
    )

    app.include_router(
        retail_router(
            runtime.retail_timeseries,
            authorize=lambda request: admitted(request, origin=CANDIDATE_ORIGIN),
        )
    )
    from market_data_foundation.web.gdp_api import timeseries_router as gdp_router

    app.include_router(gdp_router(runtime.gdp_timeseries))
    from market_data_foundation.web.m3_query_api import (
        timeseries_router as m3_query_router,
    )

    app.include_router(m3_query_router(runtime.m3_query_host))
    from market_data_foundation.web.claims_api import timeseries_router as claims_router

    app.include_router(claims_router(runtime.claims_timeseries))
    app.include_router(
        timeseries_router(runtime.jolts_timeseries, profile=JOLTS_PROFILE)
    )
    from market_data_foundation.web.worker_control import (
        admitted_worker,
        install_worker_control,
    )

    install_worker_control(app, runtime, worker_control)
    from market_data_foundation.web.financial_daily_api import financial_router

    app.include_router(financial_router(financial_options))
    from market_data_foundation.web.tdx_daily_api import admitted_tdx_write, tdx_router
    from market_data_foundation.web.tdx_stock_weekly_api import (
        PREFIX as STOCK_WEEKLY_PREFIX,
    )
    from market_data_foundation.web.tdx_stock_weekly_api import (
        daily_weekly_store,
        stock_weekly_router,
    )

    stock_weekly_materialized = None
    if (daily_store := daily_weekly_store(tdx_runtime)) is not None:
        from market_data_foundation.storage.tdx_stock_weekly_derived import (
            StockWeeklyProjector,
        )

        stock_weekly_materialized = StockWeeklyProjector(daily_store).read

    app.include_router(
        tdx_router(
            tdx_runtime,
            archive_stock_jobs=archive_stock_jobs,
            stock_weekly_read_session=stock_weekly_read_session,
            stock_weekly_materialized=stock_weekly_materialized,
            stock_weekly_projection_active_from=stock_weekly_projection_active_from,
            readonly_profile=full_workbench_read_only,
        )
    )
    app.include_router(
        stock_weekly_router(
            read_session=stock_weekly_read_session, daily_runtime=tdx_runtime
        )
    )
    from market_data_foundation.web.tdx_roster_api import roster_router

    app.include_router(
        roster_router(
            tdx_runtime,
            readonly_profile=full_workbench_read_only,
            fund_roster_read_session=fund_roster_read_session,
            index_roster_read_session=index_roster_read_session,
        )
    )
    from market_data_foundation.web.tdx_index_catalog_api import catalog_router
    from market_data_foundation.web.tdx_workbench_reads import register_workbench_reads

    strategy_path = register_workbench_reads(
        app,
        runtime=runtime,
        execution_schema=tdx_execution_schema,
        workbench_schema=tdx_workbench_schema,
        execution_session=tdx_execution_read_session,
        archive_index_session=archive_index_session,
        index_roster_read_session=index_roster_read_session,
        workbench_session=tdx_workbench_read_session,
        calendar_host=calendar_read_host,
        etf_list=tdx_etf_list_writer,
    )
    if tdx_etf_list_writer is not None:
        app.include_router(
            etf_list_write_router(tdx_etf_list_writer, origin=dev_origin)
        )
    app.include_router(
        catalog_router(
            read_session=index_roster_read_session, strategy_path=strategy_path
        )
    )

    from market_data_foundation.web.fund_roster_api import fund_roster_router

    app.include_router(
        fund_roster_router(
            read_session=fund_roster_read_session,
            strategy_path=strategy_path,
            collection_status=tdx_etf_list_writer.status
            if tdx_etf_list_writer is not None
            else None,
        )
    )
    from market_data_foundation.web.tdx_index_kline_api import kline_router

    app.include_router(kline_router(read_session=index_kline_read_session))
    from market_data_foundation.web.tdx_etf_kline_api import etf_kline_router

    app.include_router(
        etf_kline_router(
            read_session=etf_kline_read_session,
            weekly_readthrough=etf_weekly_readthrough,
            strategy_path=strategy_path,
        )
    )
    from market_data_foundation.web.tdx_board_roster_api import board_roster_router

    app.include_router(
        board_roster_router(
            read_session=board_roster_read_session,
            identity_directory=board_identity_directory,
        )
    )
    from market_data_foundation.web.tdx_board_kline_api import board_kline_router

    app.include_router(board_kline_router(read_session=board_kline_read_session))
    from market_data_foundation.web.tdx_board_statistics_api import (
        board_statistics_router,
    )

    app.include_router(
        board_statistics_router(read_session=board_statistics_read_session)
    )
    from market_data_foundation.historical.ashare_calendar import (
        PREFIX as CALENDAR_PREFIX,
    )
    from market_data_foundation.web.ashare_calendar_api import (
        admitted_calendar,
        calendar_router,
    )

    app.include_router(
        calendar_router(calendar_read_host, write_binding=calendar_write_binding)
    )
    app.state.tdx_runtime = tdx_runtime
    app.state.calendar_write_binding = calendar_write_binding
    app.state.timeseries_runtime = runtime
    if full_workbench_read_only or tdx_etf_list_isolated:
        app.router.routes[:] = [
            route
            for route in app.router.routes
            if getattr(route, "methods", None) is None
            or route.methods <= {"GET", "HEAD"}
            or (
                tdx_etf_list_writer is not None
                and route.methods == {"POST"}
                and route.path in ETF_LIST_WRITE_PATHS
            )
        ]

    @app.middleware("http")
    async def boundary(request, call_next):
        if tdx_etf_list_isolated and request.method not in {"GET", "HEAD"}:
            if tdx_etf_list_writer is not None and admitted_etf_list_write(
                request, origin=dev_origin
            ):
                return await call_next(request)
            return JSONResponse(
                dict(status="NOT_AVAILABLE", classification="method_not_allowed"),
                405,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        if full_workbench_read_only and not admitted(request, origin=dev_origin):
            read_method = request.method in {"GET", "HEAD"}
            return JSONResponse(
                {
                    "status": "NOT_AVAILABLE",
                    "classification": "operator_not_authorized"
                    if read_method
                    else "method_not_allowed",
                },
                403 if read_method else 405,
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        path = request.scope["path"]
        calendar_request = calendar_write_binding is not None and (
            path == CALENDAR_PREFIX or path.startswith(CALENDAR_PREFIX + "/")
        )
        calendar_authorized = calendar_request and admitted_calendar(
            request, origin=calendar_write_binding.origin
        )
        config_put = settings.package_config_save and (
            admitted_package_save(request) or admitted_package_verify(request)
        )
        prefixes = (
            *PREFIXES,
            "/api/r5/pce/timeseries",
            "/api/r5/retail/timeseries",
            "/api/r5/gdp/timeseries",
            "/api/r5/claims/timeseries",
            "/api/r5/jolts/timeseries",
            "/api/r5/m3/timeseries",
            "/api/r5/financial/timeseries",
            "/api/r5/tdx/daily",
        )
        job_post = admitted_worker(request) or any(
            admitted_job(request, prefix=prefix) for prefix in prefixes
        )
        from market_data_foundation.web.financial_daily_api import (
            admitted_financial_job,
        )

        job_post = (
            job_post
            or (request.method == "POST" and calendar_authorized)
            or admitted_financial_job(request)
            or (
                tdx_runtime is not None
                and admitted_tdx_write(request, origin=tdx_runtime.options.origin)
            )
        )
        if request.url.path == "/api/r5/m3/timeseries/jobs/resume":
            job_post = admitted_job(
                Request(dict(request.scope, path="/api/r5/m3/timeseries/jobs")),
                prefix="/api/r5/m3/timeseries",
            )
        if request.url.path == "/api/r5/retail/timeseries/jobs/resume":
            job_post = admitted_retail_job(request)
        strategy_put = (
            request.method == "POST"
            and request.url.path == "/api/r5/retail/timeseries/strategy"
            and admitted_strategy(
                Request(dict(request.scope, method="PUT")),
                prefix="/api/r5/retail/timeseries",
            )
        ) or any(admitted_strategy(request, prefix=prefix) for prefix in prefixes)
        error = None
        if request.method not in {"GET", "HEAD"} and not (
            config_put or job_post or strategy_put
        ):
            error = (405, "method_not_allowed")
        elif not (config_put or job_post or strategy_put) and not (
            calendar_authorized
            if calendar_request
            else admitted(request, origin=dev_origin)
        ):
            error = (403, "operator_not_authorized")
        else:
            capability = (
                "jolts"
                if request.url.path.startswith("/api/r5/jolts/")
                else "claims"
                if request.url.path.startswith("/api/r5/claims/")
                else "gdp"
                if request.url.path.startswith("/api/r5/gdp/")
                else "consumption"
                if request.url.path.startswith("/api/r5/consumption/")
                else "retail"
                if request.url.path.startswith("/api/r5/retail/")
                else "pce"
                if request.url.path.startswith("/api/r5/pce/")
                else "ppi"
                if request.url.path.startswith("/api/r5/ppi/")
                else "cpi"
                if request.url.path.startswith("/api/r5/cpi")
                else (
                    "pce"
                    if request.url.path in {"/api/pce/assets", "/api/pce/read"}
                    else None
                )
            )
            if capability:
                access = runtime.accesses[capability]
                if access.metadata_permission != "allowed":
                    error = (403, "metadata_permission_" + access.metadata_permission)
                elif (
                    request.url.path.endswith(("/read", "/query"))
                    and access.read_permission != "allowed"
                ):
                    error = (403, "read_permission_" + access.read_permission)
            if request.method in {"GET", "HEAD"} and request.url.path.startswith(
                (
                    *prefixes,
                    INDEX_ROSTER_PREFIX,
                    "/api/r5/tdx/live-workbench/",
                    "/api/r5/tdx/index/daily/",
                    fund_roster_contract.PREFIX,
                    index_kline_contract.PREFIX,
                    index_kline_contract.INSTRUMENTS,
                    etf_kline_contract.PREFIX,
                    etf_kline_contract.WEEKLY,
                    STOCK_WEEKLY_PREFIX,
                    tdx_board_roster_contract.PREFIX,
                )
            ):
                if (
                    request.headers.get("content-length", "0") != "0"
                    or "transfer-encoding" in request.headers
                ):
                    error = (400, "get_body_not_supported")
        if error:
            response = JSONResponse(
                {"status": "NOT_AVAILABLE", "classification": error[1]}, error[0]
            )
        else:
            try:
                response = await call_next(request)
            except Exception:
                response = JSONResponse(
                    {
                        "status": "UNKNOWN",
                        "classification": "timeseries_host_unavailable",
                    },
                    503,
                )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    if ui_directory is not None:
        ui = Path(ui_directory)
        app.mount("/assets", StaticFiles(directory=ui / "assets"))
        app.get("/")(lambda: RedirectResponse("/pce"))
        app.get("/pce")(lambda: FileResponse(ui / "index.html"))
        app.get("/mdf-data-hub.png")(lambda: FileResponse(ui / "mdf-data-hub.png"))
    return app
