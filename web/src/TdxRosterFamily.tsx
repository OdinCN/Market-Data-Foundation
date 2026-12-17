import { tdxCanReopen } from "./tdxJobPresentation";
import {
  useCollectionRecords,
  collectionRecent,
  CollectionBriefs,
  CollectionFormLock,
  collectionCanReopen,
} from "./CollectionLifecycle";
import { useTdxPendingJob } from "./useTdxPendingJob";
import { useCollectionSubmit } from "./useCollectionSubmit";
import {
  TdxRosterFacts as RosterFacts,
  type RosterStatus,
} from "./TdxRosterFacts";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FamilyProps, RuntimeFamily } from "./RuntimeFamily";
import { recordsWithReadErrors, RecordReadErrors } from "./RuntimeFamily";
import {
  TdxStrategyBlock,
  readableTdxJobs,
  type TdxJobList,
  type TdxStrategy,
} from "./TdxReadDiagnostics";
import { DateField } from "./DateField";
import {
  HistoryCutoffFields,
  QueryPagination,
  QueryResultTabs,
  CollectionColumns,
  ExecutionBriefCard,
} from "./DailyFormControls";
import { RequestPreview, HttpExchangePanel } from "./CpiQueryDetails";
import { requestCpiJson, type CpiHttpExchange } from "./cpiTimeSeriesApi";
import { Fact, WorkflowTable } from "./WorkflowTable";
import { useVisiblePolling } from "./useVisiblePolling";
import { beijingInputToIso, formatBeijingTime } from "./beijingTime";
import { tdxCall, tdxStateLabel, type TdxJob } from "./TdxDailyWorkbench";
import {
  readStockPeriodicStrategy,
  TdxExecutionDetail,
  TdxStockPeriodicControl,
} from "./TdxDailyFamily";
import { TdxPeriodicData } from "./TdxPeriodicStrategyControl";
import { TdxApiDocumentation } from "./TdxApiDocumentation";
import { requestId } from "./CpiTimeSeriesCollection";
import { tdxJobOrigin, rosterJobScope, tdxBriefs } from "./tdxJobPresentation";
import { keyOf } from "./workflowModel";

export const TDX_ROSTER = {
  identity: "mdf.market.tdx.stock.roster",
  revision: "r1",
};
const prefix = "/api/r5/tdx/roster";
const title = "沪深北 A 股基础名册";
const fields = {
  asset: TDX_ROSTER.identity,
  asset_revision: "r1",
  operation: null,
};
const exchanges = ["深市", "沪市", "北交所"];
type Status = RosterStatus;
type Result = Status & {
  requested_day: string;
  rows: {
    market: number;
    instrument: string;
    name: string;
    matched_changes?: {
      old_name: string;
      new_name: string;
      effective_date: string;
      source_url?: string;
    }[];
    matched_observed_names?: string[];
    membership_state: string;
    roster_membership_state?: string;
    roster_verified_at?: string | null;
    roster_name?: string;
    evidence: Record<string, unknown>;
  }[];
  search_as_of?: string;
  total: number;
  offset: number;
  next_offset: number | null;
  provider_requests: number;
  sources: Record<string, unknown>[];
};
const call = <T,>(
  transport: FamilyProps["transport"],
  path: string,
  signal?: AbortSignal,
  command?: unknown,
) => tdxCall<T>(transport, path, signal, command, prefix);
export function TdxRosterQuery({ transport, generation }: FamilyProps) {
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requestedPath, setRequestedPath] = useState<string | null>(null);
  const [selectedDay, setDay] = useState<string | null>(null),
    [market, setMarket] = useState("all"),
    [search, setSearch] = useState("");
  const [history, setHistory] = useState(false),
    [cutoff, setCutoff] = useState("");
  const [view, setView] = useState("table"),
    [result, setResult] = useState<Result | null>(null),
    [busy, setBusy] = useState(false),
    [notice, setNotice] = useState("");
  const active = useRef<AbortController | null>(null);
  const cutoffIso = history ? beijingInputToIso(cutoff) : "";
  const statusPath =
    "/status" +
    (history && cutoffIso
      ? "?" + new URLSearchParams({ as_of: cutoffIso })
      : "");
  const status = useVisiblePolling(
    (signal) => call<Status>(transport, statusPath, signal),
    [transport, generation, statusPath],
    !history || Boolean(cutoffIso),
  );
  const day = selectedDay ?? status.data?.default_query_day ?? "";
  let suffix: string | null = null;
  try {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) throw Error("date");
    // Omitted day and the read-only status use the same server resolution.
    // Only a user's explicit date replaces that default, including as_of reads.
    const q = new URLSearchParams({ offset: "0", limit: "100" });
    if (selectedDay !== null) q.set("day", selectedDay);
    if (market !== "all") q.set("market", market);
    if (search) q.set("search", search);
    if (history) {
      if (!cutoffIso) throw Error("cutoff");
      q.set("as_of", cutoffIso);
    }
    suffix = "/query?" + q;
  } catch {
    /* Invalid drafts have no executable preview. */
  }
  // Cancel the previous query before the updated controls accept a new submit.
  useLayoutEffect(() => {
    active.current?.abort();
    setBusy(false);
    setResult(null);
    setExchange(null);
    setRequestedPath(null);
    setNotice("");
  }, [day, market, search, history, cutoff, generation]);
  useEffect(() => () => active.current?.abort(), []);
  async function read(offset = 0, page = false) {
    if (!suffix) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setNotice("");
    setResult(null);
    setExchange(null);
    const url = new URL(prefix + suffix, window.location.origin);
    url.searchParams.set("offset", String(offset));
    if (page && result?.snapshot_id) {
      url.searchParams.set("snapshot_id", result.snapshot_id);
      url.searchParams.set("day", result.requested_day ?? day);
    }
    if (page && result?.directory_snapshot_id)
      url.searchParams.set(
        "directory_snapshot_id",
        result.directory_snapshot_id,
      );
    if (page && result?.search_as_of)
      url.searchParams.set("as_of", result.search_as_of);
    setRequestedPath(url.pathname + url.search);
    try {
      const data = await requestCpiJson<Result>(
        transport,
        url.pathname + url.search,
        { signal: controller.signal },
        60000,
        (value) => {
          if (!controller.signal.aborted) setExchange(value);
        },
      );
      if (!controller.signal.aborted) setResult(data);
    } catch (error) {
      if (!controller.signal.aborted)
        setNotice(error instanceof Error ? error.message : "读取失败");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return (
    <div>
      <p>
        基础名册与日线共用已发布快照；查询零来源请求。历史代码沿革、停牌和完整历史范围不能由当前目录推断。
      </p>
      <details>
        <summary>本地名册摘要</summary>
        {status.busy && !status.data ? (
          <p role="status">正在读取名册…</p>
        ) : status.data ? (
          <RosterFacts value={status.data} />
        ) : (
          <p role="alert">名册状态读取失败</p>
        )}
      </details>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void read();
        }}
      >
        <p className="small">
          默认采用可见的最近完整 TDX
          目录观测日；尚未发布新目录时沿用已有日期，无目录刷新凭据时采用交易所证据日期。可手动选择其他日期。
        </p>
        <div className="field-grid">
          <DateField
            type="date"
            label="名册日期"
            value={day}
            onChange={setDay}
            required
          />
          <label>
            交易所
            <select value={market} onChange={(e) => setMarket(e.target.value)}>
              <option value="all">沪深北全部</option>
              {exchanges.map((x, i) => (
                <option key={x} value={i}>
                  {x}
                </option>
              ))}
            </select>
          </label>
          <label>
            代码或名称
            <input
              placeholder="代码、简称、曾用名、全拼或简拼"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
        </div>
        <HistoryCutoffFields
          enabled={history}
          value={cutoff}
          onEnabled={setHistory}
          onChange={setCutoff}
        />
        <button className="primary" disabled={busy || !suffix}>
          查询数据
        </button>
      </form>
      {suffix && (
        <RequestPreview
          request={{ method: "GET", path: requestedPath ?? prefix + suffix }}
        />
      )}
      {busy && <p role="status">正在读取本地名册…</p>}
      {notice && <p role="alert">{notice}；未改用其他来源。</p>}
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {result && (
        <>
          <RosterFacts value={result} />
          <p>
            匹配 {result.total} 只证券；来源请求 {result.provider_requests}。
          </p>
          <QueryPagination
            label="TDX 名册"
            offset={result.offset}
            total={result.total}
            pageSize={100}
            nextOffset={result.next_offset}
            pending={busy}
            onPage={(n) => void read(n, true)}
          />
          <QueryResultTabs label="TDX 名册" value={view} onChange={setView} />
          {view === "table" && (
            <WorkflowTable
              singlePane
              className="query-result-rows"
              pageSize={100}
              onSelect={() => {}}
              label="名册结果"
              columns={[
                "交易所",
                "代码",
                "证券简称",
                "匹配的名称记录",
                "名册成员状态",
                "核验时间（北京时间）",
                "上市日期",
                "退市日期",
              ]}
              rows={result.rows.map((m) => ({
                id: `${m.market}:${m.instrument}`,
                search: `${m.instrument} ${m.name}`,
                cells: [
                  m.market === 1 &&
                  m.evidence.listing_board === "STAR" &&
                  m.evidence.security_type === "CDR"
                    ? "沪市 · 科创板 · CDR"
                    : exchanges[m.market],
                  m.instrument,
                  m.name,
                  [
                    ...(m.matched_changes ?? []).map(
                      (c) =>
                        c.effective_date +
                        " " +
                        c.old_name +
                        " → " +
                        c.new_name +
                        (c.source_url?.startsWith("https://fk.tdx.com.cn/")
                          ? "（通达信）"
                          : c.source_url?.startsWith("https://www.szse.cn/")
                            ? "（深交所）"
                            : ""),
                    ),
                    ...(m.matched_observed_names ?? []).map(
                      (n) => "名册曾记录 " + n,
                    ),
                  ].join("；") || "—",
                  m.membership_state === "DELISTED_OR_TERMINATED"
                    ? "已退市或终止上市"
                    : ((
                        {
                          IN_DIRECTORY: "本次名册在列",
                          NOT_IN_DIRECTORY: "本次名册未列入",
                          UNVERIFIED: "未取得该日逐只核验",
                        } as Record<string, string>
                      )[m.roster_membership_state ?? "UNVERIFIED"] ??
                      "未取得该日逐只核验"),
                  formatBeijingTime(m.roster_verified_at, "未核实"),
                  String(m.evidence.listing_date ?? "未核实"),
                  String(m.evidence.delist_date ?? "未记录"),
                ],
              }))}
            />
          )}
        </>
      )}
    </div>
  );
}
function TdxRosterCollection({ transport, navigate, generation }: FamilyProps) {
  const submission = useCollectionSubmit();
  const pending = useTdxPendingJob(TDX_ROSTER.identity);
  const [confirmed, setConfirmed] = useState(false),
    [busy, setBusy] = useState(false),
    [notice, setNotice] = useState("");
  const intent = useRef<string | null>(pending.id),
    writing = useRef(false);
  const [receipt, setReceipt] = useState<TdxJob | null>(null);
  function accepted(job: TdxJob) {
    if (!intent.current || job.request_id !== intent.current) return;
    setReceipt(job);
    setNotice("");
    setConfirmed(false);
    jobs.refresh();
  }
  const status = useVisiblePolling(
    (signal) => call<Status>(transport, "/status", signal),
    [transport, generation],
  );
  const jobs = useVisiblePolling(
    (signal) => call<TdxJobList>(transport, "/jobs", signal),
    [transport, generation],
  );
  const open = (id: string) =>
    navigate("collection", {
      ...fields,
      tab: "executions",
      job: id,
      execution_asset: keyOf(TDX_ROSTER),
      execution_schedule: "all",
      schedule: null,
    });
  async function submit() {
    if (
      writing.current ||
      !confirmed ||
      intent.current ||
      pending.blocked ||
      !status.data?.collect ||
      status.stale
    )
      return;
    const id = requestId();
    if (!pending.reserve(id)) return;
    writing.current = true;
    setBusy(true);
    setNotice("");
    intent.current = id;
    try {
      const receipt = await submission.submit(
        id,
        () => call<TdxJob>(transport, "/jobs", undefined, { request_id: id }),
        () => call<TdxJob>(transport, "/jobs/" + id),
        (value) => value.request_id === id,
      );
      accepted(receipt);
    } catch {
      setNotice("刷新回执未核实；保留原请求编号，回查前不重复提交。");
    } finally {
      writing.current = false;
      setBusy(false);
    }
  }
  const retainedJobs = useCollectionRecords([
    ...(receipt ? [receipt] : []),
    ...(jobs.data?.jobs ?? []),
  ]);
  const currentJobs = readableTdxJobs(retainedJobs, jobs.data?.read_errors);
  const tracked = currentJobs.find((j) => j.request_id === pending.id) ?? null;
  const visibleJobs = collectionRecent(currentJobs, pending.id);
  function newIntent() {
    if (!pending.id || !tracked || !tdxCanReopen(tracked) || busy || jobs.stale)
      return;
    try {
      pending.release(pending.id);
    } catch {
      setNotice("本机原请求编号无法核实，未释放意图，请保留原号回查。");
      return;
    }
    intent.current = null;
    submission.reset();
    setConfirmed(false);
    setNotice("");
  }
  return (
    <section
      className="ordinary-query cpi-timeseries"
      aria-label="TDX 基础名册 刷新"
    >
      <h3>{title} · 刷新</h3>
      <CollectionColumns
        briefs={
          <CollectionBriefs>
            {pending.blocked && (
              <p role="alert">本机请求编号无法核实，采集已暂停。</p>
            )}
            {notice && <p role="alert">{notice}</p>}
            {pending.id && !tracked && (
              <>
                <code>{pending.id}</code>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    void call<TdxJob>(transport, "/jobs/" + intent.current)
                      .then(accepted)
                      .catch(() =>
                        setNotice("原请求仍不可核实；请保留编号，不重发。"),
                      )
                  }
                >
                  核实原请求
                </button>
              </>
            )}
            {jobs.busy && !jobs.data && (
              <p role="status">正在读取真实名册作业…</p>
            )}
            {jobs.failure && <p role="alert">作业读取失败，记录待核实。</p>}
            <RecordReadErrors errors={jobs.data?.read_errors} />
            {jobs.data &&
              !jobs.data.jobs.length &&
              !receipt &&
              !jobs.data.read_errors?.length && <p>暂无名册刷新记录。</p>}
            <ol className="execution-brief-list">
              {visibleJobs.map((j) => (
                <li key={j.request_id}>
                  <ExecutionBriefCard
                    id={j.request_id}
                    current={j.request_id === pending.id}
                    state={j.state}
                    onReopen={newIntent}
                    canReopen={!jobs.stale && tdxCanReopen(j)}
                    reopenDisabled={busy || pending.blocked}
                    title={`${title} · ${tdxJobOrigin(j)}`}
                    scope={rosterJobScope(j)}
                    createdAt={j.created_at}
                    result={`${tdxStateLabel[j.state] ?? j.state}${j.classification ? ` · ${j.classification}` : ""}`}
                    onSelect={() => open(j.request_id)}
                  />
                </li>
              ))}
            </ol>
          </CollectionBriefs>
        }
      >
        <form
          className="collection-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (status.data?.collect && !status.stale) void submit();
          }}
        >
          <CollectionFormLock locked={busy || !!pending.id}>
            <p>
              采集目标：沪深北 A
              股基础名册。方式：完整刷新三市来源目录；不采集日线。与旧
              action=universe 共用实际实现、作业锁及发布。
            </p>
            <label>
              采集方式
              <select
                value="refresh"
                disabled={busy || !!intent.current}
                onChange={() => {}}
              >
                <option value="refresh">完整刷新三市名册</option>
              </select>
            </label>
            <p>
              沪深 GetCount/GetCode、北交所 GetBJDirectory
              的原件分别留存；交易所上市/退市与北交所新旧代码证据独立核定。目录刷新不会延长交易所证据有效期，不自动取得已退市全历史名册。
            </p>
            <p>采集范围：深市、沪市、北交所的 A 股来源目录（提交时快照）。</p>
            {status.failure && <p role="alert">名册采集资格读取失败。</p>}
            {status.data && !status.data.collect && (
              <p role="status">当前采集能力未启用。</p>
            )}
            <details>
              <summary>当前名册证据</summary>
              {status.data && <RosterFacts value={status.data} />}
            </details>
            <label className="cpi-collection-confirm">
              <input
                type="checkbox"
                checked={confirmed}
                disabled={busy || !!intent.current}
                onChange={(e) => setConfirmed(e.target.checked)}
              />
              我确认刷新三市名册到开发测试库
            </label>
            <button
              className="primary"
              disabled={
                busy ||
                !!pending.id ||
                pending.blocked ||
                !confirmed ||
                !status.data?.collect ||
                status.stale
              }
              type="submit"
            >
              提交采集任务
            </button>

            <p>交易日北京时间 09:00 刷新三市目录；本表单不会改变周期策略。</p>
          </CollectionFormLock>
        </form>
      </CollectionColumns>
    </section>
  );
}
export const TDX_ROSTER_FAMILY: RuntimeFamily = {
  collection: {
    protocol: "roster",
    strategy: { id: "tdx-roster-auto", path: "/api/r5/tdx/daily/strategy" },
    path: "/api/r5/tdx/roster/jobs",
    resumePath: "/api/r5/tdx/roster/jobs/resume",
  },
  asset: TDX_ROSTER,
  title,
  Query: TdxRosterQuery,
  ApiHelp: (props) => (
    <TdxApiDocumentation transport={props.transport} roster />
  ),
  Collection: TdxRosterCollection,
  ExecutionDetail: (props) => (
    <TdxExecutionDetail
      {...props}
      familyAsset={TDX_ROSTER}
      apiPrefix={prefix}
      familyTitle={title}
    />
  ),
  async readExecutions(transport, signal) {
    const data = await call<TdxJobList>(transport, "/jobs", signal);
    return recordsWithReadErrors(
      data.jobs.map((j) => ({
        id: j.request_id,
        facts: j,
        createdAt: j.created_at,
        title: `${title} · ${tdxJobOrigin(j)}`,
        search: `${title} ${j.request_id} ${j.state}`,
        schedule: j.origin === "periodic" ? "tdx-roster-auto" : undefined,
        scope: rosterJobScope(j),
        result: `${tdxStateLabel[j.state] ?? j.state} · 来源请求 ${j.provider_requests}`,
      })),
      data.read_errors,
    );
  },
  readPeriodic: readStockPeriodicStrategy,
  periodic(value, props, refresh) {
    const facts = value as
      | Awaited<ReturnType<typeof readStockPeriodicStrategy>>
      | TdxStrategy;
    const data =
      "strategy" in facts ? facts : { strategy: facts, status: null };
    const { strategy } = data;
    return {
      title: `${title} · 盘前目录刷新`,
      row: {
        id: "tdx-roster-auto",
        search: `${title} 09:00`,
        cells: [
          <span className="strategy-target">{title}</span>,
          <TdxStockPeriodicControl
            data={data}
            props={props}
            refresh={refresh}
            assetTitle={title}
            nextAt={strategy.roster_facts?.next_scheduled_at}
            assetCapability={strategy.roster_facts?.capability_enabled}
          />,
          <TdxPeriodicData
            period={strategy.roster_facts?.latest_data_period}
            lastSuccess={strategy.roster_facts?.last_successful_collection_at}
          />,
        ],
      },
      refresh,
      detail: (
        <section aria-label="TDX 名册 周期详情">
          <TdxStrategyBlock strategy={strategy} />
          <dl>
            <Fact name="共用策略自动采集意图">
              {(strategy.configured_enabled ?? strategy.enabled)
                ? "已开启"
                : "已暂停"}
            </Fact>
            <Fact name="名册采集能力">
              {strategy.roster_facts?.capability_enabled === true
                ? "已启用"
                : strategy.roster_facts?.capability_enabled === false
                  ? "未启用"
                  : "待核实"}
            </Fact>
          </dl>
          <p>
            最近成功采集：
            {formatBeijingTime(
              strategy.roster_facts?.last_successful_collection_at,
              "未核实",
            )}
          </p>
          <p>
            09:00 Asia/Shanghai 刷新三市行情目录。15:35
            日线复用当日已完成的目录作业；错过早盘时先补目录。上市、停牌和正式更名以交易所对应日期的证据为准。
          </p>
        </section>
      ),
    };
  },
};
