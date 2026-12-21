import { useEffect, useLayoutEffect, useRef, useState } from "react";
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

export const TDX_BOARD_KLINE_ASSET = {
  identity: "mdf.market.tdx.sector.daily.native",
  revision: "r1",
};
const title = "TDX 板块原生 K 线";
const prefix = "/api/r5/tdx/sector/daily";
const categories = {
  all: "全部普通板块",
  industry: "行业板块",
  concept: "概念板块",
  style: "风格板块",
  region: "地区板块",
};
type Category = keyof typeof categories;
type Period = "1d" | "1w";
type Mode = "range" | "latest" | "cross";
type Pins = {
  as_of: string;
  board_version: string | null;
  snapshot_id: string | null;
  version: string | null;
  period: Period;
};
type IdentityEvidence = "published_directory" | "retained_identity";
type Member = {
  identity_evidence?: IdentityEvidence;
  sector_id: string;
  code: string | null;
  quote_code?: string | null;
  category: Category;
  name: string | null;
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
type Bar = {
  identity_evidence?: IdentityEvidence;
  sector_id: string;
  name: string | null;
  quote_code: string;
  trading_day: string;
  prices?: Record<string, string | number | null>;
  volume_lots?: string | number | null;
  amount_yuan?: string | number | null;
  version?: string | null;
  snapshot_id?: string | null;
  available_at?: string | null;
  week_start?: string | null;
  week_end?: string | null;
  source_native_day?: string | null;
  source_trading_day?: string | null;
  source_mode?: "derived_daily" | "native_retained";
  is_final?: boolean | null;
};
type Result = Page<Bar> & {
  local_only: boolean;
  projection_state?: "ready" | "missing_or_stale" | "unbound";
  projection_version?: string;
};

function validDate(date: string) {
  return (
    date >= "1990-01-01" &&
    date <= "2100-12-31" &&
    Boolean(beijingInputToIso(date + "T00:00:00"))
  );
}

function matches(data: Pins, params: URLSearchParams) {
  const actual = beijingInstantKey(data.as_of);
  return (
    Boolean(actual) &&
    (!params.has("as_of") ||
      actual === beijingInstantKey(params.get("as_of"))) &&
    (!params.has("board_version") ||
      data.board_version === params.get("board_version")) &&
    (!params.has("snapshot_id") ||
      data.snapshot_id === params.get("snapshot_id")) &&
    (!params.has("version") || data.version === params.get("version"))
  );
}

function pin(params: URLSearchParams, value: Pins, bars = false) {
  params.set("as_of", value.as_of);
  if (value.board_version) params.set("board_version", value.board_version);
  if (!bars) return;
  if (value.period === "1w" && value.version)
    params.set("version", value.version);
  else if (value.snapshot_id) params.set("snapshot_id", value.snapshot_id);
}

function BarTable({ data }: { data: Result }) {
  const weekly = data.period === "1w";
  return (
    <CompactTable
      label="板块K线结果"
      headers={[
        "板块",
        "原生行情代码",
        ...(weekly
          ? ["周开始", "周结束", "来源日期", "周线状态", "数据来源"]
          : ["交易日"]),
        "开盘（点）",
        "最高（点）",
        "最低（点）",
        "收盘（点）",
        "成交量（手）",
        "成交额（元）",
        "行情发布",
        "可用时间（北京时间）",
      ]}
      rows={data.rows.map((row) => [
        row.identity_evidence === "retained_identity"
          ? (row.quote_code || row.sector_id) + "（行情留存）"
          : row.name || row.sector_id,
        row.quote_code,
        ...(weekly
          ? [
              row.week_start ?? "—",
              row.week_end ?? "—",
              row.source_trading_day ??
                row.source_native_day ??
                row.trading_day,
              row.is_final === false ? "未完成" : row.is_final ? "已完成" : "—",
              row.source_mode === "derived_daily" ? "日 K 合成" : "原生周 K",
            ]
          : [row.trading_day]),
        row.prices?.open ?? "—",
        row.prices?.high ?? "—",
        row.prices?.low ?? "—",
        row.prices?.close ?? "—",
        row.volume_lots ?? "—",
        row.amount_yuan ?? "—",
        row.version || row.snapshot_id || "—",
        formatBeijingTime(row.available_at),
      ])}
    />
  );
}

function Query({ transport, generation, route, navigate }: FamilyProps) {
  const routeSector = route.fields.get("sector_id") ?? "";
  const routeTime = route.fields.get("as_of") ?? "";
  const routeBoard = route.fields.get("board_version") ?? "";
  const [category, setCategory] = useState<Category>("all");
  const [period, setPeriod] = useState<Period>(
    route.fields.get("period") === "1w" ? "1w" : "1d",
  );
  const [mode, setMode] = useState<Mode>("range");
  const [history, setHistory] = useState(Boolean(routeTime));
  const [cutoff, setCutoff] = useState(
    toBeijingIso(routeTime).replace(/\+08:00$/, ""),
  );
  const [selectionHint, setSelectionHint] = useState(routeSector);
  const [boardVersion, setBoardVersion] = useState(routeBoard);
  const [selected, setSelected] = useState("");
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  const [pickerPage, setPickerPage] = useState<{
    offset: number;
    fixed: Pins;
  } | null>(null);
  const [firstDay, setFirstDay] = useState<string | null>(null);
  const [lastDay, setLastDay] = useState<string | null>(null);
  const [crossDay, setCrossDay] = useState<string | null>(null);
  const [order, setOrder] = useState("desc");
  const [limit, setLimit] = useState("50");
  const [result, setResult] = useState<Result | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requested, setRequested] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState("table");
  const active = useRef<AbortController | null>(null);

  useEffect(() => {
    setHistory(Boolean(routeTime));
    setCutoff(toBeijingIso(routeTime).replace(/\+08:00$/, ""));
    setSelectionHint(routeSector);
    setBoardVersion(routeBoard);
    setSelected("");
    setPickerPage(null);
  }, [routeSector, routeTime, routeBoard]);

  function resetChoice() {
    setSelected("");
    setPickerPage(null);
    setFirstDay(null);
    setLastDay(null);
    setCrossDay(null);
  }

  const cross = mode === "cross";
  const asOf = history ? beijingInputToIso(cutoff) : "";
  const pickerFields = new URLSearchParams({
    period,
    category,
    search: term,
    limit: "50",
    offset: String(pickerPage?.offset ?? 0),
  });
  if (asOf) pickerFields.set("as_of", asOf);
  if (boardVersion) pickerFields.set("board_version", boardVersion);
  if (selectionHint) pickerFields.set("selection", selectionHint);
  if (pickerPage) pin(pickerFields, pickerPage.fixed);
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
        !matches(data, pickerFields) ||
        data.period !== period ||
        data.offset !== Number(pickerFields.get("offset")) ||
        !Array.isArray(data.rows) ||
        data.provider_requests !== 0 ||
        (selectionHint &&
          data.rows.some((row) => row.sector_id !== selectionHint))
      )
        throw Error("tdx_board_picker_scope_mismatch");
      return data;
    },
    [transport, generation, pickerPath],
    !history || Boolean(asOf),
    undefined,
    false,
  );
  const members = picker.data?.rows ?? [];
  const member =
    selected || selectionHint
      ? members.find((row) => row.sector_id === (selected || selectionHint))
      : members[0];
  const start = firstDay ?? member?.start ?? "";
  const end = lastDay ?? member?.end ?? "";
  const day = crossDay ?? end;
  const params = new URLSearchParams({
    period,
    category,
    order,
    limit,
    offset: "0",
    local_only: "true",
  });
  if (
    period === "1w" &&
    !cross &&
    route.fields.get("weekly_source") === "native"
  )
    params.set("weekly_source", "native");
  if (asOf) params.set("as_of", asOf);
  if (boardVersion) params.set("board_version", boardVersion);
  if (picker.data) pin(params, picker.data);
  if (!cross && member) params.set("sector_id", member.sector_id);
  if (mode === "range") {
    params.set("start", start);
    params.set("end", end);
  } else if (cross) {
    params.set("start", day);
    params.set("end", day);
  }
  const draft = prefix + "/query?" + params;
  const ready =
    (!history || Boolean(asOf)) &&
    (cross
      ? validDate(day)
      : Boolean(member) &&
        (mode === "latest" ||
          (validDate(start) && validDate(end) && start <= end)));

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

  async function read(offset = 0, page = false) {
    if (!ready || busy) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const fields = new URLSearchParams(params);
    fields.set("offset", String(offset));
    if (page && result) pin(fields, result, true);
    const path = prefix + "/query?" + fields;
    setBusy(true);
    setError("");
    setExchange(null);
    setRequested(path);
    if (!page) {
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
        !matches(data, fields) ||
        data.period !== period ||
        data.offset !== offset ||
        data.local_only !== true ||
        data.provider_requests !== 0 ||
        !Array.isArray(data.rows) ||
        (!cross && data.rows.some((row) => row.sector_id !== member?.sector_id))
      )
        throw Error("tdx_board_kline_scope_mismatch");
      if (!controller.signal.aborted) setResult(data);
    } catch {
      if (!controller.signal.aborted) setError("板块 K 线读取失败。");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const visibleBoard = result?.board_version ?? picker.data?.board_version;
  const visibleAsOf = result?.as_of ?? picker.data?.as_of ?? asOf;

  return (
    <>
      <button
        type="button"
        onClick={() =>
          navigate("assets", {
            asset: "mdf.market.tdx.sector.roster",
            asset_revision: "r1",
            tab: "local",
            as_of: visibleAsOf || null,
            version:
              visibleBoard && visibleBoard !== "none" ? visibleBoard : null,
          })
        }
      >
        查看同截止板块名录
      </button>
      <div className="field-grid">
        <label>
          周期
          <select
            value={period}
            onChange={(event) => {
              setPeriod(event.target.value === "1w" ? "1w" : "1d");
              resetChoice();
            }}
          >
            <option value="1d">日K</option>
            <option value="1w">周K</option>
          </select>
        </label>
        <label>
          板块类别
          <select
            value={category}
            onChange={(event) => {
              setCategory(event.target.value as Category);
              setSelectionHint("");
              setSearch("");
              setTerm("");
              resetChoice();
            }}
          >
            {Object.entries(categories).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label>
          查询方式
          <select
            value={mode}
            onChange={(event) => setMode(event.target.value as Mode)}
          >
            <option value="range">标的历史区间</option>
            <option value="latest">标的最新一期</option>
            <option value="cross">指定交易日横截面</option>
          </select>
        </label>
      </div>
      {!cross && (
        <>
          <form
            onSubmit={(event) => {
              event.preventDefault();
              setSelectionHint("");
              setTerm(search.trim());
              resetChoice();
            }}
          >
            <label>
              查找板块
              <input
                type="search"
                placeholder="代码、名称、全拼或简拼"
                value={search}
                maxLength={128}
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
            <button type="submit" disabled={picker.busy}>
              查找板块
            </button>
          </form>
          <label>
            板块身份
            <select
              disabled={picker.busy || !members.length}
              value={member?.sector_id ?? ""}
              onChange={(event) => {
                setSelected(event.target.value);
                setFirstDay(null);
                setLastDay(null);
              }}
            >
              {!member && (
                <option value="">
                  {picker.busy ? "正在读取板块" : "暂无匹配板块"}
                </option>
              )}
              {members.map((row) => (
                <option key={row.sector_id} value={row.sector_id}>
                  {[
                    row.name,
                    row.code || row.quote_code,
                    row.sector_id,
                    row.identity_evidence === "retained_identity"
                      ? "行情留存"
                      : undefined,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </option>
              ))}
            </select>
          </label>
          {picker.failure && (
            <p role="alert">
              板块名录读取失败
              <button type="button" onClick={picker.refresh}>
                重读板块名录
              </button>
            </p>
          )}
          {picker.data && picker.data.total > picker.data.limit && (
            <QueryPagination
              label="板块候选"
              offset={picker.data.offset}
              pageSize={picker.data.limit}
              total={picker.data.total}
              nextOffset={picker.data.next_offset}
              pending={picker.busy}
              onPage={(offset) => {
                if (!picker.data) return;
                resetChoice();
                setPickerPage({ offset, fixed: picker.data });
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
            onStart={setFirstDay}
            onEnd={setLastDay}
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
            setBoardVersion("");
            resetChoice();
          }}
          onChange={(value) => {
            setCutoff(value);
            setBoardVersion("");
            resetChoice();
          }}
        />
        <button className="primary" disabled={!ready || busy} type="submit">
          查询数据
        </button>
      </form>
      {ready && (
        <RequestPreview request={{ method: "GET", path: requested || draft }} />
      )}
      {busy && <p role="status">正在读取板块 K 线</p>}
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
              <dt>板块快照</dt>
              <dd>{result.board_version ?? "未提供"}</dd>
            </div>
            <div>
              <dt>行情发布</dt>
              <dd>
                {result.projection_version
                  ? `派生 ${result.projection_version}`
                  : result.version || result.snapshot_id || "见逐行发布"}
              </dd>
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
          {result.projection_state === "missing_or_stale" && (
            <p role="status">本周预计算待刷新，当前显示原生留存。</p>
          )}
          {result.projection_state === "unbound" && (
            <p role="status">预计算刷新尚未接入，当前显示原生留存。</p>
          )}
          {!result.rows.length && <p role="status">本地无符合条件的 K 线</p>}
          {view === "table" && result.rows.length > 0 && (
            <BarTable data={result} />
          )}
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
    </>
  );
}

function Help({ transport, generation }: FamilyProps) {
  const path = prefix + "/help";
  const doc = useVisiblePolling(
    (signal) =>
      requestCpiJson<{
        endpoints: Record<string, string>;
        parameters: Record<string, string | string[]>;
        notes?: string[];
      }>(transport, path, { signal }, 60000),
    [transport, generation],
    true,
    undefined,
    false,
  );
  return (
    <>
      <RequestPreview request={{ method: "GET", path }} />
      {doc.busy && <p role="status">正在读取接口说明…</p>}
      {doc.failure && (
        <p role="alert">
          接口说明读取失败<button onClick={doc.refresh}>重读接口说明</button>
        </p>
      )}
      {doc.data && (
        <>
          <CompactTable
            label="板块K线只读接口"
            headers={["接口", "路径"]}
            rows={Object.entries(doc.data.endpoints).map(([key, value]) => [
              key,
              <code>{value}</code>,
            ])}
          />
          <CompactTable
            label="板块K线查询参数"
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
    </>
  );
}

export const TDX_LOCAL_BOARD_KLINE_READER: RuntimeAssetReader = {
  asset: TDX_BOARD_KLINE_ASSET,
  title,
  historyCutoff: true,
  Query,
  ApiHelp: Help,
};
