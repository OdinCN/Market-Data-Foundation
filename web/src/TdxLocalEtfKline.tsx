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
  beijingToday,
  formatBeijingTime,
  toBeijingIso,
} from "./beijingTime";
import type { FamilyProps, RuntimeAssetReader } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";

const prefix = "/api/r5/tdx/etf/daily";
const title = "沪深 ETF 原生 K 线";
type Period = "1d" | "1w";
type Pins = {
  as_of: string;
  catalog_version: string;
  version: string | null;
  period: Period;
};
type Member = {
  market: number;
  instrument: string;
  name?: string | null;
  start?: string;
  end?: string;
  identity_evidence?: string;
};
type Picker = Pins & {
  rows: Member[];
  total: number;
  offset: number;
  next_offset: number | null;
  limit: number;
  provider_requests: number;
};
type Bar = Member & {
  trading_day: string;
  open: number | null;
  high: number | null;
  low: number | null;
  close: number | null;
  volume: number | null;
  amount: number | null;
  prices?: Record<string, string | null>;
  volume_lots?: number | null;
  amount_yuan?: string | null;
  economic_units: string;
  native_price_unit?: string | null;
  native_volume_unit?: string | null;
  native_amount_unit?: string | null;
  storage?: "temporary" | "local" | "published" | "persisted" | "derived";
  source_mode?: "derived_daily" | "native_retained";
  version: string | null;
  available_at: string | null;
  snapshot_available_at?: string | null;
  source_event_time?: string;
  week_start?: string;
  week_end?: string;
  source_trading_day?: string;
  received_at?: string | null;
  received_at_raw?: string | null;
  is_final?: boolean | null;
};
type Readthrough = {
  state: string;
  attempted?: boolean;
  requested_weeks?: string[];
  filled_weeks?: string[];
};
type Result = Pins & {
  rows: Bar[];
  total: number;
  offset: number;
  limit: number;
  next_offset: number | null;
  provider_requests: number;
  local_only: boolean;
  readthrough?: Readthrough;
  projection_state?: "ready" | "missing_or_stale" | "unbound";
  projection_version?: string;
  provider_requests_complete?: boolean;
  calendar: {
    open_sessions: number;
    unknown_days: number;
    unclosed_sessions: number;
    closure_reasons: string[] | null;
  } | null;
};
const identity = (row: Member) => `${row.market}:${row.instrument}`;
function matches(data: Pins, params: URLSearchParams) {
  return (
    !!beijingInstantKey(data.as_of) &&
    (!params.has("as_of") ||
      beijingInstantKey(data.as_of) ===
        beijingInstantKey(params.get("as_of"))) &&
    (!params.has("catalog_version") ||
      data.catalog_version === params.get("catalog_version")) &&
    (!params.has("version") || data.version === params.get("version"))
  );
}
function pin(params: URLSearchParams, data: Pins, includeVersion = true) {
  params.set("as_of", data.as_of);
  params.set("catalog_version", data.catalog_version);
  if (includeVersion && data.version) params.set("version", data.version);
}
function validDate(value: string) {
  return (
    value >= "1990-01-01" &&
    value <= "2100-12-31" &&
    !!beijingInputToIso(value + "T00:00:00")
  );
}
function recentWeekRange(start: string, end: string) {
  if (!validDate(start) || !validDate(end) || start > end) return false;
  const today = beijingToday();
  const date = new Date(today + "T00:00:00Z");
  date.setUTCDate(date.getUTCDate() - ((date.getUTCDay() + 6) % 7) - 28);
  return start >= date.toISOString().slice(0, 10) && end <= today;
}

function sourceStatus(receipt: Readthrough) {
  switch (receipt.state) {
    case "FILLED":
    case "PARTIAL": {
      const filled =
        Array.isArray(receipt.filled_weeks) &&
        receipt.filled_weeks.every((day) => typeof day === "string")
          ? receipt.filled_weeks.length
          : null;
      const requested =
        Array.isArray(receipt.requested_weeks) &&
        receipt.requested_weeks.every((day) => typeof day === "string")
          ? receipt.requested_weeks.length
          : null;
      return typeof filled === "number" && typeof requested === "number"
        ? "临时补取 " +
            filled +
            " / " +
            requested +
            " 周" +
            (filled < requested ? "，部分缺口待补" : "")
        : receipt.state === "PARTIAL"
          ? "部分临时补取可用，缺口待补"
          : "本次返回临时回源观测";
    }
    case "NO_QUOTE":
      return "本次未取得可用周线，缺口待补";
    case "SOURCE_FAILED":
      return "临时回源失败，缺口待补";
    case "CAPACITY":
      return "临时回源容量受限，缺口待补";
    case "NOT_NEEDED":
      return "本地已有符合条件的周线";
    default:
      return "回源回执已返回";
  }
}

function Query({ transport, generation, route, navigate }: FamilyProps) {
  const routeCutoff = route.fields.get("as_of") ?? "";
  const [period, setPeriod] = useState<Period>(
    route.fields.get("period") === "1w" ? "1w" : "1d",
  );
  const [mode, setMode] = useState("range");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [day, setDay] = useState("");
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  const [selected, setSelected] = useState("");
  const [history, setHistory] = useState(!!routeCutoff);
  const [cutoff, setCutoff] = useState(
    toBeijingIso(routeCutoff).replace(/\+08:00$/, ""),
  );
  const [routeVersion, setRouteVersion] = useState(
    route.fields.get("version") ?? "",
  );
  const [order, setOrder] = useState("desc");
  const [picker, setPicker] = useState<Picker | null>(null);
  const [pickerBusy, setPickerBusy] = useState(false);
  const [pickerError, setPickerError] = useState("");
  const [result, setResult] = useState<Result | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requested, setRequested] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState("table");
  const [sourceScope, setSourceScope] = useState("");
  const active = useRef<AbortController | null>(null);
  const picking = useRef<AbortController | null>(null);
  useEffect(() => {
    setHistory(!!routeCutoff);
    setCutoff(toBeijingIso(routeCutoff).replace(/\+08:00$/, ""));
    setRouteVersion(route.fields.get("version") ?? "");
    setSelected("");
    setPicker(null);
  }, [routeCutoff, route.fields.get("version")]);
  const asOf = history ? beijingInputToIso(cutoff) : "";
  const validTime = !history || !!asOf;
  const member =
    mode === "range"
      ? picker?.rows.find((row) => identity(row) === selected)
      : undefined;
  const eligibleSourceScope =
    period === "1w" &&
    member &&
    !history &&
    !routeCutoff &&
    !routeVersion &&
    !route.fields.get("version") &&
    recentWeekRange(start, end)
      ? [identity(member), start, end].join("/")
      : "";
  const sourceEnabled =
    !!eligibleSourceScope && sourceScope === eligibleSourceScope;

  useEffect(() => {
    if (sourceScope && sourceScope !== eligibleSourceScope) setSourceScope("");
  }, [eligibleSourceScope, sourceScope]);

  const params = new URLSearchParams({
    period,
    local_only: sourceEnabled ? "false" : "true",
    order,
    limit: "50",
    offset: "0",
  });
  if (
    period === "1w" &&
    mode !== "cross" &&
    !sourceEnabled &&
    route.fields.get("weekly_source") === "native"
  )
    params.set("weekly_source", "native");
  if (asOf) params.set("as_of", asOf);
  if (routeVersion) params.set("version", routeVersion);
  if (member && picker) {
    params.set("market", String(member.market));
    params.set("instrument", member.instrument);
    if (!sourceEnabled) pin(params, picker, period !== "1w" || !!routeVersion);
  }
  if (mode === "range") {
    params.set("start", start);
    params.set("end", end);
  }
  if (mode === "cross") {
    params.set("start", day);
    params.set("end", day);
  }
  const ready =
    validTime &&
    (mode === "cross"
      ? validDate(day)
      : mode === "latest" ||
        (!!member && validDate(start) && validDate(end) && start <= end));
  const draft = prefix + "/query?" + params;
  const rosterCutoff = result?.as_of ?? (member ? picker?.as_of : asOf);
  const rosterVersion =
    result?.catalog_version ?? (member ? picker?.catalog_version : undefined);
  useEffect(() => {
    active.current?.abort();
    setBusy(false);
    setResult(null);
    setExchange(null);
    setRequested("");
    setError("");
    setView("table");
    return () => active.current?.abort();
  }, [transport, generation, draft, ready]);
  useEffect(() => () => picking.current?.abort(), []);
  useEffect(() => {
    picking.current?.abort();
    setPicker(null);
    setSelected("");
    setPickerBusy(false);
    setPickerError("");
  }, [transport, generation, period, asOf, history, routeVersion]);
  async function find(offset = 0, page = false) {
    if (!validTime || pickerBusy) return;
    picking.current?.abort();
    const controller = new AbortController();
    picking.current = controller;
    const fields = new URLSearchParams({
      period,
      search: page ? term : search.trim(),
      limit: "50",
      offset: String(offset),
    });
    if (asOf) fields.set("as_of", asOf);
    if (routeVersion) fields.set("version", routeVersion);
    if (page && picker) pin(fields, picker);
    setPickerBusy(true);
    setPickerError("");
    try {
      const data = await requestCpiJson<Picker>(
        transport,
        prefix + "/instruments?" + fields,
        { signal: controller.signal },
        60000,
      );
      if (
        !matches(data, fields) ||
        data.period !== period ||
        !Array.isArray(data.rows) ||
        data.provider_requests !== 0 ||
        data.offset !== offset
      )
        throw Error("tdx_etf_picker_scope_mismatch");
      if (!controller.signal.aborted) {
        setPicker(data);
        setSelected("");
        if (!page) setTerm(search.trim());
      }
    } catch (reason) {
      if (!controller.signal.aborted)
        setPickerError(
          reason instanceof Error ? reason.message : "名录读取失败",
        );
    } finally {
      if (!controller.signal.aborted) setPickerBusy(false);
    }
  }
  async function read(offset = 0, page = false) {
    if (!ready || busy) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const fields = new URLSearchParams(params);
    fields.set("offset", String(offset));
    if (page && result) {
      fields.set("local_only", "true");
      pin(fields, result);
    }
    const sourceRequested = fields.get("local_only") === "false";
    const url = prefix + "/query?" + fields;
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
        !matches(data, fields) ||
        data.period !== period ||
        data.offset !== offset ||
        !Array.isArray(data.rows) ||
        !Number.isSafeInteger(data.provider_requests) ||
        data.provider_requests < 0 ||
        (!sourceRequested &&
          (data.provider_requests !== 0 || data.local_only !== true)) ||
        (sourceRequested &&
          (data.provider_requests !== 0 || data.local_only !== true) &&
          typeof data.readthrough?.state !== "string") ||
        data.rows.some(
          (row) =>
            row.storage === "temporary" &&
            (!sourceRequested ||
              data.provider_requests === 0 ||
              row.version != null ||
              row.available_at != null ||
              row.snapshot_available_at != null ||
              !(row.received_at_raw || row.received_at)),
        ) ||
        (member && data.rows.some((row) => identity(row) !== identity(member)))
      )
        throw Error("tdx_etf_kline_scope_mismatch");
      if (!controller.signal.aborted) setResult(data);
    } catch (reason) {
      if (!controller.signal.aborted)
        setError(reason instanceof Error ? reason.message : "ETF K线读取失败");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return (
    <>
      <p>默认读取本地发布。近期单标周线范围可请求临时补取。</p>
      <button
        onClick={() =>
          navigate("assets", {
            asset: "mdf.market.tdx.etf.directory",
            asset_revision: "r1",
            ...(rosterCutoff ? { as_of: rosterCutoff } : {}),
            ...(rosterVersion && rosterVersion !== "none"
              ? { version: rosterVersion }
              : {}),
          })
        }
      >
        查看同截止基金名录
      </button>
      <div className="field-grid">
        <label>
          周期
          <select
            value={period}
            onChange={(event) => {
              setPeriod(event.target.value as Period);
              if (mode === "latest") setMode("range");
              setRouteVersion("");
            }}
          >
            <option value="1d">日K</option>
            <option value="1w">周K</option>
          </select>
        </label>
        <label>
          查询方式
          <select
            value={mode}
            onChange={(event) => setMode(event.target.value)}
          >
            <option value="range">标的历史区间</option>
            <option value="cross">单日／单周横截面</option>
            {period === "1d" && <option value="latest">最近留存日截面</option>}
          </select>
        </label>
        <label>
          顺序
          <select
            value={order}
            onChange={(event) => setOrder(event.target.value)}
          >
            <option value="desc">日期倒序</option>
            <option value="asc">日期正序</option>
          </select>
        </label>
      </div>
      <HistoryCutoffFields
        enabled={history}
        value={cutoff}
        onEnabled={(value) => {
          setHistory(value);
          setRouteVersion("");
        }}
        onChange={(value) => {
          setCutoff(value);
          setRouteVersion("");
        }}
      />
      {history && !validTime && (
        <p role="status">请输入有效的北京时间截止时间。</p>
      )}
      {mode === "range" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void find();
          }}
        >
          <div className="field-grid">
            <label>
              查找 ETF
              <input
                value={search}
                maxLength={100}
                placeholder="代码或同截止名录名称"
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
            <label>
              ETF 标的
              <select
                value={member ? selected : ""}
                onChange={(event) => setSelected(event.target.value)}
              >
                <option value="">请选择市场和代码</option>
                {picker?.rows.map((row) => (
                  <option key={identity(row)} value={identity(row)}>
                    {row.market === 1 ? "SH" : "SZ"} {row.instrument}{" "}
                    {row.name ?? "历史留存身份"}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <button disabled={!validTime || pickerBusy}>搜索名录与留存</button>
          {pickerBusy && <p role="status">正在读取标的…</p>}
          {pickerError && <p role="alert">{pickerError}</p>}
          {picker && (
            <>
              <QueryPagination
                label="ETF标的"
                offset={picker.offset}
                total={picker.total}
                pageSize={picker.limit}
                nextOffset={picker.next_offset}
                pending={pickerBusy}
                onPage={(offset) => void find(offset, true)}
              />
              {!picker.rows.length && (
                <p role="status">同截止未找到本地标的。</p>
              )}
            </>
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
          <DailyDateRange
            start={start}
            end={mode === "cross" ? day : end}
            onStart={setStart}
            onEnd={mode === "cross" ? setDay : setEnd}
            singleDay={mode === "cross"}
          />
        )}
        {period === "1w" && (
          <>
            <p>周内日期映射相同原生周；保留未收周，不从日线重算。</p>
            <label className="cpi-history-toggle">
              <input
                type="checkbox"
                checked={sourceEnabled}
                disabled={!eligibleSourceScope || busy}
                onChange={(event) =>
                  setSourceScope(
                    event.target.checked ? eligibleSourceScope : "",
                  )
                }
              />
              <span>允许近期周线临时回源</span>
            </label>
            <p className="small">
              {eligibleSourceScope
                ? "临时观测仅用于本次查询，取数以服务端回执为准。"
                : "选择最近五个自然周内的单标区间可启用。历史、指定版本和横截面读取本地。"}
            </p>
          </>
        )}
        <button type="submit" className="primary" disabled={!ready || busy}>
          查询数据
        </button>
      </form>
      {(ready || requested) && (
        <RequestPreview request={{ method: "GET", path: requested || draft }} />
      )}
      {busy && (
        <p role="status">
          {sourceEnabled
            ? "正在查询 ETF 周线，允许临时补取…"
            : "正在读取本地 ETF K线…"}
        </p>
      )}
      {error && <p role="alert">{error}</p>}
      {(result || exchange) && (
        <QueryResultTabs label={title} value={view} onChange={setView} />
      )}
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {result && view === "table" && (
        <>
          <p role="status">
            {result.projection_state === "ready"
              ? "本地派生周截面"
              : result.projection_state === "missing_or_stale"
                ? "本周预计算待刷新，当前显示原生留存"
                : result.projection_state === "unbound"
                  ? "预计算刷新尚未接入，当前显示原生留存"
                  : result.readthrough
                    ? sourceStatus(result.readthrough)
                    : sourceEnabled
                      ? "本次按本地返回"
                      : result.rows.length
                        ? "本地留存观测；范围完整性未核实"
                        : "本地缺口：没有符合条件的已发布行情"}{" "}
            · 来源请求{" "}
            {result.provider_requests_complete === false
              ? result.provider_requests > 0
                ? "至少 " + result.provider_requests + "（计数未完整核实）"
                : "计数未完整核实"
              : result.provider_requests}
          </p>
          <p>
            {result.local_only ? "截止" : "本地截止"}{" "}
            {formatBeijingTime(result.as_of)} · 名录版本{" "}
            <code>{result.catalog_version}</code> ·{" "}
            {period === "1w" ? "本地周发布版本" : "限定发布版本"}{" "}
            <code>
              {result.projection_version ??
                result.version ??
                (period === "1w" ? "未发布" : "跨发布，见逐行版本")}
            </code>
          </p>
          {result.calendar && (
            <p>
              日历开市 {result.calendar.open_sessions} 天 · 日历待核实{" "}
              {result.calendar.unknown_days} 天 · 未收时段{" "}
              {result.calendar.unclosed_sessions} · 休市依据{" "}
              {(result.calendar.closure_reasons ?? []).join("、") || "无"}
            </p>
          )}
          {result.local_only && (
            <QueryPagination
              label={title}
              offset={result.offset}
              total={result.total}
              pageSize={result.limit}
              nextOffset={result.next_offset}
              pending={busy}
              onPage={(offset) => void read(offset, true)}
            />
          )}
          {!!result.rows.length && (
            <CompactTable
              label="ETF K线结果"
              headers={[
                "市场＋代码",
                "名称（同截止）",
                ...(period === "1w"
                  ? ["周开始", "周结束", "来源日期", "周状态", "数据来源"]
                  : ["交易日"]),
                "开盘（元）",
                "最高（元）",
                "最低（元）",
                "收盘（元）",
                "成交量（手）",
                "成交额（元）",
                "单位依据",
                "行版本",
                "可用时点",
                ...(period === "1w" ? ["发布时点", "来源接收"] : ["来源时点"]),
              ]}
              rows={result.rows.map((row) => [
                `${row.market === 1 ? "SH" : "SZ"} ${row.instrument}`,
                row.name ?? "未核实",
                ...(period === "1w"
                  ? [
                      row.week_start ?? "—",
                      row.week_end ?? "—",
                      row.source_trading_day ?? "—",
                      row.is_final === true
                        ? "已收周"
                        : row.is_final === false
                          ? "未收周"
                          : "待核实",
                      row.source_mode === "derived_daily"
                        ? "日 K 合成"
                        : row.storage === "temporary"
                          ? "临时回源"
                          : "原生周 K",
                    ]
                  : [row.trading_day]),
                ...["open", "high", "low", "close"].map(
                  (key) => row.prices?.[key] ?? "未核实",
                ),
                row.volume_lots ?? "未核实",
                row.amount_yuan ?? "未核实",
                row.economic_units,
                <code>
                  {row.version ??
                    (row.storage === "temporary" ? "临时，未发布" : "未记录")}
                </code>,
                formatBeijingTime(row.available_at),
                ...(period === "1w"
                  ? [
                      formatBeijingTime(row.snapshot_available_at),
                      row.received_at_raw ?? formatBeijingTime(row.received_at),
                    ]
                  : [row.source_event_time ?? "未提供"]),
              ])}
            />
          )}
        </>
      )}
    </>
  );
}
function Help({ transport, generation }: FamilyProps) {
  const help = useVisiblePolling(
    (signal) =>
      requestCpiJson<{
        query_parameters: Record<string, string>;
        boundaries: string[];
        readthrough_enabled?: boolean;
      }>(transport, prefix + "/help", { signal }, 60000),
    [transport, generation],
    true,
    undefined,
    false,
  );
  return (
    <>
      <RequestPreview request={{ method: "GET", path: prefix + "/query" }} />
      {help.busy && <p role="status">正在读取 API 说明…</p>}
      {help.failure && (
        <>
          <p role="alert">API 说明读取失败。</p>
          <button onClick={help.refresh}>重试 API 说明</button>
        </>
      )}
      {help.data && (
        <>
          {typeof help.data.readthrough_enabled === "boolean" && (
            <p>
              {help.data.readthrough_enabled
                ? "本服务已装配 ETF 周线临时回源。"
                : "本服务当前提供 ETF 周线本地查询。"}
            </p>
          )}
          <CompactTable
            label="ETF K线查询参数"
            headers={["参数", "说明"]}
            rows={Object.entries(help.data.query_parameters)}
          />
          {help.data.boundaries.map((text) => (
            <p key={text}>{text}</p>
          ))}
        </>
      )}
    </>
  );
}
export const TDX_LOCAL_ETF_KLINE_READER: RuntimeAssetReader = {
  asset: { identity: "mdf.market.tdx.etf.daily.native", revision: "r1" },
  title,
  historyCutoff: true,
  Query,
  ApiHelp: Help,
};
