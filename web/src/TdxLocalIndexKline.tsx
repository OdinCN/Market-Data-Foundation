import { useEffect, useRef, useState } from "react";
import {
  CompactTable,
  HttpExchangePanel,
  RequestPreview,
} from "./CpiQueryDetails";
import { requestCpiJson, type CpiHttpExchange } from "./cpiTimeSeriesApi";
import {
  DailyDateRange,
  HistoryCutoffFields,
  QueryPagination,
  QueryResultTabs,
} from "./DailyFormControls";
import {
  beijingInputToIso,
  beijingInstantKey,
  formatBeijingTime,
  toBeijingIso,
} from "./beijingTime";
import type { FamilyProps, RuntimeAssetReader } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";

const queryPath = "/api/r5/tdx/index/kline/query";
const pickerPath = "/api/r5/tdx/index/roster/picker";
const title = "指数原生 K 线";
const modes = [
  { value: "range", label: "日期区间" },
  { value: "latest", label: "最新一期" },
  { value: "cross-section", label: "指定交易日截面" },
] as const;
type Mode = (typeof modes)[number]["value"];
type Period = "1d" | "1w";
type WeeklySource = "auto" | "native";
type Publication = {
  snapshot_id: string | null;
  coverage_snapshot_id: string | null;
  as_of: string;
};
type Member = {
  official_id: string;
  official_code: string;
  official_name: string;
};
type Picker = Publication & {
  rows: Member[];
};
type Bar = {
  official_id: string;
  official_code?: string | null;
  official_name?: string | null;
  security_id: string;
  date: string;
  open: number | string | null;
  high: number | string | null;
  low: number | string | null;
  close: number | string | null;
  volume: number | string | null;
  amount: number | string | null;
  units?: string | null;
  week_start?: string | null;
  week_end?: string | null;
  source_date?: string | null;
  is_complete?: boolean | null;
  source_mode?: "derived_daily" | "native_retained";
};
type Result = Publication & {
  period: Period;
  rows: Bar[];
  offset: number;
  total: number;
  limit: number;
  next_offset: number | null;
  provider_requests: number;
  coverage_status: string;
  coverage_reason?: string | null;
  coverage_start?: string | null;
  coverage_end?: string | null;
  missing_windows?: { start: string; end: string; slots: number }[];
  projection_state?: "ready" | "missing_or_stale" | "unbound";
  projection_version?: string;
};

const coverageStatuses: Record<string, string> = {
  complete: "本地覆盖完整",
  partial: "本地覆盖部分可用",
  empty: "本地无符合条件的 K 线",
};
const coverageReasons: Record<string, string> = {
  calendar_coverage_unknown: "交易日历覆盖待核实",
  session_not_closed: "交易时段尚未结束",
  uncovered_slots: "部分交易时段缺少本地行情",
  verified_empty: "已核实范围内无符合条件的行情",
  LOCAL_OBSERVATIONS_ONLY: "仅覆盖当时已准入的行情路线",
  PARTIAL: "部分已准入路线日线不完整",
};

function publicationMatches(
  data: Publication,
  params: URLSearchParams,
  snapshotField: string,
) {
  const cutoff = beijingInstantKey(data.as_of);
  return (
    !!cutoff &&
    (!params.has("as_of") ||
      cutoff === beijingInstantKey(params.get("as_of"))) &&
    (!params.has(snapshotField) ||
      data.snapshot_id === params.get(snapshotField)) &&
    (!params.has("coverage_snapshot_id") ||
      data.coverage_snapshot_id === params.get("coverage_snapshot_id"))
  );
}

function setPublication(params: URLSearchParams, data: Publication) {
  if (data.snapshot_id) params.set("catalog_snapshot_id", data.snapshot_id);
  if (data.coverage_snapshot_id)
    params.set("coverage_snapshot_id", data.coverage_snapshot_id);
  params.set("as_of", data.as_of);
}

function ResultFacts({ data }: { data: Result }) {
  const coverage = data.coverage_snapshot_id;
  return (
    <>
      <p role="status">
        {coverageStatuses[data.coverage_status] ?? data.coverage_status}
        {data.coverage_reason &&
          " · " +
            (coverageReasons[data.coverage_reason] ?? data.coverage_reason)}
        {data.coverage_start &&
          data.coverage_end &&
          ` · 覆盖日期 ${data.coverage_start} 至 ${data.coverage_end}`}
      </p>
      {data.projection_state === "missing_or_stale" && (
        <p role="status">本周预计算待刷新，当前显示原生留存。</p>
      )}
      {data.projection_state === "unbound" && (
        <p role="status">预计算刷新尚未接入，当前显示原生留存。</p>
      )}
      <dl>
        <dt>目录快照</dt>
        <dd>{data.snapshot_id ? <code>{data.snapshot_id}</code> : "未提供"}</dd>
        <dt>覆盖证据批次</dt>
        <dd>
          {coverage && coverage !== "none" ? <code>{coverage}</code> : "未提供"}
        </dd>
        <dt>查询截止（北京时间）</dt>
        <dd>{formatBeijingTime(data.as_of)}</dd>
        <dt>来源请求</dt>
        <dd>{data.provider_requests}</dd>
        {data.projection_version && (
          <>
            <dt>派生周线版</dt>
            <dd>
              <code>{data.projection_version}</code>
            </dd>
          </>
        )}
      </dl>
      {data.missing_windows && data.missing_windows.length > 0 && (
        <details>
          <summary>覆盖缺口</summary>
          <CompactTable
            label="K线覆盖缺口"
            headers={["开始", "结束", "缺失时段"]}
            rows={data.missing_windows.map(({ start, end, slots }) => [
              start,
              end,
              slots,
            ])}
          />
        </details>
      )}
    </>
  );
}

function BarTable({
  data,
  member,
}: {
  data: Result;
  member: Member | undefined;
}) {
  const weekly = data.period === "1w";
  return (
    <CompactTable
      label="指数K线结果"
      headers={[
        "官方指数",
        "来源行情身份",
        ...(weekly
          ? ["周开始", "周结束", "来源日期", "周线状态", "周线来源"]
          : ["交易日"]),
        "开盘",
        "最高",
        "最低",
        "收盘",
        "成交量",
        "成交额",
        "单位依据",
      ]}
      rows={data.rows.map((row) => [
        row.official_name ??
          (member?.official_id === row.official_id
            ? member.official_name
            : row.official_id),
        <code>{row.security_id}</code>,
        ...(weekly
          ? [
              row.week_start ?? "—",
              row.week_end ?? "—",
              row.source_date ?? row.date,
              row.is_complete === false
                ? "未完成"
                : row.is_complete
                  ? "已完成"
                  : "—",
              row.source_mode === "derived_daily" ? "日 K 合成" : "原生周 K",
            ]
          : [row.date]),
        row.open ?? "—",
        row.high ?? "—",
        row.low ?? "—",
        row.close ?? "—",
        row.volume ?? "—",
        row.amount ?? "—",
        row.units ?? "—",
      ])}
    />
  );
}

function validDate(date: string) {
  return (
    date >= "1990-01-01" &&
    date <= "2100-12-31" &&
    !!beijingInputToIso(date + "T00:00:00")
  );
}

function Query({ transport, generation, route }: FamilyProps) {
  const [period, setPeriod] = useState<Period>(
    route.fields.get("period") === "1w" ? "1w" : "1d",
  );
  const [mode, setMode] = useState<Mode>("range");
  const [weeklySource, setWeeklySource] = useState<WeeklySource>(
    route.fields.get("weekly_source") === "native" ? "native" : "auto",
  );
  const [search, setSearch] = useState("");
  const [searched, setSearched] = useState("");
  const [selected, setSelected] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [session, setSession] = useState("");
  const routeTime = route.fields.get("as_of") ?? "";
  const [history, setHistory] = useState(Boolean(routeTime));
  const [cutoff, setCutoff] = useState(
    toBeijingIso(routeTime).replace(/\+08:00$/, ""),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<Result | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requested, setRequested] = useState("");
  const [view, setView] = useState("table");
  const active = useRef<AbortController | null>(null);

  const crossSection = mode === "cross-section";
  const asOf = history ? beijingInputToIso(cutoff) : "";
  const validTime = !history || Boolean(asOf);
  const pickerParams = new URLSearchParams({ search: searched, limit: "20" });
  if (asOf) pickerParams.set("as_of", asOf);
  const pickerUrl = pickerPath + "?" + pickerParams;
  const picker = useVisiblePolling(
    async (signal) => {
      const data = await requestCpiJson<Picker>(
        transport,
        pickerUrl,
        { signal },
        60000,
      );
      if (
        !Array.isArray(data.rows) ||
        !publicationMatches(data, pickerParams, "snapshot_id")
      )
        throw Error("tdx_index_picker_scope_mismatch");
      return data;
    },
    [transport, generation, pickerUrl],
    validTime && !crossSection && !!searched,
    undefined,
    false,
  );
  const choices = picker.data;
  const member = !crossSection
    ? choices?.rows.find((row) => row.official_id === selected)
    : undefined;

  const params = new URLSearchParams({
    period,
    mode,
    local_only: "true",
    limit: "50",
    offset: "0",
  });
  if (member && choices) {
    params.set("official_id", member.official_id);
    setPublication(params, choices);
  }
  if (asOf) params.set("as_of", asOf);
  if (period === "1w" && weeklySource === "native") {
    params.set("weekly_source", "native");
  }
  if (mode === "range") {
    params.set("start", start);
    params.set("end", end);
  } else if (crossSection) {
    params.set("date", session);
  }
  const draft = queryPath + "?" + params;
  const invalidDates =
    (mode === "range" &&
      (!validDate(start) || !validDate(end) || start > end)) ||
    (crossSection && !validDate(session));
  const ready =
    validTime &&
    !invalidDates &&
    (crossSection || (!selected && mode === "latest") || !!member);

  useEffect(() => {
    setBusy(false);
    setError("");
    setResult(null);
    setExchange(null);
    setRequested("");
    setView("table");
    return () => active.current?.abort();
  }, [transport, generation, draft, ready]);

  async function read(offset = 0, page = false) {
    if (!ready || busy) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const fields = new URLSearchParams(params);
    fields.set("offset", String(offset));
    if (page && result) setPublication(fields, result);
    const url = queryPath + "?" + fields;
    if (!page) {
      setResult(null);
      setView("table");
    }
    setBusy(true);
    setError("");
    setExchange(null);
    setRequested(url);
    try {
      const data = await requestCpiJson<Result>(
        transport,
        url,
        { signal: controller.signal },
        60000,
        (receipt) => {
          if (!controller.signal.aborted) setExchange(receipt);
        },
      );
      if (
        !publicationMatches(data, fields, "catalog_snapshot_id") ||
        !Array.isArray(data.rows) ||
        data.period !== period ||
        data.offset !== offset ||
        data.provider_requests !== 0 ||
        (member &&
          data.rows.some((row) => row.official_id !== member.official_id))
      )
        throw Error("tdx_index_kline_scope_mismatch");
      if (!controller.signal.aborted) setResult(data);
    } catch (reason) {
      if (!controller.signal.aborted)
        setError(reason instanceof Error ? reason.message : "读取指数K线失败");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return (
    <>
      <div className="field-grid">
        <label>
          周期
          <select
            value={period}
            onChange={(event) => setPeriod(event.target.value as Period)}
          >
            <option value="1d">日K</option>
            <option value="1w">周K</option>
          </select>
        </label>
        <label>
          查询方式
          <select
            value={mode}
            onChange={(event) => setMode(event.target.value as Mode)}
          >
            {modes.map(({ value, label }) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        {period === "1w" && !crossSection && (
          <label>
            周线来源
            <select
              value={weeklySource}
              onChange={(event) =>
                setWeeklySource(event.target.value as WeeklySource)
              }
            >
              <option value="auto">日 K 合成优先</option>
              <option value="native">原生周 K</option>
            </select>
          </label>
        )}
      </div>
      <HistoryCutoffFields
        enabled={history}
        value={cutoff}
        onEnabled={(value) => {
          setHistory(value);
          setSelected("");
        }}
        onChange={(value) => {
          setCutoff(value);
          setSelected("");
        }}
      />
      {history && !validTime && (
        <p role="status">请输入有效的北京时间截止时间。</p>
      )}
      {!crossSection && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (search.trim() === searched) picker.refresh();
            else {
              setSearched(search.trim());
              setSelected("");
            }
          }}
        >
          <div className="field-grid">
            <label>
              查找官方指数
              <input
                maxLength={100}
                placeholder="代码或名称"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
            <label>
              官方指数
              <select
                value={member?.official_id ?? ""}
                onChange={(event) => setSelected(event.target.value)}
              >
                <option value="">
                  {mode === "latest" ? "全部可查询指数" : "请选择官方指数"}
                </option>
                {choices?.rows.map((row) => (
                  <option key={row.official_id} value={row.official_id}>
                    {row.official_code} {row.official_name}（{row.official_id}）
                  </option>
                ))}
              </select>
            </label>
          </div>
          <button disabled={!search.trim() || !validTime || picker.busy}>
            搜索名录
          </button>
          {picker.busy && <p role="status">正在查询官方指数…</p>}
          {picker.failure && <p role="alert">指数名录读取失败，可重试搜索。</p>}
          {choices && !choices.rows.length && (
            <p role="status">未找到匹配的官方指数。</p>
          )}
        </form>
      )}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void read();
        }}
      >
        {mode !== "latest" && (
          <div className="field-grid">
            <DailyDateRange
              start={start}
              end={crossSection ? session : end}
              onStart={setStart}
              onEnd={crossSection ? setSession : setEnd}
              singleDay={crossSection}
            />
          </div>
        )}
        {period === "1w" && mode !== "latest" && (
          <p>按所选日期所在的交易周查询。</p>
        )}
        <button type="submit" className="primary" disabled={!ready || busy}>
          查询数据
        </button>
      </form>
      {(ready || requested) && (
        <RequestPreview request={{ method: "GET", path: requested || draft }} />
      )}
      {busy && <p role="status">正在读取本地指数K线…</p>}
      {error && <p role="alert">{error}</p>}
      {(result || exchange) && (
        <QueryResultTabs label={title} value={view} onChange={setView} />
      )}
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {result && view === "table" && (
        <>
          <ResultFacts data={result} />
          <QueryPagination
            label={title}
            offset={result.offset}
            total={result.total}
            pageSize={result.limit}
            nextOffset={result.next_offset}
            pending={busy}
            onPage={(offset) => void read(offset, true)}
          />
          {!!result.rows.length && <BarTable data={result} member={member} />}
        </>
      )}
    </>
  );
}

function Help() {
  return (
    <>
      <RequestPreview request={{ method: "GET", path: queryPath }} />
      <CompactTable
        label="指数K线查询参数"
        headers={["参数", "说明"]}
        rows={[
          ["period", "1d 为日K，1w 为周K"],
          [
            "mode",
            "range 查询日期区间，latest 查询最新一期，cross-section 查询指定交易日截面",
          ],
          ["official_id", "官方名录身份。日期区间必填，最新一期可留空"],
          ["start, end", "range 模式的开始与结束日期，格式为 YYYY-MM-DD"],
          ["date", "cross-section 模式的日期。周K按该日期所属周查询"],
          ["as_of", "带时区的查询截止时间。历史界面按北京时间输入"],
          [
            "catalog_snapshot_id, coverage_snapshot_id",
            "锁定响应使用的目录快照和覆盖证据批次",
          ],
          ["offset, limit", "结果偏移和页大小"],
          ["local_only", "本工作台固定为 true，只读取已落地的数据"],
          [
            "weekly_source",
            "单指数默认 auto（日 K 合成优先），native 读取已留存原生周 K",
          ],
        ].map(([parameter, detail]) => [<code>{parameter}</code>, detail])}
      />
      <p>
        官方指数选择使用 <code>{pickerPath}</code>。
      </p>
    </>
  );
}

function RouteQuery(props: FamilyProps) {
  const version = props.route.fields.get("version");
  if (version !== null)
    return (
      <p role="alert">
        这个指数 K 线链接包含旧版固定参数 <code>version={version}</code>，
        无法确认它指行情来源版本还是指数目录版本，未执行查询。
        如果确认不需要固定版本，可从链接中只移除 <code>version</code> 后重开。
      </p>
    );
  return <Query key={props.route.fields.get("as_of") ?? ""} {...props} />;
}

export const TDX_LOCAL_INDEX_KLINE_READER: RuntimeAssetReader = {
  asset: { identity: "mdf.market.tdx.index.daily.native", revision: "r1" },
  title,
  historyCutoff: true,
  Query: RouteQuery,
  ApiHelp: Help,
};
