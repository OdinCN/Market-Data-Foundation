import { useEffect, useRef, useState } from "react";
import {
  CompactTable,
  HttpExchangePanel,
  RequestPreview,
} from "./CpiQueryDetails";
import { requestCpiJson, type CpiHttpExchange } from "./cpiTimeSeriesApi";
import {
  HistoryCutoffFields,
  QueryPagination,
  QueryResultTabs,
} from "./DailyFormControls";
import {
  beijingInputToIso,
  beijingInstantKey,
  formatBeijingTime,
} from "./beijingTime";
import type { FamilyProps, RuntimeAssetReader } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";
import { Technical, WorkflowTable } from "./WorkflowTable";

const asset = { identity: "mdf.market.tdx.index.roster", revision: "r1" };
const title = "指数列表";
const prefix = "/api/r5/tdx/index/roster";
const pageSize = 50;
const all = { value: "all", label: "全部" };
const seriesOptions = [
  all,
  { value: "sse", label: "上证" },
  { value: "szse", label: "深证" },
  { value: "bse", label: "北证" },
  { value: "csi", label: "中证" },
  { value: "cni", label: "国证" },
];
const readEndpoints = ["metadata", "query", "picker", "help"];

type Option = { value: string; label: string };
type Publication = {
  snapshot_id: string | null;
  as_of: string;
  available_at: string | null;
  coverage_snapshot_id?: string | null;
};
type Metadata = Publication & {
  total: number;
  category_options?: Option[];
  compiler_options?: Option[];
};
type Member = {
  official_id: string;
  official_code: string;
  official_name: string;
  series: string;
  series_memberships?: string[];
  index_category?: string | null;
  operator?: string | null;
  joint_developers?: string[];
  daily_available?: boolean | null;
};
type Result = Metadata & {
  rows: Member[];
  offset: number;
  limit: number;
  next_offset: number | null;
  provider_requests: number;
};

function verifyPublication(data: Publication, params: URLSearchParams) {
  if (
    params.has("snapshot_id") &&
    data.snapshot_id !== params.get("snapshot_id")
  )
    throw Error("official_series_snapshot_mismatch");
  if (
    params.has("as_of") &&
    beijingInstantKey(data.as_of) !== beijingInstantKey(params.get("as_of"))
  )
    throw Error("official_series_cutoff_mismatch");
  if (
    params.has("coverage_snapshot_id") &&
    data.coverage_snapshot_id !== params.get("coverage_snapshot_id")
  )
    throw Error("official_series_coverage_mismatch");
}

function pinPublication(params: URLSearchParams, publication: Publication) {
  if (publication.snapshot_id)
    params.set("snapshot_id", publication.snapshot_id);
  if (publication.coverage_snapshot_id)
    params.set("coverage_snapshot_id", publication.coverage_snapshot_id);
  params.set("as_of", publication.as_of);
}

function filterOptions(options?: Option[]) {
  return [
    all,
    ...(options ?? []).filter((option) => option.value !== all.value),
  ];
}

function PublicationFacts({ data }: { data: Publication }) {
  const coverage = data.coverage_snapshot_id;
  return (
    <dl>
      <dt>目录快照</dt>
      <dd>
        {data.snapshot_id ? (
          <Technical>{data.snapshot_id}</Technical>
        ) : (
          "无可用版本"
        )}
      </dd>
      <dt>本地可用时间</dt>
      <dd>{formatBeijingTime(data.available_at)}</dd>
      <dt>查询截止（北京时间）</dt>
      <dd>{formatBeijingTime(data.as_of)}</dd>
      <dt>覆盖证据批次</dt>
      <dd>
        {coverage && coverage !== "none" ? (
          <Technical>{coverage}</Technical>
        ) : (
          "未提供"
        )}
      </dd>
    </dl>
  );
}

function Query({ transport, generation }: FamilyProps) {
  const [series, setSeries] = useState("all");
  const [category, setCategory] = useState("all");
  const [compiler, setCompiler] = useState("all");
  const [search, setSearch] = useState("");
  const [history, setHistory] = useState(false);
  const [cutoff, setCutoff] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<Result | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requested, setRequested] = useState("");
  const [view, setView] = useState("table");
  const active = useRef<AbortController | null>(null);

  const asOf = history ? beijingInputToIso(cutoff) : "";
  const validTime = !history || Boolean(asOf);
  const metadataParams = new URLSearchParams({
    view: "official_series",
    projection: "summary",
    series,
  });
  if (asOf) metadataParams.set("as_of", asOf);
  const metadataPath = prefix + "/metadata?" + metadataParams;
  const metadata = useVisiblePolling(
    async (signal) => {
      const data = await requestCpiJson<Metadata>(
        transport,
        metadataPath,
        { signal },
        60000,
      );
      verifyPublication(data, metadataParams);
      return data;
    },
    [transport, generation, metadataPath],
    validTime,
    undefined,
    false,
  );

  const query = new URLSearchParams(metadataParams);
  if (metadata.data) pinPublication(query, metadata.data);
  if (category !== "all") query.set("index_category", category);
  if (compiler !== "all") query.set("compiler", compiler);
  if (search.trim()) query.set("search", search.trim());
  query.set("offset", "0");
  query.set("limit", String(pageSize));
  const draft = prefix + "/query?" + query;
  const validation = !validTime
    ? "请输入有效的北京时间截止时间"
    : search.trim().length > 100
      ? "搜索词不得超过 100 字"
      : "";
  const ready =
    !validation && !metadata.busy && !!metadata.data && !metadata.failure;

  useEffect(() => {
    setBusy(false);
    setResult(null);
    setExchange(null);
    setRequested("");
    setError("");
    setView("table");
    return () => active.current?.abort();
  }, [transport, generation, draft]);

  async function read(offset = 0, page = false) {
    if (!ready || busy) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const params = new URLSearchParams(query);
    params.set("offset", String(offset));
    if (page && result) pinPublication(params, result);
    const path = prefix + "/query?" + params;
    setBusy(true);
    setError("");
    setExchange(null);
    setRequested(path);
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
      verifyPublication(data, params);
      if (!Array.isArray(data.rows) || data.offset !== offset)
        throw Error("official_series_query_mismatch");
      if (!controller.signal.aborted) setResult(data);
    } catch (reason) {
      if (!controller.signal.aborted)
        setError(reason instanceof Error ? reason.message : "读取失败");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const publication = result ?? metadata.data;
  return (
    <>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void read();
        }}
      >
        <div className="field-grid">
          <label>
            官方系列
            <select
              value={series}
              onChange={(event) => {
                setSeries(event.target.value);
                setCategory("all");
                setCompiler("all");
              }}
            >
              {seriesOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <label>
            指数类别
            <select
              value={category}
              onChange={(event) => setCategory(event.target.value)}
            >
              {filterOptions(metadata.data?.category_options).map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <label>
            编制机构
            <select
              value={compiler}
              onChange={(event) => setCompiler(event.target.value)}
            >
              {filterOptions(metadata.data?.compiler_options).map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <label>
            代码或名称
            <input
              placeholder="代码、简称、曾用名、全拼或简拼"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
        </div>
        <HistoryCutoffFields
          enabled={history}
          value={cutoff}
          onEnabled={setHistory}
          onChange={setCutoff}
        />
        {validation && <p role="alert">{validation}</p>}
        <button className="primary" disabled={!ready || busy}>
          查询数据
        </button>
      </form>
      {metadata.failure && (
        <p role="alert">
          指数列表概况读取失败
          <button type="button" onClick={metadata.refresh}>
            重读概况
          </button>
        </p>
      )}
      {metadata.busy && validTime && <p role="status">正在读取指数列表概况…</p>}
      {publication && <PublicationFacts data={publication} />}
      {validTime && (
        <RequestPreview request={{ method: "GET", path: requested || draft }} />
      )}
      {busy && <p role="status">正在查询已发布指数…</p>}
      {error && <p role="alert">{error}</p>}
      {(result || exchange) && (
        <QueryResultTabs label={title} value={view} onChange={setView} />
      )}
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {result && view === "table" && (
        <>
          <p>
            匹配 {result.total} 条指数 · 来源请求 {result.provider_requests}
          </p>
          <QueryPagination
            label={title}
            offset={result.offset}
            total={result.total}
            pageSize={result.limit}
            nextOffset={result.next_offset}
            pending={busy}
            onPage={(offset) => void read(offset, true)}
          />
          <WorkflowTable
            singlePane
            label="指数列表结果"
            columns={[
              "代码",
              "指数名称",
              "官方系列",
              "类别",
              "编制机构",
              "本地日线",
            ]}
            rows={result.rows.map((row) => ({
              id: row.official_id,
              search: row.official_code + " " + row.official_name,
              cells: [
                row.official_code,
                row.official_name,
                (row.series_memberships?.length
                  ? row.series_memberships
                  : [row.series]
                )
                  .map(
                    (series) =>
                      seriesOptions.find((item) => item.value === series)
                        ?.label ?? series,
                  )
                  .join("、"),
                row.index_category || "—",
                [
                  ...new Set(
                    [row.operator, ...(row.joint_developers ?? [])].filter(
                      Boolean,
                    ),
                  ),
                ].join("、") || "—",
                row.daily_available == null
                  ? "未核验"
                  : row.daily_available
                    ? "可用"
                    : "未持有",
              ],
            }))}
          />
        </>
      )}
    </>
  );
}

function Help({ transport, generation }: FamilyProps) {
  const route = prefix + "/help";
  const doc = useVisiblePolling(
    (signal) =>
      requestCpiJson<{
        endpoints: Record<string, string>;
        parameters: Record<string, string>;
      }>(transport, route, { signal }, 60000),
    [transport, generation],
    true,
    undefined,
    false,
  );
  return (
    <>
      <RequestPreview request={{ method: "GET", path: route }} />
      {doc.busy && <p role="status">正在读取接口说明…</p>}
      {doc.failure && (
        <p role="alert">
          接口说明读取失败
          <button type="button" onClick={doc.refresh}>
            重读接口说明
          </button>
        </p>
      )}
      {doc.data && (
        <>
          <CompactTable
            label="指数列表只读接口"
            headers={["接口", "路径"]}
            rows={Object.entries(doc.data.endpoints)
              .filter(([name]) => readEndpoints.includes(name))
              .map(([name, path]) => [name, <Technical>{path}</Technical>])}
          />
          <CompactTable
            label="指数列表查询参数"
            headers={["参数", "说明"]}
            rows={Object.entries(doc.data.parameters).map(([name, value]) => [
              <Technical>{name}</Technical>,
              value,
            ])}
          />
        </>
      )}
    </>
  );
}

export const TDX_OFFICIAL_INDEX_READER: RuntimeAssetReader = {
  asset,
  title,
  Query,
  ApiHelp: Help,
};
