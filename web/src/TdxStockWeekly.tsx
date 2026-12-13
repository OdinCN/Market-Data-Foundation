import { useLayoutEffect, useRef, useState } from "react";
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
import type { FamilyProps } from "./RuntimeFamily";
import { tdxLatestClosedDay } from "./TdxDailyWorkbench";
import { useVisiblePolling } from "./useVisiblePolling";

const title = "沪深北 A 股周 K 线";
const prefix = "/api/r5/tdx/stock/weekly";
const queryPath = "/api/r5/tdx/daily/query";
const markets = ["深市", "沪市", "北交所"];
type Mode = "range" | "latest" | "cross";
type WeeklySource = "auto" | "native";
type Pins = {
  as_of: string;
  version: string | null;
  period: "1w";
};
type Member = {
  market: number;
  instrument: string;
  code?: string | null;
  name?: string | null;
  start?: string | null;
  end?: string | null;
};
type Page<T> = Pins & {
  rows: T[];
  total: number;
  offset: number;
  next_offset: number | null;
  limit: number;
  provider_requests: number;
};
type Picker = Page<Member>;
type NativeValue = number | string | null;
type Bar = Member & {
  trading_day: string;
  source_trading_day?: string | null;
  week_start?: string | null;
  week_end?: string | null;
  is_final?: boolean | null;
  is_complete?: boolean | null;
  bar_state?: string | null;
  source?: string | null;
  coverage_state?: string | null;
  received_at?: string | null;
  received_at_raw?: string | null;
  first_available_at?: string | null;
  available_at?: string | null;
  snapshot_available_at?: string | null;
  version?: string | null;
  open?: NativeValue;
  high?: NativeValue;
  low?: NativeValue;
  close?: NativeValue;
  volume?: NativeValue;
  amount?: NativeValue;
  prices?: Record<string, NativeValue>;
  price_unit?: string | null;
  volume_lots?: NativeValue;
  amount_yuan?: NativeValue;
  native_price_unit?: string | null;
  native_volume_unit?: string | null;
  native_amount_unit?: string | null;
};
type Result = Page<Bar> & {
  local_only: boolean;
  coverage?: { state?: string } | null;
};

const identity = (row: Member) => String(row.market) + ":" + row.instrument;

function dateIsValid(date: string) {
  return (
    date >= "1990-01-01" &&
    date <= "2100-12-31" &&
    Boolean(beijingInputToIso(date + "T00:00:00"))
  );
}

function pinsMatch(data: Pins, params: URLSearchParams) {
  const cutoff = beijingInstantKey(data.as_of);
  return (
    data.period === "1w" &&
    Boolean(cutoff) &&
    (!params.has("as_of") ||
      cutoff === beijingInstantKey(params.get("as_of"))) &&
    (!params.has("version") || data.version === params.get("version"))
  );
}

function BarEvidence({ row }: { row: Bar }) {
  const nativeFields = [
    ["OPEN", row.open, row.native_price_unit],
    ["HIGH", row.high, row.native_price_unit],
    ["LOW", row.low, row.native_price_unit],
    ["CLOSE", row.close, row.native_price_unit],
    ["VOLUME", row.volume, row.native_volume_unit],
    ["AMOUNT", row.amount, row.native_amount_unit],
  ] as const;
  return (
    <details>
      <summary>
        {row.source === "derived_daily" ? "派生字段与来源" : "原生字段与来源"}
      </summary>
      <dl className="fact">
        {nativeFields.map(([label, value, unit]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>
              {value ?? "未提供"}
              {unit ? " · " + unit : ""}
            </dd>
          </div>
        ))}
        <div>
          <dt>周发布</dt>
          <dd>{row.version ?? "未提供"}</dd>
        </div>
        <div>
          <dt>首次可用</dt>
          <dd>
            {formatBeijingTime(row.first_available_at ?? row.available_at)}
          </dd>
        </div>
        <div>
          <dt>发布可用</dt>
          <dd>
            {formatBeijingTime(row.snapshot_available_at ?? row.available_at)}
          </dd>
        </div>
        <div>
          <dt>接收时间</dt>
          <dd>{formatBeijingTime(row.received_at)}</dd>
        </div>
        {row.received_at_raw && (
          <div>
            <dt>来源原始接收时间</dt>
            <dd>{row.received_at_raw}</dd>
          </div>
        )}
      </dl>
    </details>
  );
}

function weekSource(source: string | null | undefined) {
  if (source === "derived_daily") return "本地日 K 合成";
  if (source === "derived_weekly_projection") return "本地预计算周表";
  if (source === "native_weekly_retained" || !source) return "留存原生周 K";
  return source;
}

function weekState(row: Bar) {
  if (row.coverage_state === "NO_TRADES") return "整周无成交";
  if (row.coverage_state === "MISSING_DAILY_SESSIONS") return "日 K 有缺口";
  const final = row.is_final ?? row.is_complete;
  if (final === false) return "未收周";
  if (final === true) return "已收周";
  return row.bar_state ?? "未核实";
}

function Bars({ data }: { data: Result }) {
  return (
    <CompactTable
      label="股票周K结果"
      headers={[
        "市场",
        "股票代码",
        "周开始",
        "周结束",
        "来源交易日",
        "周线状态",
        "数据来源",
        "开盘",
        "最高",
        "最低",
        "收盘",
        "价格单位",
        "成交量（手）",
        "成交额（元）",
        "证据",
      ]}
      rows={data.rows.map((row) => [
        markets[row.market],
        row.name ? row.instrument + " · " + row.name : row.instrument,
        row.week_start ?? "—",
        row.week_end ?? "—",
        row.source_trading_day ?? row.trading_day,
        weekState(row),
        weekSource(row.source),
        row.prices?.open ?? "—",
        row.prices?.high ?? "—",
        row.prices?.low ?? "—",
        row.prices?.close ?? "—",
        row.price_unit ?? "未核实",
        row.volume_lots ?? "—",
        row.amount_yuan ?? "—",
        <BarEvidence row={row} />,
      ])}
    />
  );
}

export function TdxStockWeeklyQuery({
  transport,
  generation,
  route,
}: FamilyProps) {
  const routeTime = route.fields.get("as_of") ?? "";
  const version = route.fields.get("version");
  const [mode, setMode] = useState<Mode>("range");
  const [source, setSource] = useState<WeeklySource>(
    route.fields.get("weekly_source") === "native" ? "native" : "auto",
  );
  const [market, setMarket] = useState("all");
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  const [selected, setSelected] = useState("");
  const [first, setFirst] = useState<string | null>(null);
  const [last, setLast] = useState<string | null>(null);
  const [crossDay, setCrossDay] = useState<string | null>(null);
  const [order, setOrder] = useState("desc");
  const [limit, setLimit] = useState("50");
  const [history, setHistory] = useState(Boolean(routeTime));
  const [cutoff, setCutoff] = useState(
    toBeijingIso(routeTime).replace(/\+08:00$/, ""),
  );
  const [pickerPage, setPickerPage] = useState<{
    offset: number;
    asOf: string;
  } | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requested, setRequested] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState("table");
  const active = useRef<AbortController | null>(null);

  function resetStock() {
    setSelected("");
    setFirst(null);
    setLast(null);
    setPickerPage(null);
  }

  const cross = mode === "cross";
  const asOf = history ? beijingInputToIso(cutoff) : "";
  const validTime = !history || Boolean(asOf);
  const pickerFields = new URLSearchParams({
    search: term,
    limit: "50",
    offset: String(pickerPage?.offset ?? 0),
  });
  if (market !== "all") pickerFields.set("market", market);
  const pickerCutoff = pickerPage?.asOf ?? asOf;
  if (pickerCutoff) pickerFields.set("as_of", pickerCutoff);
  if (version) pickerFields.set("version", version);
  else if (source === "auto") pickerFields.set("source", "daily");
  const pickerPath = prefix + "/instruments?" + pickerFields;
  const picker = useVisiblePolling(
    async (signal) => {
      const data = await requestCpiJson<Picker>(
        transport,
        pickerPath,
        { signal },
        60000,
      );
      if (
        !pinsMatch(data, pickerFields) ||
        data.offset !== Number(pickerFields.get("offset")) ||
        !Array.isArray(data.rows) ||
        data.provider_requests !== 0 ||
        (market !== "all" &&
          data.rows.some((row) => String(row.market) !== market))
      )
        throw Error("tdx_stock_weekly_picker_scope_mismatch");
      return data;
    },
    [transport, generation, pickerPath],
    validTime && !cross,
    undefined,
    false,
  );
  const members = picker.data?.rows ?? [];
  const member = selected
    ? members.find((row) => identity(row) === selected)
    : members[0];
  const start = first ?? member?.start ?? "";
  const end = last ?? member?.end ?? "";
  const fallbackDay = asOf
    ? toBeijingIso(asOf).slice(0, 10)
    : tdxLatestClosedDay();
  const day = crossDay ?? fallbackDay;
  const params = new URLSearchParams({
    period: "1w",
    order,
    limit,
    offset: "0",
    local_only: "true",
  });
  const queryCutoff = (!cross && picker.data?.as_of) || asOf;
  if (queryCutoff) params.set("as_of", queryCutoff);
  if (version) params.set("version", version);
  else if (source === "native") params.set("weekly_source", "native");
  if (!cross && member) {
    params.set("market", String(member.market));
    params.set("instrument", member.instrument);
  }
  if (cross) {
    if (market !== "all") params.set("market", market);
    params.set("day", day);
  } else if (mode === "range") {
    params.set("start", start);
    params.set("end", end);
  } else {
    params.set("latest", "true");
  }
  const ready =
    validTime &&
    (cross
      ? dateIsValid(day)
      : Boolean(member) &&
        (mode === "latest" ||
          (dateIsValid(start) && dateIsValid(end) && start <= end)));
  const draft = queryPath + "?" + params;

  // Cancel the old query scope before the updated form accepts a new submit.
  useLayoutEffect(() => {
    active.current?.abort();
    setBusy(false);
    setError("");
    setResult(null);
    setExchange(null);
    setRequested("");
    setView("table");
    return () => active.current?.abort();
  }, [transport, generation, draft, ready]);

  async function read(offset = 0, paging = false) {
    if (!ready || busy) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const fields = new URLSearchParams(params);
    fields.set("offset", String(offset));
    if (paging && result) fields.set("as_of", result.as_of);
    const path = queryPath + "?" + fields;
    setBusy(true);
    setError("");
    setExchange(null);
    setRequested(path);
    if (!paging) {
      setResult(null);
      setView("table");
    }
    try {
      const data = await requestCpiJson<Result>(
        transport,
        path,
        { signal: controller.signal },
        60000,
        (receipt) => {
          if (!controller.signal.aborted) setExchange(receipt);
        },
      );
      if (
        !pinsMatch(data, fields) ||
        data.offset !== offset ||
        data.local_only !== true ||
        data.provider_requests !== 0 ||
        !Array.isArray(data.rows) ||
        (member &&
          !cross &&
          data.rows.some((row) => identity(row) !== identity(member))) ||
        (cross &&
          market !== "all" &&
          data.rows.some((row) => String(row.market) !== market))
      )
        throw Error("tdx_stock_weekly_scope_mismatch");
      if (!controller.signal.aborted) setResult(data);
    } catch {
      if (!controller.signal.aborted) setError("股票周 K 线读取失败。");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return (
    <section aria-label={title}>
      <div className="field-grid">
        <label>
          市场
          <select
            value={market}
            onChange={(event) => {
              setMarket(event.target.value);
              resetStock();
            }}
          >
            <option value="all">沪深北</option>
            {markets.map((label, id) => (
              <option key={id} value={id}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label>
          查询方式
          <select
            value={mode}
            onChange={(event) => {
              const next = event.target.value as Mode;
              if (next === "cross" && crossDay === null && dateIsValid(end))
                setCrossDay(end);
              setMode(next);
            }}
          >
            <option value="range">标的历史区间</option>
            <option value="latest">标的最新一期</option>
            <option value="cross">指定交易日横截面</option>
          </select>
        </label>
        <label>
          周 K 来源
          <select
            value={version ? "native" : source}
            disabled={Boolean(version)}
            onChange={(event) => {
              setSource(event.target.value as WeeklySource);
              resetStock();
            }}
          >
            <option value="auto">本地日 K 派生</option>
            <option value="native">留存原生周 K</option>
          </select>
        </label>
      </div>
      {!cross && (
        <>
          <form
            onSubmit={(event) => {
              event.preventDefault();
              setTerm(search.trim());
              resetStock();
            }}
          >
            <label>
              查找股票
              <input
                type="search"
                maxLength={32}
                placeholder="股票代码"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
            <button type="submit" disabled={!validTime || picker.busy}>
              查找股票
            </button>
          </form>
          <label>
            股票身份
            <select
              value={member ? identity(member) : ""}
              disabled={picker.busy || !members.length}
              onChange={(event) => {
                setSelected(event.target.value);
                setFirst(null);
                setLast(null);
              }}
            >
              {!member && (
                <option value="">
                  {picker.busy ? "正在读取股票" : "暂无匹配股票"}
                </option>
              )}
              {members.map((row) => (
                <option key={identity(row)} value={identity(row)}>
                  {[markets[row.market], row.instrument, row.name]
                    .filter(Boolean)
                    .join(" · ")}
                </option>
              ))}
            </select>
          </label>
          {picker.failure && (
            <p role="alert">
              股票身份读取失败
              <button type="button" onClick={picker.refresh}>
                重读股票
              </button>
            </p>
          )}
          {picker.data && picker.data.total > picker.data.limit && (
            <QueryPagination
              label="周线股票候选"
              offset={picker.data.offset}
              pageSize={picker.data.limit}
              total={picker.data.total}
              nextOffset={picker.data.next_offset}
              pending={picker.busy}
              onPage={(offset) => {
                if (!picker.data) return;
                resetStock();
                setPickerPage({ offset, asOf: picker.data.as_of });
              }}
            />
          )}
        </>
      )}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void read();
        }}
      >
        {mode === "range" && (
          <DailyDateRange
            start={start}
            end={end}
            onStart={setFirst}
            onEnd={setLast}
          />
        )}
        {cross && (
          <DailyDateRange
            singleDay
            start={day}
            end={day}
            onStart={setCrossDay}
            onEnd={setCrossDay}
          />
        )}
        <label>
          排序
          <select
            value={order}
            onChange={(event) => setOrder(event.target.value)}
          >
            <option value="desc">日期倒序</option>
            <option value="asc">日期升序</option>
          </select>
        </label>
        <label>
          每页条数
          <select
            value={limit}
            onChange={(event) => setLimit(event.target.value)}
          >
            <option>20</option>
            <option>50</option>
            <option>100</option>
          </select>
        </label>
        <HistoryCutoffFields
          enabled={history}
          value={cutoff}
          onEnabled={(value) => {
            setHistory(value);
            resetStock();
          }}
          onChange={(value) => {
            setCutoff(value);
            resetStock();
          }}
        />
        <button className="primary" disabled={!ready || busy} type="submit">
          查询数据
        </button>
      </form>
      {ready && (
        <RequestPreview request={{ method: "GET", path: requested || draft }} />
      )}
      {busy && <p role="status">正在读取股票周 K 线</p>}
      {error && <p role="alert">{error}</p>}
      {(result || exchange) && (
        <QueryResultTabs label={title} value={view} onChange={setView} />
      )}
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {result && (
        <>
          <dl className="fact">
            <div>
              <dt>周发布</dt>
              <dd>{result.version ?? "未提供"}</dd>
            </div>
            <div>
              <dt>查询截止</dt>
              <dd>{formatBeijingTime(result.as_of)}</dd>
            </div>
            <div>
              <dt>来源请求</dt>
              <dd>{result.provider_requests}</dd>
            </div>
          </dl>
          {!result.rows.length && (
            <p role="status">
              {result.coverage?.state === "PROJECTION_UNAVAILABLE"
                ? "所选交易周暂无可用的预计算截面"
                : "本地无符合条件的周 K 线"}
            </p>
          )}
          {view === "table" && result.rows.length > 0 && <Bars data={result} />}
          <QueryPagination
            label={title}
            offset={result.offset}
            pageSize={result.limit}
            total={result.total}
            nextOffset={result.next_offset}
            pending={busy}
            onPage={(offset) => void read(offset, true)}
          />
        </>
      )}
    </section>
  );
}

export function TdxStockWeeklyHelp({ transport, generation }: FamilyProps) {
  const path = prefix + "/help";
  const [open, setOpen] = useState(false);
  const doc = useVisiblePolling(
    (signal) =>
      requestCpiJson<{
        endpoints: Record<string, string>;
        parameters: Record<string, string | string[]>;
        notes?: string[];
      }>(transport, path, { signal }, 60000),
    [transport, generation],
    open,
    undefined,
    false,
  );
  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>原生周线 API 说明</summary>
      {open && <RequestPreview request={{ method: "GET", path }} />}
      {open && doc.busy && <p role="status">正在读取周线接口说明</p>}
      {open && doc.failure && (
        <p role="alert">
          周线接口说明读取失败
          <button type="button" onClick={doc.refresh}>
            重读接口说明
          </button>
        </p>
      )}
      {open && doc.data && (
        <>
          <CompactTable
            label="股票周线只读接口"
            headers={["接口", "路径"]}
            rows={Object.entries(doc.data.endpoints).map(([key, value]) => [
              key,
              <code>{value}</code>,
            ])}
          />
          <CompactTable
            label="股票周线查询参数"
            headers={["参数", "说明"]}
            rows={Object.entries(doc.data.parameters).map(([key, value]) => [
              key,
              Array.isArray(value) ? value.join(" / ") : value,
            ])}
          />
          {doc.data.notes?.map((note) => (
            <p key={note}>{note}</p>
          ))}
        </>
      )}
    </details>
  );
}
