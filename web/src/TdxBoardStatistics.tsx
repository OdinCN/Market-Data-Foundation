import { useEffect, useRef, useState } from "react";
import {
  CompactTable,
  HttpExchangePanel,
  RequestPreview,
} from "./CpiQueryDetails";
import {
  HistoryCutoffFields,
  QueryPagination,
  QueryResultTabs,
} from "./DailyFormControls";
import { DateField } from "./DateField";
import {
  beijingInputToIso,
  beijingInstantKey,
  formatBeijingTime,
  toBeijingIso,
} from "./beijingTime";
import { requestCpiJson, type CpiHttpExchange } from "./cpiTimeSeriesApi";
import type { FamilyProps } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";
import { Technical } from "./WorkflowTable";

const title = "TDX 统计指数值";
const prefix = "/api/r5/tdx/sector/statistics";
const nativeSlots = [
  ["OPEN", "native_open"],
  ["HIGH", "native_high"],
  ["LOW", "native_low"],
  ["CLOSE", "native_close"],
  ["VOLUME", "native_volume"],
  ["AMOUNT", "native_amount"],
  ["PREVIOUS", "native_previous"],
  ["UP_COUNT", "native_up_count"],
  ["DOWN_COUNT", "native_down_count"],
] as const;
type Period = "1d" | "1w";
type Reading = number | string | null;
type StatisticsRow = {
  code: string;
  name: string;
  metric: string;
  universe: string;
  period: Period;
  source_day: string;
  source_event_at: string | null;
  week_start: string | null;
  week_end: string | null;
  metric_value: Reading;
  metric_unit: string | null;
  advancing_count: Reading;
  declining_count: Reading;
  unchanged_count: Reading;
  stock_count: Reading;
  upper_limit_display: Reading;
  lower_limit_display: Reading;
  upper_limit_count: Reading;
  lower_limit_count: Reading;
  received_at: string | null;
  available_at: string | null;
  release_id: string | null;
  catalog_id: string | null;
  line_number: number | null;
  wire_sha256: string | null;
} & Record<(typeof nativeSlots)[number][1], Reading>;
type Page = {
  rows: StatisticsRow[];
  total: number;
  period: Period;
  as_of: string;
  offset: number;
  limit: number;
  next_offset: number | null;
  local_only: boolean;
  provider_requests: number;
};

const formatCount = (value: Reading) =>
  value == null ? "未核实" : String(value) + " 家";

function StatisticsValues({ row }: { row: StatisticsRow }) {
  const values: [string, Reading][] = [];
  if (row.metric_value != null)
    values.push([
      "统计值",
      String(row.metric_value) +
        (row.metric_unit ? " " + row.metric_unit : "（单位未核实）"),
    ]);
  for (const [label, value] of [
    ["上涨家数", row.advancing_count],
    ["下跌家数", row.declining_count],
    ["平盘家数", row.unchanged_count],
    ["股票家数", row.stock_count],
  ] as const) {
    if (value != null) values.push([label, formatCount(value)]);
  }
  if (
    [
      row.upper_limit_display,
      row.lower_limit_display,
      row.upper_limit_count,
      row.lower_limit_count,
    ].some((value) => value != null)
  ) {
    values.push(
      ["涨停显示", row.upper_limit_display ?? "未核实"],
      ["涨停家数", formatCount(row.upper_limit_count)],
      ["跌停显示", row.lower_limit_display ?? "未核实"],
      ["跌停家数", formatCount(row.lower_limit_count)],
    );
  }
  if (!values.length)
    return row.period === "1w" ? "周统计口径待核实" : "统计口径待核实";
  return (
    <dl className="fact">
      {values.map(([key, value]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function RawSlots({ row }: { row: StatisticsRow }) {
  return (
    <details>
      <summary>原生槽位</summary>
      <dl className="fact">
        {nativeSlots.map(([label, field]) => (
          <div key={field}>
            <dt>{label}</dt>
            <dd>{row[field] ?? "未提供"}</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}

function Evidence({ row }: { row: StatisticsRow }) {
  return (
    <details>
      <summary>来源证据</summary>
      <dl className="fact">
        <div>
          <dt>来源事件时间</dt>
          <dd>{formatBeijingTime(row.source_event_at)}</dd>
        </div>
        <div>
          <dt>收到时间</dt>
          <dd>{formatBeijingTime(row.received_at)}</dd>
        </div>
        <div>
          <dt>名录版本</dt>
          <dd>
            <Technical>{row.catalog_id ?? "未提供"}</Technical>
          </dd>
        </div>
        <div>
          <dt>统计发布</dt>
          <dd>
            <Technical>{row.release_id ?? "未提供"}</Technical>
          </dd>
        </div>
        <div>
          <dt>原件行号</dt>
          <dd>{row.line_number ?? "未提供"}</dd>
        </div>
        <div>
          <dt>SHA-256</dt>
          <dd>
            <Technical>{row.wire_sha256 ?? "未提供"}</Technical>
          </dd>
        </div>
      </dl>
    </details>
  );
}

function StatisticsTable({ data }: { data: Page }) {
  return (
    <CompactTable
      label="TDX 统计指数值结果"
      headers={[
        "来源日期",
        "统计指数",
        "已解释统计字段",
        "原生槽位",
        "发布可用时间",
        "证据",
      ]}
      rows={data.rows.map((row) => [
        <div>
          {row.source_day}
          {row.week_start && row.week_end && (
            <div className="small">
              周 {row.week_start} 至 {row.week_end}
            </div>
          )}
        </div>,
        <>
          {row.code} · {row.name}
        </>,
        <StatisticsValues row={row} />,
        <RawSlots row={row} />,
        formatBeijingTime(row.available_at),
        <Evidence row={row} />,
      ])}
    />
  );
}

export function BoardStatisticsQuery({
  transport,
  generation,
  initialCode,
  initialCutoff,
  onClose,
}: Pick<FamilyProps, "transport" | "generation"> & {
  initialCode: string;
  initialCutoff: string;
  onClose: () => void;
}) {
  const section = useRef<HTMLElement>(null);
  const [code, setCode] = useState(initialCode);
  const [period, setPeriod] = useState<Period>("1d");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [limit, setLimit] = useState("20");
  const [history, setHistory] = useState(Boolean(initialCutoff));
  const [cutoff, setCutoff] = useState(
    toBeijingIso(initialCutoff).replace(/\+08:00$/, ""),
  );
  const [requestPath, setRequestPath] = useState<string | null>(() => {
    const params = new URLSearchParams({
      period: "1d",
      code: initialCode,
      limit: "20",
      offset: "0",
    });
    if (initialCutoff) params.set("as_of", initialCutoff);
    return prefix + "/query?" + params;
  });
  const [reload, setReload] = useState(0);
  const [data, setData] = useState<Page | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [view, setView] = useState("table");
  const codeValid = !code.trim() || /^[0-9]{6}$/.test(code.trim());
  const asOf = history ? beijingInputToIso(cutoff) : "";
  const timeValid = !history || Boolean(asOf);
  const rangeValid = !start || !end || start <= end;
  const params = new URLSearchParams({ period, limit, offset: "0" });
  if (code.trim()) params.set("code", code.trim());
  if (start) params.set("start", start);
  if (end) params.set("end", end);
  if (asOf) params.set("as_of", asOf);
  const draft = prefix + "/query?" + params;
  const ready = codeValid && rangeValid && timeValid;

  useEffect(() => {
    section.current?.focus();
  }, []);

  useEffect(() => {
    setError("");
    setExchange(null);
    setData(null);
    if (!requestPath) {
      setBusy(false);
      return;
    }
    const controller = new AbortController();
    const expected = new URL(requestPath, window.location.origin).searchParams;
    setBusy(true);
    void requestCpiJson<Page>(
      transport,
      requestPath,
      { signal: controller.signal },
      60000,
      (receipt) => {
        if (!controller.signal.aborted) setExchange(receipt);
      },
    )
      .then((page) => {
        if (controller.signal.aborted) return;
        if (
          !beijingInstantKey(page.as_of) ||
          (expected.has("as_of") &&
            beijingInstantKey(expected.get("as_of")) !==
              beijingInstantKey(page.as_of)) ||
          page.period !== expected.get("period") ||
          page.offset !== Number(expected.get("offset")) ||
          page.limit !== Number(expected.get("limit")) ||
          page.local_only !== true ||
          page.provider_requests !== 0 ||
          !Array.isArray(page.rows) ||
          page.rows.some(
            (item) =>
              item.period !== page.period ||
              (expected.has("code") && item.code !== expected.get("code")),
          )
        )
          throw Error("tdx_statistics_scope_mismatch");
        setData(page);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError("统计指数值读取失败。");
      })
      .finally(() => {
        if (!controller.signal.aborted) setBusy(false);
      });
    return () => controller.abort();
  }, [transport, generation, requestPath, reload]);

  function changed() {
    setRequestPath(null);
    setView("table");
  }

  return (
    <section
      ref={section}
      tabIndex={-1}
      aria-label={title}
      className="board-evidence"
    >
      <div className="actions">
        <h4>{title}</h4>
        <button type="button" onClick={onClose}>
          关闭统计查询
        </button>
      </div>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (busy || !ready) return;
          setRequestPath(draft);
          setReload((value) => value + 1);
        }}
      >
        <label>
          周期
          <select
            value={period}
            onChange={(event) => {
              setPeriod(event.target.value === "1w" ? "1w" : "1d");
              changed();
            }}
          >
            <option value="1d">日统计</option>
            <option value="1w">周统计</option>
          </select>
        </label>
        <label>
          统计代码
          <input
            type="search"
            value={code}
            maxLength={6}
            placeholder="留空查询全部统计指数"
            onChange={(event) => {
              setCode(event.target.value);
              changed();
            }}
          />
        </label>
        <DateField
          type="date"
          label="开始来源日期"
          value={start}
          onChange={(value) => {
            setStart(value);
            changed();
          }}
        />
        <DateField
          type="date"
          label="结束来源日期"
          value={end}
          onChange={(value) => {
            setEnd(value);
            changed();
          }}
        />
        <label>
          每页条数
          <select
            value={limit}
            onChange={(event) => {
              setLimit(event.target.value);
              changed();
            }}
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
            changed();
          }}
          onChange={(value) => {
            setCutoff(value);
            changed();
          }}
        />
        {!codeValid && <p role="alert">请输入六位统计代码。</p>}
        {!rangeValid && (
          <p role="alert">结束来源日期须晚于或等于开始来源日期。</p>
        )}
        <button type="submit" className="primary" disabled={!ready || busy}>
          查询统计值
        </button>
      </form>
      {ready && (
        <RequestPreview
          request={{ method: "GET", path: requestPath ?? draft }}
        />
      )}
      {busy && <p role="status">正在读取统计指数值</p>}
      {error && <p role="alert">{error}</p>}
      {(data || exchange) && (
        <QueryResultTabs label={title} value={view} onChange={setView} />
      )}
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {data && (
        <>
          <dl className="fact">
            <div>
              <dt>查询截止</dt>
              <dd>{formatBeijingTime(data.as_of)}</dd>
            </div>
            <div>
              <dt>来源请求</dt>
              <dd>{data.provider_requests}</dd>
            </div>
          </dl>
          {!data.rows.length && <p role="status">此范围暂无已发布统计值</p>}
          {view === "table" && Boolean(data.rows.length) && (
            <StatisticsTable data={data} />
          )}
          <QueryPagination
            label={title}
            offset={data.offset}
            total={data.total}
            pageSize={data.limit}
            nextOffset={data.next_offset}
            pending={busy}
            onPage={(offset) => {
              if (!requestPath) return;
              const values = new URL(requestPath, window.location.origin)
                .searchParams;
              values.set("offset", String(offset));
              values.set("as_of", data.as_of);
              setRequestPath(prefix + "/query?" + values);
            }}
          />
        </>
      )}
    </section>
  );
}

export function BoardStatisticsHelp({
  transport,
  generation,
}: Pick<FamilyProps, "transport" | "generation">) {
  const path = prefix + "/help";
  const [open, setOpen] = useState(false);
  const doc = useVisiblePolling(
    (signal) =>
      requestCpiJson<{
        endpoints: Record<string, string>;
        parameters: Record<string, string | string[]>;
        fields: Record<string, string | string[]>;
        notes?: string[];
      }>(transport, path, { signal }, 60000),
    [transport, generation],
    open,
    undefined,
    false,
  );
  const rows = (value: Record<string, string | string[]>) =>
    Object.entries(value).map(([key, label]) => [
      key,
      Array.isArray(label) ? label.join(" / ") : label,
    ]);
  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>统计指数值 API 说明</summary>
      {open && <RequestPreview request={{ method: "GET", path }} />}
      {open && doc.busy && <p role="status">正在读取统计指数接口说明</p>}
      {open && doc.failure && (
        <p role="alert">
          统计指数接口说明读取失败
          <button type="button" onClick={doc.refresh}>
            重读接口说明
          </button>
        </p>
      )}
      {open && doc.data && (
        <>
          <CompactTable
            label="统计指数只读接口"
            headers={["接口", "路径"]}
            rows={Object.entries(doc.data.endpoints).map(([key, value]) => [
              key,
              <code>{value}</code>,
            ])}
          />
          <CompactTable
            label="统计指数查询参数"
            headers={["参数", "说明"]}
            rows={rows(doc.data.parameters)}
          />
          <CompactTable
            label="统计指数响应字段"
            headers={["字段", "说明"]}
            rows={rows(doc.data.fields)}
          />
          {doc.data.notes?.map((note) => (
            <p key={note}>{note}</p>
          ))}
        </>
      )}
    </details>
  );
}
