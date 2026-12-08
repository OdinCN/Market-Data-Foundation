import {
  beijingInputToIso,
  beijingToday,
  formatBeijingTime,
} from "./beijingTime";
import {
  CodeBlock,
  CompactTable,
  HttpExchangePanel,
  RequestPreview,
} from "./CpiQueryDetails";
import { StrategySwitch } from "./StrategySwitch";
import { executionOrigin } from "./executionOrigin";
import { useEffect, useRef, useState } from "react";
import type { FamilyProps, RuntimeFamily } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";
import {
  requestCpiJson,
  uuidValid,
  type CpiHttpExchange,
} from "./cpiTimeSeriesApi";
import {
  DailyDateRange,
  HistoryCutoffFields,
  QueryResultTabs,
  QueryPagination,
  CollectionColumns,
  ExecutionBriefCard,
} from "./DailyFormControls";
import { WorkflowTable, Fact, Technical } from "./WorkflowTable";
import {
  CollectionBriefs,
  CollectionFormLock,
  ExecutionDetailShell,
  collectionCanReopen,
  useCollectionRecords,
  collectionRecent,
} from "./CollectionLifecycle";
import { useCollectionSubmit } from "./useCollectionSubmit";
import { useTdxPendingJob } from "./useTdxPendingJob";
import { requestId } from "./CpiTimeSeriesCollection";
import { keyOf } from "./workflowModel";

export const TRADING_CALENDAR = {
  identity: "mdf.market.ashare.trading-calendar",
  revision: "r1",
};
const prefix = "/api/r5/tdx/calendar",
  title = "统一 A 股交易日历",
  strategyId = "ashare-calendar-official";
const asset = keyOf(TRADING_CALENDAR);
type CalendarResult = {
  start: string;
  end: string;
  as_of: string;
  total: number;
  offset: number;
  limit: number;
  next_offset: number | null;
  summary: {
    open_days: number;
    closed_days: number;
    unknown_days: number;
    first_open: string | null;
    last_open: string | null;
    missing_years: number[];
  };
  history_error?: string | null;
  years: {
    year: number;
    state: string;
    available_at?: string;
    evidence?: {
      url?: string;
      supplements?: { url: string; published_on: string }[];
      applied_supplements?: string[];
    };
  }[];
  rows: {
    day: string;
    is_open: boolean | null;
    reason: string;
    evidence_state: string;
    history_state: string;
    markets_with_positive_volume?: Partial<Record<"sh" | "sz" | "bj", number>>;
  }[];
};
type Job = {
  request_id: string;
  asset: string;
  state: string;
  start: string;
  end: string;
  created_at: string;
  started_at?: string;
  finished_at?: string;
  origin?: string;
  strategy_id?: string;
  classification?: string;
  provider_requests?: number;
  results?: {
    year: number;
    outcome?: string;
    state: string;
    attempts?: { source: string; classification: string }[];
    effective_publication?: {
      state: string;
      available_at: string;
      evidence?: { url?: string };
    } | null;
  }[];
};
const labels: Record<string, string> = {
  EXCHANGE_CONFIRMED: "交易所年度公告已确认",
  PREARRANGED: "国务院预排，可调度；待交易所确认",
  MISSING: "年度未覆盖",
  UNVERIFIED: "历史实际交易未核验",
  CONFIRMED_OPEN: "已发布正成交量核验开市",
  PLANNED_CLOSED_WITH_TRADES: "计划休市与实际成交冲突",
  OBSERVED_OPEN_NO_PLAN: "已有实际成交，计划缺失",
  NEW_PUBLICATION: "新获取并发布",
  FETCHED_UNCHANGED: "新获取，发布值未变化",
  FETCHED_LOWER_AUTHORITY_CACHE_RETAINED:
    "已获取预排，保留较高效力的交易所版本",
  SOURCE_FAILED_CACHE_RETAINED: "源失败，保留已发布缓存",
  SOURCE_FAILED_NO_COVERAGE: "源失败且年度未覆盖",
  COMPLETE: "已完成",
  PARTIAL: "部分年度刷新未完成",
  sse_annual_notice: "上交所年度休市公告",
  sse_notice_index: "上交所公告目录",
  sse_supplement_index: "上交所追加公告目录",
  sse_supplement: "上交所追加公告",
  state_council_holiday_notice: "国务院节假日公告",
  tdx_calendar_exchange_notice_unavailable: "本次未检索到该年度公告",
  tdx_calendar_government_notice_unavailable: "本次未检索到该年度公告",
  FAILED: "失败",
  QUEUED: "执行中 · 已受理",
  RUNNING: "执行中",
  UNKNOWN: "待核实",
  OPEN_SESSION: "公告覆盖内开市",
  UNPUBLISHED_YEAR: "无年度公告，未知",
  WEEKEND_WITHIN_PUBLISHED_YEAR: "已发布年度内周末休市",
  OFFICIAL_CLOSURE: "官方休市",
  EXCHANGE_SUPPLEMENT: "交易所追加公告更正",
};
const label = (value: string) => labels[value] ?? value;
const get = <T,>(
  props: Pick<FamilyProps, "transport">,
  path: string,
  signal?: AbortSignal,
) => requestCpiJson<T>(props.transport, prefix + path, { signal }, 60000);
function valid(start: string, end: string) {
  return (
    !!beijingInputToIso(start + "T00:00:00") &&
    !!beijingInputToIso(end + "T00:00:00") &&
    start <= end &&
    start >= "1990-01-01" &&
    end <= "2100-12-31"
  );
}
function CalendarFacts({ value }: { value: CalendarResult }) {
  const s = value.summary;
  return (
    <section aria-label="所选范围交易日历">
      <p>
        {value.start} 至 {value.end}：开市 {s.open_days} 日，休市{" "}
        {s.closed_days} 日，未覆盖 {s.unknown_days} 日；首个交易日{" "}
        {s.first_open ?? "—"}，末个交易日 {s.last_open ?? "—"}。
      </p>
      {s.missing_years.length > 0 && (
        <p role="status">
          缺年：{s.missing_years.join("、")}；未知日期不按周末推算。
        </p>
      )}
      {value.history_error && (
        <p role="status">
          历史成交核验不可用：{value.history_error}；已发布日历仍可读取。
        </p>
      )}
      {value.years
        .filter((y) => y.state !== "MISSING")
        .map((y) => (
          <p key={y.year}>
            {y.year}：{label(y.state)}
            {y.available_at &&
              `；发布版本 ${formatBeijingTime(y.available_at)}`}
            ；追加公告 {y.evidence?.applied_supplements?.length ?? 0}{" "}
            份（仅已留存索引，档案穷尽未核验）。
            {y.evidence?.url && (
              <a href={y.evidence.url} target="_blank" rel="noreferrer">
                原公告
              </a>
            )}
          </p>
        ))}
      <p className="small">
        预排可用于调度；年度及追加公告证据与历史实际成交核验分开。未见成交不能证明休市。
      </p>
    </section>
  );
}
function Query(props: FamilyProps) {
  const year = Number(beijingToday().slice(0, 4));
  const id = props.route.fields.get("job");
  const original = useVisiblePolling(
    (signal) => readJob(props, id!, signal),
    [props.transport, props.generation, id],
    uuidValid(id),
    undefined,
    false,
  );
  const [startDraft, setStart] = useState<string | null>(null);
  const [endDraft, setEnd] = useState<string | null>(null);
  const start = startDraft ?? original.data?.start ?? `${year}-01-01`;
  const end = endDraft ?? original.data?.end ?? `${year}-12-31`;
  const [history, setHistory] = useState(false),
    [cutoff, setCutoff] = useState("");
  const [view, setView] = useState("table"),
    [data, setData] = useState<CalendarResult | null>(null),
    [exchange, setExchange] = useState<CpiHttpExchange | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const [requested, setRequested] = useState("");
  const active = useRef<AbortController | null>(null);
  const q = new URLSearchParams({ start, end, limit: "100", offset: "0" });
  if (history && beijingInputToIso(cutoff))
    q.set("as_of", beijingInputToIso(cutoff)!);
  const path = prefix + "/query?" + q;
  const ready =
    !original.busy &&
    valid(start, end) &&
    (!history || !!beijingInputToIso(cutoff));
  useEffect(() => {
    active.current?.abort();
    setData(null);
    setRequested("");
    setExchange(null);
    setBusy(false);
    setError("");
    return () => active.current?.abort();
  }, [path, history, cutoff, props.transport, props.generation]);
  async function read(offset = 0, page = false) {
    active.current?.abort();
    const c = new AbortController();
    active.current = c;
    const params = new URLSearchParams(q);
    params.set("offset", String(offset));
    if (page && data) params.set("as_of", data.as_of);
    const actual = prefix + "/query?" + params;
    setRequested(actual);
    setBusy(true);
    setError("");
    setExchange(null);
    try {
      const result = await requestCpiJson<CalendarResult>(
        props.transport,
        actual,
        { signal: c.signal },
        60000,
        (x) => {
          if (!c.signal.aborted) setExchange(x);
        },
      );
      if (!c.signal.aborted) setData(result);
    } catch {
      if (!c.signal.aborted) setError("日历查询失败，请核对日期后重试。");
    } finally {
      if (!c.signal.aborted) setBusy(false);
    }
  }
  return (
    <>
      <p>读取同一绑定的本地官方日历，不调用来源或创建采集。缺年保持未知。</p>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) void read();
        }}
      >
        <div className="field-grid">
          <DailyDateRange
            start={start}
            end={end}
            onStart={setStart}
            onEnd={setEnd}
          />
        </div>
        <HistoryCutoffFields
          enabled={history}
          value={cutoff}
          onEnabled={setHistory}
          onChange={setCutoff}
        />
        <button className="primary" disabled={!ready || busy}>
          {busy ? "查询中…" : "查询数据"}
        </button>
      </form>
      <RequestPreview request={{ method: "GET", path: requested || path }} />
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {error && <p role="alert">{error}</p>}
      {(data || exchange) && (
        <>
          {data && <CalendarFacts value={data} />}
          <QueryResultTabs label="交易日历" value={view} onChange={setView} />
          {view !== "raw" && data && (
            <>
              <WorkflowTable
                singlePane
                label="交易日历结果"
                columns={[
                  "日期",
                  "开闭市",
                  "原因",
                  "证据状态",
                  "历史实际交易核验",
                ]}
                rows={data.rows.map((r) => ({
                  id: r.day,
                  search: r.day,
                  cells: [
                    r.day,
                    r.is_open === null ? "未覆盖" : r.is_open ? "开市" : "休市",
                    label(r.reason),
                    label(r.evidence_state),
                    <>
                      {label(r.history_state)}
                      {r.markets_with_positive_volume &&
                        Object.keys(r.markets_with_positive_volume).length >
                          0 && (
                          <div className="small">
                            {(["sh", "sz", "bj"] as const)
                              .filter(
                                (k) => r.markets_with_positive_volume?.[k],
                              )
                              .map(
                                (k) =>
                                  ({ sh: "沪市", sz: "深市", bj: "北交所" })[
                                    k
                                  ] +
                                  " " +
                                  r.markets_with_positive_volume?.[k] +
                                  " 只",
                              )
                              .join("、")}
                          </div>
                        )}
                    </>,
                  ],
                }))}
              />
              <QueryPagination
                label="日历"
                offset={data.offset}
                total={data.total}
                pageSize={data.limit}
                nextOffset={data.next_offset}
                pending={busy}
                onPage={(n) => void read(n, true)}
              />
            </>
          )}
        </>
      )}
    </>
  );
}
function ApiHelp(props: FamilyProps) {
  const today = beijingToday();
  const help = useVisiblePolling(
    (signal) => get<{ semantics: string }>(props, "/help", signal),
    [props.transport, props.generation],
    true,
    undefined,
    false,
  );
  return (
    <section className="cpi-api-help" aria-label={title + " API说明"}>
      <h4>GET {prefix}/query</h4>
      <p>查询已发布的 A 股开休市日期、休市原因、公告来源和历史成交核验结果。</p>
      <CompactTable
        label="查询参数"
        headers={["参数", "说明"]}
        rows={[
          [
            "start / end",
            "北京时间自然日，包含首末日。1990 至 2100 年，可跨年并按日期分页。",
          ],
          [
            "as_of",
            "可选的历史截止时点，须包含时区。用于查看当时已发布的版本。",
          ],
          [
            "offset / limit",
            "按日期分页，下一页沿用响应的 as_of 和 next_offset。",
          ],
        ]}
      />
      <CodeBlock
        label="请求示例"
        copyLabel="复制请求示例"
        text={`GET ${prefix}/query?start=${today}&end=${today}`}
      />
      <CompactTable
        label="状态与记录接口"
        headers={["方法 / 路径", "行为"]}
        rows={[
          [
            "GET " + prefix + "/status",
            "查看已发布年度、证据、刷新资格和默认范围。",
          ],
          [
            "GET " + prefix + "/jobs/{request_id}",
            "按原请求号回读各年度刷新结果、访问次数和原因。",
          ],
          ["GET " + prefix + "/jobs", "查看手动和周期执行记录。"],
          [
            "GET " + prefix + "/strategy",
            "读取实际策略、定时器观测和策略写入资格。",
          ],
        ]}
      />
      {help.data && <p>{help.data.semantics}</p>}
      {help.failure && <p role="status">当前日历绑定的 API 说明读取失败。</p>}
    </section>
  );
}
const resultLabel = (j: Job) =>
  `${label(j.state)} · 来源请求 ${j.provider_requests ?? "待核实"}`;
const open = (p: FamilyProps, id: string) =>
  p.navigate("collection", {
    tab: "executions",
    asset: TRADING_CALENDAR.identity,
    asset_revision: "r1",
    job: id,
    execution_asset: asset,
    execution_schedule: "all",
    schedule: null,
  });

type Range = { start: string; end: string };
type Strategy = {
  id: string;
  enabled: boolean;
  configured_enabled?: boolean;
  capability_enabled?: boolean;
  worker_online?: boolean;
  write_eligible?: boolean;
  schedule?: string;
  source?: string;
  timer_state?: string;
  next_trigger?: string | null;
  last_trigger?: string | null;
  latest_data_period?: string | null;
  last_successful_collection_at?: string | null;
  latest_execution?: Job | null;
  note?: string;
};
const intentKey = asset + ".intent";
const jobTitle = (j: Job) => title + " · " + executionOrigin(j.origin);
const matchesJob = (job: Job, id: string) =>
  job?.request_id === id && job.asset === TRADING_CALENDAR.identity;
const matchesRange = (job: Job, range: Range | null) =>
  !range || (job.start === range.start && job.end === range.end);
const post = <T,>(props: FamilyProps, path: string, command: object) =>
  requestCpiJson<T>(
    props.transport,
    prefix + path,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(command),
    },
    60000,
  );
async function readJob(props: FamilyProps, id: string, signal?: AbortSignal) {
  const job = await get<Job>(props, "/jobs/" + encodeURIComponent(id), signal);
  if (!matchesJob(job, id)) throw Error("calendar_receipt_identity_mismatch");
  return job;
}
async function readJobs(
  transport: FamilyProps["transport"],
  signal: AbortSignal,
) {
  const value = await get<{ jobs: Job[] }>({ transport }, "/jobs", signal);
  if (
    !Array.isArray(value.jobs) ||
    value.jobs.some(
      (job) =>
        job?.asset !== TRADING_CALENDAR.identity || !uuidValid(job.request_id),
    )
  )
    throw Error("calendar_jobs_unverified");
  return value.jobs;
}
function storedRange(id: string | null): Range | null {
  if (!id) return null;
  try {
    const intent = JSON.parse(sessionStorage.getItem(intentKey) ?? "null");
    return intent?.request_id === id && valid(intent.start, intent.end)
      ? { start: intent.start, end: intent.end }
      : null;
  } catch {
    return null;
  }
}
function Collection(props: FamilyProps) {
  const pending = useTdxPendingJob(asset);
  const submit = useCollectionSubmit(asset);
  const [lockedRange, setLockedRange] = useState(() => storedRange(pending.id));
  const [edits, setEdits] = useState<Partial<Range>>({});
  const [confirmed, setConfirmed] = useState("");
  const [storageError, setStorageError] = useState(false);
  const scope = [props.transport, props.generation];
  const status = useVisiblePolling(
    (signal) =>
      get<{ asset: string; write_eligible: boolean; defaults: Range }>(
        props,
        "/status",
        signal,
      ),
    scope,
  );
  const list = useVisiblePolling(
    (signal) => readJobs(props.transport, signal),
    scope,
  );
  const busy =
    submit.attempt?.id === pending.id && submit.attempt.state === "submitting";
  const tracked = useVisiblePolling(
    async (signal) => {
      const job = await readJob(props, pending.id!, signal);
      if (!matchesRange(job, lockedRange))
        throw Error("calendar_intent_conflict");
      return job;
    },
    [...scope, pending.id],
    !!pending.id && !busy,
  );
  const receipt =
    submit.attempt?.id === pending.id
      ? (submit.attempt.receipt as Job | undefined)
      : undefined;
  const records = useCollectionRecords([
    ...(list.data ?? []),
    ...(receipt ? [receipt] : []),
    ...(tracked.data ? [tracked.data] : []),
  ]).filter(
    (job) => job.request_id !== pending.id || matchesRange(job, lockedRange),
  );
  const current = records.find((job) => job.request_id === pending.id);
  const year = Number(beijingToday().slice(0, 4));
  const defaults = status.data?.defaults ?? {
    start: `${year}-01-01`,
    end: `${year + 1}-12-31`,
  };
  const range = pending.id
    ? (lockedRange ?? current ?? { start: "", end: "" })
    : {
        ...defaults,
        ...edits,
      };
  const rangeKey = range.start + "/" + range.end;
  const ready =
    valid(range.start, range.end) &&
    Number(range.end.slice(0, 4)) - Number(range.start.slice(0, 4)) <= 4;
  const writable =
    !status.stale &&
    status.data?.asset === TRADING_CALENDAR.identity &&
    status.data.write_eligible === true;
  const locked = !!pending.id || pending.blocked || storageError;
  const canSubmit =
    writable && ready && confirmed === rangeKey && !locked && !busy;
  function edit(field: keyof Range, value: string) {
    setEdits((old) => ({ ...old, [field]: value }));
    setConfirmed("");
  }
  function reopen() {
    if (!pending.id || !current || !collectionCanReopen(current.state)) return;
    try {
      pending.release(pending.id);
      sessionStorage.removeItem(intentKey);
    } catch {
      setStorageError(true);
      return;
    }
    submit.reset();
    setEdits({ start: range.start, end: range.end });
    setLockedRange(null);
    setConfirmed("");
  }
  return (
    <section
      className="ordinary-query cpi-timeseries"
      aria-label={title + "采集"}
    >
      <h3>{title} · 官方刷新</h3>
      <CollectionColumns
        briefs={
          <CollectionBriefs>
            {list.failure && <p role="status">日历执行列表读取失败。</p>}
            {collectionRecent(records, pending.id).map((job) => (
              <ExecutionBriefCard
                key={job.request_id}
                id={job.request_id}
                title={jobTitle(job)}
                current={job.request_id === pending.id}
                createdAt={job.created_at}
                start={job.start}
                end={job.end}
                state={job.state}
                result={resultLabel(job)}
                onSelect={() => open(props, job.request_id)}
                onReopen={job.request_id === pending.id ? reopen : undefined}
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
          aria-label="官方日历采集"
          onSubmit={(event) => {
            event.preventDefault();
            if (!canSubmit) return;
            const id = requestId();
            if (!pending.reserve(id)) return;
            const command = {
              request_id: id,
              start: range.start,
              end: range.end,
            };
            try {
              sessionStorage.setItem(intentKey, JSON.stringify(command));
            } catch {
              setStorageError(true);
              try {
                pending.release(id);
              } catch {
                // The reservation still prevents a second submit.
              }
              return;
            }
            setLockedRange(range);
            setConfirmed("");
            void submit
              .submit(
                id,
                () => post<Job>(props, "/jobs", command),
                () => readJob(props, id),
                (job) => matchesJob(job, id) && matchesRange(job, command),
              )
              .catch(() => {});
          }}
        >
          <CollectionFormLock locked={locked}>
            <DailyDateRange
              collection
              start={range.start}
              end={range.end}
              onStart={(value) => edit("start", value)}
              onEnd={(value) => edit("end", value)}
            />
            <p>
              刷新所选范围涉及的完整年度，最多五年。年度结果以原号回执为准。
            </p>
            {!writable && (
              <p role="status">
                {status.busy && !status.data
                  ? "正在核实日历采集资格…"
                  : "当前装配未核实可用的日历采集写入能力。"}
              </p>
            )}
            {storageError && <p role="alert">当前标签页无法保存原采集意图。</p>}
            <label>
              <input
                type="checkbox"
                checked={confirmed === rangeKey}
                disabled={!ready || !writable}
                onChange={(event) =>
                  setConfirmed(event.target.checked ? rangeKey : "")
                }
              />
              我确认以上采集范围
            </label>
            <button type="submit" className="primary" disabled={!canSubmit}>
              提交采集任务
            </button>
          </CollectionFormLock>
        </form>
      </CollectionColumns>
    </section>
  );
}

function Detail(props: FamilyProps) {
  const id = props.route.fields.get("job");
  const indexed = props.execution?.facts as Job | undefined;
  const indexMatch =
    indexed && id && matchesJob(indexed, id) ? indexed : undefined;
  const detail = useVisiblePolling(
    (signal) => readJob(props, id!, signal),
    [props.transport, props.generation, id],
    !!id,
    undefined,
    !collectionCanReopen(indexMatch?.state),
  );
  const job = detail.data ?? indexMatch;
  if (!job)
    return detail.failure ? (
      <p role="alert">无法核实原日历执行记录。</p>
    ) : (
      <p role="status">正在核实原日历记录…</p>
    );
  return (
    <ExecutionDetailShell
      assetKey={asset}
      id={job.request_id}
      asset={title}
      source="国务院 / 上海证券交易所"
      trigger={executionOrigin(job.origin)}
      action="官方日历刷新"
      start={job.start}
      end={job.end}
      createdAt={job.created_at}
      startedAt={job.started_at}
      finishedAt={job.finished_at}
      classification={job.classification}
      result={resultLabel(job)}
      onResult={() =>
        props.navigate("assets", {
          asset: TRADING_CALENDAR.identity,
          asset_revision: TRADING_CALENDAR.revision,
          operation: null,
          tab: "local",
          job: job.request_id,
          package: null,
        })
      }
    >
      {detail.failure && (
        <p role="alert">原执行回读失败，当前显示最近一次核实的记录。</p>
      )}
      {(job.results ?? []).map((result) => (
        <div key={result.year}>
          <p>
            {result.year}：{label(result.outcome ?? result.state)}
          </p>
          {result.effective_publication && (
            <p>
              有效版本：{label(result.effective_publication.state)}{" "}
              {formatBeijingTime(result.effective_publication.available_at)}
              {result.effective_publication.evidence?.url && (
                <a
                  href={result.effective_publication.evidence.url}
                  target="_blank"
                  rel="noreferrer"
                >
                  查看官方公告
                </a>
              )}
            </p>
          )}
          {result.attempts?.map((attempt, index) => (
            <p key={index}>
              {label(attempt.source)}：{label(attempt.classification)}
            </p>
          ))}
        </div>
      ))}
    </ExecutionDetailShell>
  );
}
async function readStrategy(
  transport: FamilyProps["transport"],
  signal?: AbortSignal,
) {
  const data = await get<Strategy>({ transport }, "/strategy", signal);
  if (
    data?.id !== strategyId ||
    typeof data.enabled !== "boolean" ||
    (data.configured_enabled !== undefined &&
      typeof data.configured_enabled !== "boolean")
  )
    throw Error("calendar_strategy_unverified");
  return data;
}
function CalendarStrategySwitch({
  data,
  props,
  refresh,
}: {
  data: Strategy;
  props: FamilyProps;
  refresh: () => void;
}) {
  const action = useRef<AbortController | null>(null);
  const [observation, setObservation] = useState<{
    basis: Strategy;
    facts: Strategy | null;
    requested: boolean;
  } | null>(null);
  const [sending, setSending] = useState(false);
  useEffect(() => {
    setObservation(null);
    setSending(false);
    return () => {
      action.current?.abort();
      action.current = null;
    };
  }, [props.transport, props.generation]);
  const current = observation?.basis === data ? observation : null;
  const facts = current?.facts ?? data;
  const enabled = facts.configured_enabled ?? facts.enabled;
  const uncertain = current?.facts === null;
  const allowed =
    facts.write_eligible === true &&
    facts.worker_online === true &&
    typeof facts.timer_state === "string" &&
    facts.timer_state.length > 0 &&
    facts.timer_state !== "UNVERIFIED" &&
    !props.stale;
  async function toggle() {
    if (!allowed || uncertain || action.current) return;
    const controller = new AbortController();
    action.current = controller;
    setSending(true);
    const requested = !enabled;
    await post(props, "/strategy", { enabled: requested }).catch(() => {});
    if (controller.signal.aborted) return;
    const updated = await readStrategy(
      props.transport,
      controller.signal,
    ).catch(() => null);
    if (controller.signal.aborted) return;
    setObservation({ basis: data, facts: updated, requested });
    action.current = null;
    setSending(false);
    refresh();
  }
  return (
    <>
      <StrategySwitch
        asset={title}
        enabled={enabled}
        saving={sending}
        uncertain={uncertain}
        disabled={!allowed || uncertain || sending}
        onToggle={() => void toggle()}
      />
      {!allowed && <p className="small">当前策略开关未核实可写。</p>}
      {allowed &&
        current?.facts &&
        !sending &&
        current.requested !== enabled && (
          <p role="status">独立回读显示策略状态未变更，可重新操作。</p>
        )}
    </>
  );
}
function periodic(data: Strategy, props: FamilyProps, refresh: () => void) {
  const enabled = data.configured_enabled ?? data.enabled;
  return {
    row: {
      id: data.id,
      search: title + " 官方维护策略",
      cells: [
        title,
        <>
          <CalendarStrategySwitch data={data} props={props} refresh={refresh} />
          <p className="small">{data.schedule ?? "调度规则待核实"}</p>
        </>,
        data.latest_data_period ?? "待核实",
      ],
    },
    detail: (
      <dl>
        <Fact name="官方采集能力">
          {data.capability_enabled === true
            ? "已启用"
            : data.capability_enabled === false
              ? "已停用"
              : "待核实"}
        </Fact>
        <Fact name="策略意图">{enabled ? "已启用" : "已暂停"}</Fact>
        <Fact name="执行器">
          {data.worker_online === true
            ? "在线"
            : data.worker_online === false
              ? "离线"
              : "待核实"}
        </Fact>
        <Fact name="调度规则">{data.schedule ?? "待核实"}</Fact>
        <Fact name="定时器">
          {data.timer_state === "active"
            ? "运行中"
            : data.timer_state && data.timer_state !== "UNVERIFIED"
              ? data.timer_state
              : "待核实"}
        </Fact>
        <Fact name="策略来源">{data.source ?? "待核实"}</Fact>
        <Fact name="下次唤醒">
          {formatBeijingTime(data.next_trigger, "待核实")}
        </Fact>
        <Fact name="最近唤醒">
          {formatBeijingTime(data.last_trigger, "待核实")}
        </Fact>
        <Fact name="最近周期执行">
          {data.latest_execution
            ? resultLabel(data.latest_execution)
            : "暂无已核实周期执行"}
        </Fact>
        <Fact name="最近成功采集">
          {formatBeijingTime(data.last_successful_collection_at, "待核实")}
        </Fact>
        {data.note && <Fact name="维护说明">{data.note}</Fact>}
      </dl>
    ),
    refresh,
  };
}

export const TRADING_CALENDAR_FAMILY: RuntimeFamily = {
  asset: TRADING_CALENDAR,
  title,
  historyCutoff: true,
  collection: {
    protocol: "calendar",
    requireCatalogBinding: true,
    path: prefix + "/jobs",
    strategy: { id: strategyId, path: prefix + "/strategy" },
  },
  Query,
  ApiHelp,
  Collection,
  ExecutionDetail: Detail,
  readExecutions: async (transport, signal) =>
    (await readJobs(transport, signal)).map((job) => ({
      id: job.request_id,
      createdAt: job.created_at,
      title: jobTitle(job),
      search: job.request_id + " " + resultLabel(job),
      start: job.start,
      end: job.end,
      result: resultLabel(job),
      schedule:
        job.origin === "periodic" && job.strategy_id === strategyId
          ? strategyId
          : undefined,
      facts: job,
    })),
  readPeriodic: readStrategy,
  periodic: (data, props, refresh) =>
    periodic(data as Strategy, props, refresh),
};
