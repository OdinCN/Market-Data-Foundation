import { formatBeijingTime } from "./beijingTime";
import {
  collectionCanReopen,
  ExecutionDetailShell,
} from "./CollectionLifecycle";
import {
  CpiServiceFailure,
  requestCpiJson,
  uuidValid,
} from "./cpiTimeSeriesApi";
import { executionOrigin } from "./executionOrigin";
import type {
  FamilyProps,
  RuntimeAssetReader,
  RuntimeFamily,
} from "./RuntimeFamily";
import {
  liveTdxStrategyIntent,
  TdxPeriodicData,
  TdxPeriodicRunState,
  TdxPeriodicStrategyControl,
} from "./TdxPeriodicStrategyControl";
import { tdxStateLabel } from "./TdxDailyWorkbench";
import { useVisiblePolling } from "./useVisiblePolling";
import { Fact } from "./WorkflowTable";
import { keyOf } from "./workflowModel";

type Kind =
  | "sector-list"
  | "sector-daily"
  | "index-list"
  | "index-daily"
  | "etf-list"
  | "etf-daily";
type Job = {
  kind?: Kind;
  request_id: string;
  state: string;
  created_at: string;
  started_at?: string;
  finished_at?: string;
  origin?: string;
  strategy_id?: string;
  scheduled_for?: string;
  clock_controlled?: boolean;
  classification?: string;
  provider_requests?: number;
  start?: string;
  end?: string;
};
type Policy = {
  id: string;
  exists: boolean;
  configured_enabled: boolean;
  write_eligible?: boolean;
  capability_enabled?: boolean;
  enabled: boolean | null;
  worker_online: boolean | null;
  calendar_state?: string | null;
  schedule: string;
  next_scheduled_at?: string;
  latest_data_period?: string;
  latest_data_period_basis?: string;
  last_successful_collection_at?: string;
  latest_periodic_execution?: Job | null;
};

export function tdxLivePeriodicRead(
  reader: RuntimeAssetReader,
  kind: Kind,
): RuntimeFamily {
  const { asset, title } = reader;
  const prefix = `/api/r5/tdx/live-workbench/${kind}`;
  const strategyPath = prefix + "/strategy";
  const id = `tdx-live-${kind}`;
  const fields = {
    asset: asset.identity,
    asset_revision: asset.revision,
    operation: null,
  };
  const isPeriodic = (job: Job) =>
    job.origin === "periodic" &&
    job.strategy_id === id &&
    !job.clock_controlled;
  const isJob = (job: Job | undefined, expected: string) =>
    job?.kind === kind && job.request_id === expected && uuidValid(expected);
  const result = (job: Job) => tdxStateLabel[job.state] ?? job.state;

  async function readStrategy(
    transport: FamilyProps["transport"],
    signal: AbortSignal,
  ) {
    const policy = await requestCpiJson<Policy>(
      transport,
      strategyPath,
      { signal },
      60000,
    );
    if (
      policy?.id !== id ||
      policy.exists !== true ||
      typeof policy.configured_enabled !== "boolean" ||
      typeof policy.schedule !== "string"
    )
      throw Error("tdx_live_strategy_unverified");
    return policy;
  }

  function Detail(props: FamilyProps) {
    const { transport, route, generation, execution } = props;
    const jobId = route.fields.get("job");
    const index = execution?.facts as Job | undefined;
    const indexed = jobId && isJob(index, jobId) ? index : undefined;
    const detail = useVisiblePolling(
      async (signal) => {
        const record = await requestCpiJson<Job>(
          transport,
          `${prefix}/jobs/${encodeURIComponent(jobId!)}`,
          { signal },
          60000,
        );
        if (!isJob(record, jobId!)) throw Error("tdx_live_job_unverified");
        return record;
      },
      [transport, generation, jobId],
      uuidValid(jobId),
      undefined,
      !collectionCanReopen(indexed?.state),
    );
    const job = detail.data ?? indexed;
    if (!job) {
      return (
        <p role={detail.failure ? "alert" : "status"}>
          {detail.failure ? "无法核实原执行记录。" : "正在核实原执行记录…"}
        </p>
      );
    }
    return (
      <ExecutionDetailShell
        assetKey={keyOf(asset)}
        id={job.request_id}
        asset={title}
        source="TDX"
        trigger={executionOrigin(job.origin)}
        action={title}
        start={job.start}
        end={job.end}
        createdAt={job.created_at}
        startedAt={job.started_at}
        finishedAt={job.finished_at}
        classification={job.classification}
        result={result(job)}
      >
        {detail.failure && <p role="alert">原号独立回读失败。</p>}
        <dl>
          <Fact name="调度交易日">{job.scheduled_for ?? "未记录"}</Fact>
          <Fact name="来源请求">{job.provider_requests ?? "未核实"}</Fact>
          {job.clock_controlled === true && (
            <Fact name="时钟">时钟控制演练</Fact>
          )}
        </dl>
      </ExecutionDetailShell>
    );
  }

  return {
    ...reader,
    collection: null,
    periodicStrategy: { id, path: strategyPath },
    Collection: () => <p>自动采集开关和原执行记录见周期任务。</p>,
    ExecutionDetail: Detail,
    async readExecutions(transport, signal) {
      try {
        const data = await requestCpiJson<{ jobs: Job[] }>(
          transport,
          prefix + "/jobs",
          { signal },
          60000,
        );
        if (
          !Array.isArray(data?.jobs) ||
          data.jobs.some((job) => !isJob(job, job?.request_id))
        )
          throw Error("tdx_live_jobs_unverified");
        return data.jobs.map((job) => ({
          id: job.request_id,
          createdAt: job.created_at,
          title: `${title} · ${executionOrigin(job.origin)}`,
          search: `${title} ${job.request_id} ${result(job)}`,
          start: job.start,
          end: job.end,
          scope: title,
          result: result(job),
          schedule: isPeriodic(job) ? id : undefined,
          facts: job,
        }));
      } catch (error) {
        if (
          error instanceof CpiServiceFailure &&
          (error.status === 404 ||
            error.classification === "tdx_live_read_not_assembled")
        )
          return [];
        throw error;
      }
    },
    async readPeriodic(transport, signal) {
      try {
        return await readStrategy(transport, signal);
      } catch (error) {
        if (
          error instanceof CpiServiceFailure &&
          (error.status === 404 ||
            error.classification === "tdx_live_read_not_assembled")
        )
          return null;
        throw error;
      }
    },
    periodic(data, props, refresh) {
      const policy = data as Policy;
      const enabled =
        policy.enabled === true
          ? "启用"
          : policy.enabled === false
            ? "未启用"
            : "待核实";
      const worker =
        policy.worker_online === true
          ? "在线"
          : policy.worker_online === false
            ? "离线"
            : "待核实";
      const next = !policy.configured_enabled
        ? "已暂停"
        : policy.enabled === true && policy.worker_online === true
          ? formatBeijingTime(policy.next_scheduled_at, "未核实")
          : "尚未核实";
      const job = policy.latest_periodic_execution;
      return {
        row: {
          id,
          search: `${title} ${policy.schedule}`,
          cells: [
            <span className="strategy-target">{title}</span>,
            <span className="strategy-control">
              <TdxPeriodicStrategyControl
                title={title}
                path={strategyPath}
                policy={policy}
                intent={liveTdxStrategyIntent(policy)}
                props={props}
                observe={async (transport, signal) =>
                  liveTdxStrategyIntent(await readStrategy(transport, signal))
                }
                refresh={refresh}
              >
                {(configured) => (
                  <TdxPeriodicRunState
                    configured={configured}
                    effective={policy.enabled}
                    workerOnline={policy.worker_online}
                    calendarState={policy.calendar_state}
                    nextAt={policy.next_scheduled_at}
                  />
                )}
              </TdxPeriodicStrategyControl>
            </span>,
            <TdxPeriodicData
              period={policy.latest_data_period}
              lastSuccess={policy.last_successful_collection_at}
            />,
          ],
        },
        detail: (
          <>
            <dl>
              <Fact name="自动采集意图">
                {policy.configured_enabled ? "已启用" : "已暂停"}
              </Fact>
              <Fact name="策略">{enabled}</Fact>
              <Fact name="执行器">{worker}</Fact>
              <Fact name="调度规则">{policy.schedule}</Fact>
              <Fact name="下次计划">{next}</Fact>
              <Fact name="最新数据期">
                {policy.latest_data_period ?? "待核实"}
              </Fact>
              {policy.latest_data_period_basis && (
                <Fact name="数据期口径">{policy.latest_data_period_basis}</Fact>
              )}
              <Fact name="最近成功采集">
                {formatBeijingTime(
                  policy.last_successful_collection_at,
                  "待核实",
                )}
              </Fact>
            </dl>
            {job && uuidValid(job.request_id) && isPeriodic(job) && (
              <p>
                最近周期执行：{result(job)}{" "}
                <button
                  onClick={() =>
                    props.navigate("collection", {
                      ...fields,
                      tab: "executions",
                      execution_asset: keyOf(asset),
                      execution_schedule: id,
                      schedule: null,
                      job: job.request_id,
                    })
                  }
                >
                  查看原执行 {job.request_id}
                </button>
              </p>
            )}
          </>
        ),
        refresh,
      };
    },
  };
}
