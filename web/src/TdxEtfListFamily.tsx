import { useState } from "react";
import type { Transport } from "./api";
import { formatBeijingTime } from "./beijingTime";
import {
  CollectionBriefs,
  CollectionFormLock,
  ExecutionDetailShell,
  collectionCanReopen,
  collectionRecent,
  useCollectionRecords,
} from "./CollectionLifecycle";
import { requestId } from "./CpiTimeSeriesCollection";
import {
  CpiServiceFailure,
  requestCpiJson,
  uuidValid,
} from "./cpiTimeSeriesApi";
import { CollectionColumns, ExecutionBriefCard } from "./DailyFormControls";
import { executionOrigin } from "./executionOrigin";
import {
  RecordReadErrors,
  recordsWithReadErrors,
  type FamilyProps,
  type RecordReadError,
  type RuntimeFamily,
} from "./RuntimeFamily";
import {
  liveTdxStrategyIntent,
  TdxPeriodicData,
  TdxPeriodicRunState,
  TdxPeriodicStrategyControl,
} from "./TdxPeriodicStrategyControl";
import { TDX_FUND_ROSTER_READER } from "./TdxFundRoster";
import { useCollectionSubmit } from "./useCollectionSubmit";
import { useTdxPendingJob } from "./useTdxPendingJob";
import { useVisiblePolling } from "./useVisiblePolling";
import { Fact, Technical } from "./WorkflowTable";
import { keyOf } from "./workflowModel";

const { asset, title } = TDX_FUND_ROSTER_READER;
const assetKey = keyOf(asset);
const prefix = "/api/r5/tdx/live-workbench/etf-list";
const strategyPath = prefix + "/strategy";
const strategyId = "tdx-live-etf-list";

type Job = {
  kind: "etf-list";
  request_id: string;
  state: string;
  created_at: string;
  started_at?: string;
  finished_at?: string;
  origin?: string;
  strategy_id?: string;
  clock_controlled?: boolean | null;
  scheduled_for?: string;
  provider_requests?: number;
  provider_requests_complete?: boolean;
  classification?: string;
  rows?: number;
  versions?: string[];
  publication_request_id?: string;
  new_versions?: number;
  unchanged?: boolean;
};
type Strategy = {
  id: string;
  exists: boolean;
  enabled: boolean | null;
  configured_enabled: boolean;
  capability_enabled?: boolean;
  worker_online?: boolean;
  calendar_state?: string | null;
  write_eligible?: boolean;
  schedule: string;
  latest_data_period?: string;
  last_successful_collection_at?: string;
  next_scheduled_at?: string;
  latest_periodic_execution?: Pick<
    Job,
    "request_id" | "state" | "origin" | "strategy_id" | "clock_controlled"
  > | null;
};

const get = <T,>(transport: Transport, path: string, signal?: AbortSignal) =>
  requestCpiJson<T>(transport, prefix + path, { signal }, 60000);
const post = <T,>(
  transport: Transport,
  path: string,
  command: object,
  signal?: AbortSignal,
) =>
  requestCpiJson<T>(
    transport,
    prefix + path,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(command),
      signal,
    },
    60000,
  );
const matches = (job: Job, id: string) =>
  job?.kind === "etf-list" && job.request_id === id && uuidValid(id);
async function readJob(transport: Transport, id: string, signal?: AbortSignal) {
  const job = await get<Job>(
    transport,
    "/jobs/" + encodeURIComponent(id),
    signal,
  );
  if (!matches(job, id)) throw Error("etf_list_receipt_unverified");
  return job;
}
async function readJobs(
  transport: Transport,
  signal: AbortSignal,
): Promise<{ jobs: Job[]; read_errors?: RecordReadError[] }> {
  try {
    const data = await get<{ jobs: Job[]; read_errors?: RecordReadError[] }>(
      transport,
      "/jobs",
      signal,
    );
    if (
      !Array.isArray(data.jobs) ||
      data.jobs.some((j) => !matches(j, j?.request_id))
    )
      throw Error("etf_list_jobs_unverified");
    return data;
  } catch (error) {
    if (
      error instanceof CpiServiceFailure &&
      error.classification === "tdx_live_read_not_assembled"
    )
      return { jobs: [] };
    throw error;
  }
}
const jobTitle = (job: Job) => title + " · " + executionOrigin(job.origin);
const states: Record<string, string> = {
  QUEUED: "执行中 · 已受理",
  RUNNING: "执行中",
  UNKNOWN: "待核实",
  COMPLETE: "已完成",
  FAILED: "失败",
};
const result = (job: Job) =>
  [
    states[job.state] ?? job.state,
    job.rows !== undefined && `${job.rows} 行`,
    job.unchanged === true
      ? "发布值未变化"
      : job.new_versions === 1 && "已发布新版本",
    job.provider_requests !== undefined &&
      `来源请求 ${job.provider_requests}${job.provider_requests_complete === false ? "（计数未核实）" : ""}`,
  ]
    .filter(Boolean)
    .join(" · ");

function admissionRejection(error: unknown) {
  if (!(error instanceof CpiServiceFailure)) return null;
  if (
    error.status === 403 &&
    error.classification === "tdx_live_capability_not_enabled"
  )
    return "基金名录采集写入未启用。";
  if (
    error.status === 409 &&
    error.classification === "tdx_live_publication_unresolved"
  )
    return "还有发布结果待核实。";
  return null;
}

function Collection(props: FamilyProps) {
  const { transport, generation } = props;
  const pending = useTdxPendingJob(assetKey);
  const submit = useCollectionSubmit(assetKey);
  const [confirmed, setConfirmed] = useState(false);
  const [storageError, setStorageError] = useState(false);
  const [rejection, setRejection] = useState<string | null>(null);
  const scope = [transport, generation];
  const status = useVisiblePolling(
    (signal) =>
      get<{
        write_eligible: boolean;
        capability_enabled: boolean;
        worker_online: boolean;
      }>(transport, "/status", signal),
    scope,
  );
  const list = useVisiblePolling(
    (signal) => readJobs(transport, signal),
    scope,
  );
  const attempt = submit.attempt?.id === pending.id ? submit.attempt : null;
  const busy = attempt?.state === "submitting";
  const tracked = useVisiblePolling(
    (signal) => readJob(transport, pending.id!, signal),
    [...scope, pending.id],
    !!pending.id && !busy,
  );
  const records = useCollectionRecords([
    ...(attempt?.receipt ? [attempt.receipt as Job] : []),
    ...(list.data?.jobs ?? []),
    ...(tracked.data ? [tracked.data] : []),
  ]);
  const current = records.find((j) => j.request_id === pending.id);
  const locked = !!pending.id || pending.blocked || storageError;
  const writable =
    !status.stale &&
    status.data?.write_eligible === true &&
    status.data.capability_enabled === true &&
    status.data.worker_online === true;

  return (
    <section
      className="ordinary-query cpi-timeseries"
      aria-label={title + "采集"}
    >
      <h3>{title} · 刷新名录</h3>
      <CollectionColumns
        briefs={
          <CollectionBriefs>
            {list.failure && <p role="status">名录执行列表读取失败。</p>}
            <RecordReadErrors errors={list.data?.read_errors} />
            {collectionRecent(records, pending.id).map((job) => (
              <ExecutionBriefCard
                key={job.request_id}
                id={job.request_id}
                title={jobTitle(job)}
                current={job.request_id === pending.id}
                createdAt={job.created_at}
                state={job.state}
                scope={title}
                result={result(job)}
                onSelect={() =>
                  props.navigate("collection", {
                    tab: "executions",
                    asset: asset.identity,
                    asset_revision: asset.revision,
                    job: job.request_id,
                    execution_asset: assetKey,
                    execution_schedule: "all",
                    schedule: null,
                  })
                }
                onReopen={
                  job === current
                    ? () => {
                        if (!pending.id || !collectionCanReopen(job.state))
                          return;
                        try {
                          pending.release(pending.id);
                          submit.reset();
                          setConfirmed(false);
                        } catch {
                          setStorageError(true);
                        }
                      }
                    : undefined
                }
                reopenDisabled={storageError}
              />
            ))}
            {pending.id && !current && (
              <>
                <div role="status">
                  {busy ? "正在提交原请求" : "回执待核实，请保留原请求编号"}{" "}
                  <Technical>{pending.id}</Technical>
                </div>
                {!busy && (
                  <button type="button" onClick={tracked.refresh}>
                    核实原请求
                  </button>
                )}
              </>
            )}
          </CollectionBriefs>
        }
      >
        <form
          aria-label="基金名录采集"
          onSubmit={(event) => {
            event.preventDefault();
            if (!writable || !confirmed || locked || busy) return;
            const id = requestId();
            if (!pending.reserve(id)) return;
            setConfirmed(false);
            setRejection(null);
            void submit
              .submit(
                id,
                () => post<Job>(transport, "/jobs", { request_id: id }),
                () => readJob(transport, id),
                (job) => matches(job, id) && job.origin === "manual",
                (error) => admissionRejection(error) !== null,
              )
              .catch((error: unknown) => {
                const reason = admissionRejection(error);
                if (reason === null) return;
                setRejection(reason);
                try {
                  pending.release(id);
                  submit.reset();
                  status.refresh();
                } catch {
                  setStorageError(true);
                }
              });
          }}
        >
          <CollectionFormLock locked={locked}>
            <p>刷新已绑定的沪深场内基金名录。</p>
            {rejection && (
              <p role="alert">采集未受理。{rejection}请在可写时重新确认。</p>
            )}
            {!writable && (
              <p role="status">当前未核实可用的基金名录采集写入能力。</p>
            )}
            {storageError && <p role="alert">当前标签页无法释放原采集编号。</p>}
            <label>
              <input
                type="checkbox"
                checked={confirmed}
                disabled={!writable}
                onChange={(event) => setConfirmed(event.target.checked)}
              />{" "}
              我确认以上采集范围
            </label>
            <button
              className="primary"
              disabled={!writable || !confirmed || locked || busy}
            >
              提交采集任务
            </button>
          </CollectionFormLock>
        </form>
      </CollectionColumns>
    </section>
  );
}

function Detail(props: FamilyProps) {
  const { transport, generation } = props;
  const id = props.route.fields.get("job");
  const indexed = props.execution?.facts as Job | undefined;
  const indexMatch =
    id && indexed && matches(indexed, id) ? indexed : undefined;
  const detail = useVisiblePolling(
    (signal) => readJob(transport, id!, signal),
    [transport, generation, id],
    uuidValid(id),
    undefined,
    !collectionCanReopen(indexMatch?.state),
  );
  const job = detail.data ?? indexMatch;
  if (!job)
    return (
      <p role={detail.failure ? "alert" : "status"}>
        {detail.failure
          ? "无法核实原基金名录执行记录。"
          : "正在核实原基金名录执行记录…"}
      </p>
    );
  const version = job.versions?.length === 1 ? job.versions[0] : undefined;
  return (
    <ExecutionDetailShell
      assetKey={assetKey}
      id={job.request_id}
      asset={title}
      trigger={executionOrigin(job.origin)}
      source="沪深交易所 / TDX"
      scope="沪深场内基金名录"
      action="刷新基金名录"
      createdAt={job.created_at}
      startedAt={job.started_at}
      finishedAt={job.finished_at}
      classification={job.classification}
      result={result(job)}
      onResult={
        job.state === "COMPLETE" && version
          ? () =>
              props.navigate("assets", {
                asset: asset.identity,
                asset_revision: asset.revision,
                operation: null,
                tab: "local",
                job: job.request_id,
                package: null,
                version,
                index_snapshot_id: null,
              })
          : undefined
      }
    >
      {detail.failure && (
        <p role="alert">原执行回读失败，当前显示最近一次核实的记录。</p>
      )}
      <dl>
        {job.scheduled_for && (
          <Fact name="调度交易日">{job.scheduled_for}</Fact>
        )}
        {version && (
          <Fact name="发布版本">
            <Technical>{version}</Technical>
          </Fact>
        )}
        {job.publication_request_id && (
          <Fact name="发布请求">
            <Technical>{job.publication_request_id}</Technical>
          </Fact>
        )}
      </dl>
    </ExecutionDetailShell>
  );
}

async function readStrategy(transport: Transport, signal?: AbortSignal) {
  const policy = await get<Strategy>(transport, "/strategy", signal);
  if (
    policy?.id !== strategyId ||
    policy.exists !== true ||
    typeof policy.configured_enabled !== "boolean" ||
    typeof policy.schedule !== "string"
  )
    throw Error("etf_list_strategy_unverified");
  return policy;
}

export const TDX_ETF_LIST_FAMILY: RuntimeFamily = {
  ...TDX_FUND_ROSTER_READER,
  collection: {
    protocol: "etf-list",
    requireCatalogBinding: true,
    path: prefix + "/jobs",
    strategy: { id: strategyId, path: strategyPath },
  },
  Collection,
  ExecutionDetail: Detail,
  readExecutions: async (transport, signal) => {
    const data = await readJobs(transport, signal);
    return recordsWithReadErrors(
      data.jobs.map((job) => ({
        id: job.request_id,
        createdAt: job.created_at,
        title: jobTitle(job),
        search: job.request_id + " " + result(job),
        scope: title,
        result: result(job),
        schedule:
          job.origin === "periodic" &&
          job.strategy_id === strategyId &&
          !job.clock_controlled
            ? strategyId
            : undefined,
        facts: job,
      })),
      data.read_errors,
    );
  },
  readPeriodic: async (transport, signal) => {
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
  periodic: (data, props, refresh) => {
    const policy = data as Strategy;
    const job = policy.latest_periodic_execution;
    return {
      row: {
        id: strategyId,
        search: title,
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
            <Fact name="调度规则">{policy.schedule}</Fact>
            <Fact name="执行器">
              {policy.worker_online == null
                ? "待核实"
                : policy.worker_online
                  ? "在线"
                  : "离线"}
            </Fact>
            <Fact name="最近发布目录观测日">
              {policy.latest_data_period ?? "待核实"}
            </Fact>
            <Fact name="最近成功采集">
              {formatBeijingTime(
                policy.last_successful_collection_at,
                "待核实",
              )}
            </Fact>
          </dl>
          {job &&
            job.origin === "periodic" &&
            job.strategy_id === strategyId &&
            !job.clock_controlled &&
            uuidValid(job.request_id) && (
              <p>
                最近周期执行：{states[job.state] ?? job.state}{" "}
                <button
                  type="button"
                  onClick={() =>
                    props.navigate("collection", {
                      asset: asset.identity,
                      asset_revision: asset.revision,
                      operation: null,
                      tab: "executions",
                      execution_asset: assetKey,
                      execution_schedule: strategyId,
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
