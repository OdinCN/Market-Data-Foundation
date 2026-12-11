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
  toBeijingIso,
} from "./beijingTime";
import type { FamilyProps, RuntimeAssetReader } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";
import { Technical, WorkflowTable } from "./WorkflowTable";

const asset = { identity: "mdf.market.tdx.etf.directory", revision: "r1" };
const title = "沪深场内基金名录";
const prefix = "/api/r5/tdx/etf/list";
const openSubscriptionType = "挂牌开放式基金（仅申赎）";
const legacyOpenSubscriptionType = "类型待核（官方类型20）";
const subscriptionTypes = [openSubscriptionType, "实时申赎货币基金"];
const groups: Record<string, string> = {
  etf: "ETF",
  lof: "LOF",
  closed: "封闭式",
  reits: "REITs",
};
type Publication = {
  version: string | null;
  index_snapshot_id: string;
  as_of: string;
  available_at: string | null;
};
type Member = {
  fund_id: string;
  instrument: string;
  name: string;
  full_name?: string;
  fund_type?: string;
  fund_type_raw?: string;
  access_scope?: string;
  product_group: string | null;
  management_style: string[];
  investment_direction: string[];
  investment_scope: string[];
  turnaround_status: string;
  limit_20pct_status: string;
  performance_benchmark?: string | null;
  tracking_target?: { code?: string | null; name?: string | null } | null;
  index_link: { official_id: string | null; status: string };
  classification_available_at?: string | null;
  subtype_available_at?: string | null;
  subtype_effective_from?: string | null;
};
type Metadata = Publication & {
  options: Record<string, string[]>;
  product_group_counts: Record<string, number>;
  compatibility: string;
};
type Result = Metadata & {
  rows: Member[];
  total: number;
  offset: number;
  limit: number;
  next_offset: number | null;
  provider_requests: number;
};

function verify(data: Publication, params: URLSearchParams) {
  if (params.has("version") && params.get("version") !== data.version)
    throw Error("fund_roster_version_mismatch");
  if (
    params.has("index_snapshot_id") &&
    params.get("index_snapshot_id") !== data.index_snapshot_id
  )
    throw Error("fund_roster_index_snapshot_mismatch");
  if (
    params.has("as_of") &&
    beijingInstantKey(params.get("as_of")) !== beijingInstantKey(data.as_of)
  )
    throw Error("fund_roster_cutoff_mismatch");
}
function pin(params: URLSearchParams, data: Publication) {
  if (data.version) params.set("version", data.version);
  params.set("index_snapshot_id", data.index_snapshot_id);
  params.set("as_of", data.as_of);
}
const statusLabel = (value?: string) =>
  ({
    eligible: "可当日回转",
    ineligible: "不可当日回转",
    yes: "可当日回转",
    no: "不可当日回转",
    applies: "适用20%",
    not_applies: "不适用20%",
    not_applicable: "不适用",
  })[value as "eligible"] ?? "未核实";

function Query({ transport, generation, route }: FamilyProps) {
  const [search, setSearch] = useState(route.fields.get("search") ?? "");
  const [market, setMarket] = useState(route.fields.get("market") ?? "all");
  const [scope, setScope] = useState(
    route.fields.get("access_scope") ?? "listed",
  );
  const [fundTypeEdit, setFundTypeEdit] = useState<string | null>(null);
  const [useLinkedTradingFilters, setUseLinkedTradingFilters] = useState(true);
  const [group, setGroup] = useState(
    route.fields.get("product_group") ?? "all",
  );
  const [style, setStyle] = useState(
    route.fields.get("management_style") ?? "all",
  );
  const [direction, setDirection] = useState(
    route.fields.get("investment_direction") ?? "all",
  );
  const [investmentScope, setInvestmentScope] = useState(
    route.fields.get("investment_scope") ?? "all",
  );
  const [t0, setT0] = useState(route.fields.get("turnaround_status") ?? "all");
  const [limit20, setLimit20] = useState(
    route.fields.get("limit_20pct_status") ?? "all",
  );
  const [ignoreLinkedLimit20, setIgnoreLinkedLimit20] = useState(false);
  const [history, setHistory] = useState(route.fields.has("as_of"));
  const [cutoff, setCutoff] = useState(
    toBeijingIso(route.fields.get("as_of") ?? "").replace(/\+08:00$/, ""),
  );
  const [fixedVersion, setFixedVersion] = useState(
    route.fields.get("version") ?? "",
  );
  const [fixedIndex, setFixedIndex] = useState(
    route.fields.get("index_snapshot_id") ?? "",
  );
  const [result, setResult] = useState<Result | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [requested, setRequested] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState("table");
  const active = useRef<AbortController | null>(null);
  const routeVersion = route.fields.get("version") ?? "";
  const routeIndex = route.fields.get("index_snapshot_id") ?? "";
  const routeCutoff = route.fields.get("as_of") ?? "";
  useEffect(() => {
    setFixedVersion(routeVersion);
    setFixedIndex(routeIndex);
    setHistory(Boolean(routeCutoff));
    setCutoff(toBeijingIso(routeCutoff).replace(/\+08:00$/, ""));
  }, [routeVersion, routeIndex, routeCutoff]);
  const asOf = history ? beijingInputToIso(cutoff) : "";
  const valid = !history || Boolean(asOf);
  const metadataParams = new URLSearchParams({
    projection: "summary",
  });
  if (asOf) metadataParams.set("as_of", asOf);
  if (fixedVersion) metadataParams.set("version", fixedVersion);
  if (fixedIndex) metadataParams.set("index_snapshot_id", fixedIndex);
  const metadataPath = prefix + "/filters?" + metadataParams;
  const metadata = useVisiblePolling(
    async (signal) => {
      const data = await requestCpiJson<Metadata>(
        transport,
        metadataPath,
        { signal },
        60000,
      );
      verify(data, metadataParams);
      return data;
    },
    [transport, generation, metadataPath],
    valid,
    undefined,
    false,
  );
  const params = new URLSearchParams(metadataParams);
  params.set("security_type", "fund");
  params.set("access_scope", scope);
  params.set("offset", "0");
  params.set("limit", "50");
  for (const [key, value] of [
    ["market", market],
    ["product_group", group],
    ["management_style", style],
    ["investment_direction", direction],
    ["investment_scope", investmentScope],
    ["turnaround_status", t0],
    ["limit_20pct_status", limit20],
  ])
    if (value !== "all") params.set(key, value);
  if (search.trim()) params.set("search", search.trim());
  const fundType = fundTypeEdit ?? route.fields.get("fund_type") ?? "";
  if (fundType) params.set("fund_type", fundType);
  const linkedLimit20 =
    useLinkedTradingFilters && !ignoreLinkedLimit20
      ? route.fields.get("limit_20pct")
      : null;
  if (linkedLimit20) params.set("limit_20pct", linkedLimit20);
  // Preserve exact legacy predicates until switching into or out of subscription.
  for (const key of ["tag", "trading_rule", "instrument"]) {
    const value = route.fields.get(key);
    if (value && (useLinkedTradingFilters || key === "instrument"))
      params.set(key, value);
  }
  const draft = prefix + "/query?" + params;
  const validation = !valid
    ? "请输入有效的北京时间截止时间"
    : search.trim().length > 100
      ? "搜索词不得超过 100 字"
      : "";
  const ready =
    !validation && !!metadata.data && !metadata.busy && !metadata.failure;
  useEffect(() => {
    setResult(null);
    setExchange(null);
    setRequested("");
    setError("");
    setBusy(false);
    setView("table");
    return () => active.current?.abort();
  }, [transport, generation, draft]);
  async function read(offset = 0, page = false) {
    if (!ready || busy) return;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    const query = new URLSearchParams(params);
    query.set("offset", String(offset));
    if (page && result) pin(query, result);
    const path = prefix + "/query?" + query;
    setRequested(path);
    setBusy(true);
    setError("");
    setExchange(null);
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
      verify(data, query);
      if (!Array.isArray(data.rows) || data.offset !== offset)
        throw Error("fund_roster_query_mismatch");
      if (!controller.signal.aborted) setResult(data);
    } catch (reason) {
      if (!controller.signal.aborted)
        setError(reason instanceof Error ? reason.message : "读取失败");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  const subscription = scope === "subscription";
  const publishedSubscriptionTypes = subscriptionTypes.filter((type) =>
    metadata.data?.options.fund_type?.includes(type),
  );
  const visibleFundType =
    fundType === legacyOpenSubscriptionType &&
    publishedSubscriptionTypes.includes(openSubscriptionType)
      ? openSubscriptionType
      : fundType;
  function changeScope(value: string) {
    if (value === scope) return;
    if (subscription || value === "subscription") {
      setFundTypeEdit("");
      setUseLinkedTradingFilters(false);
      setGroup("all");
      setT0("all");
      setLimit20("all");
    }
    setScope(value);
  }
  const publication = result ?? metadata.data;
  const choices = (key: string) => [
    "all",
    ...(metadata.data?.options[key] ?? []),
  ];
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
            交易所
            <select value={market} onChange={(e) => setMarket(e.target.value)}>
              <option value="all">全部</option>
              <option value="1">沪市</option>
              <option value="0">深市</option>
            </select>
          </label>
          <label>
            基金范围
            <select value={scope} onChange={(e) => changeScope(e.target.value)}>
              <option value="listed">上市交易</option>
              <option value="subscription">仅场内申赎</option>
              <option value="unknown">未核实</option>
              <option value="all">全部</option>
            </select>
          </label>
          {subscription ? (
            <label>
              申赎基金类别
              <select
                value={visibleFundType}
                onChange={(e) => setFundTypeEdit(e.target.value)}
              >
                <option value="">全部申赎基金</option>
                {publishedSubscriptionTypes.map((type) => (
                  <option key={type} value={type}>
                    {type}
                  </option>
                ))}
                {visibleFundType &&
                  !publishedSubscriptionTypes.includes(visibleFundType) && (
                    <option value={visibleFundType}>{visibleFundType}</option>
                  )}
              </select>
            </label>
          ) : (
            <label>
              产品分类
              <select value={group} onChange={(e) => setGroup(e.target.value)}>
                <option value="all">全部</option>
                {Object.entries(groups).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label>
            管理方式
            <select value={style} onChange={(e) => setStyle(e.target.value)}>
              {choices("management_style").map((value) => (
                <option key={value} value={value}>
                  {value === "all" ? "全部" : value}
                </option>
              ))}
            </select>
          </label>
          <label>
            投资方向
            <select
              value={direction}
              onChange={(e) => setDirection(e.target.value)}
            >
              {choices("investment_direction").map((value) => (
                <option key={value} value={value}>
                  {value === "all" ? "全部" : value}
                </option>
              ))}
            </select>
          </label>
          <label>
            投资范围
            <select
              value={investmentScope}
              onChange={(e) => setInvestmentScope(e.target.value)}
            >
              {choices("investment_scope").map((value) => (
                <option key={value} value={value}>
                  {value === "all" ? "全部" : value}
                </option>
              ))}
            </select>
          </label>
          {!subscription && (
            <>
              <label>
                当日回转
                <select value={t0} onChange={(e) => setT0(e.target.value)}>
                  <option value="all">全部</option>
                  <option value="yes">可当日回转</option>
                  <option value="no">不可当日回转</option>
                  <option value="unknown">未核实</option>
                  <option value="not_applicable">不适用</option>
                </select>
              </label>
              <label>
                20%涨跌幅
                <select
                  value={limit20}
                  onChange={(e) => setLimit20(e.target.value)}
                >
                  <option value="all">全部</option>
                  <option value="applies">适用</option>
                  <option value="not_applies">不适用20%</option>
                  <option value="unknown">未核实</option>
                  <option value="not_applicable">不适用</option>
                </select>
              </label>
            </>
          )}
          <label>
            代码或名称
            <input
              value={search}
              placeholder="代码、名称、全拼或简拼"
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
        </div>
        {subscription && (limit20 !== "all" || linkedLimit20) && (
          <div
            role="group"
            aria-label="旧链接继承的条件"
            className="inline-notice"
          >
            {limit20 !== "all" && (
              <div>
                <span>20%涨跌幅状态 · {statusLabel(limit20)}</span>{" "}
                <button type="button" onClick={() => setLimit20("all")}>
                  清除20%涨跌幅状态
                </button>
              </div>
            )}
            {linkedLimit20 && (
              <div>
                <span>
                  旧版20%涨跌幅 ·{" "}
                  {statusLabel(
                    linkedLimit20 === "true"
                      ? "applies"
                      : linkedLimit20 === "false"
                        ? "not_applies"
                        : "unknown",
                  )}
                </span>{" "}
                <button
                  type="button"
                  onClick={() => setIgnoreLinkedLimit20(true)}
                >
                  清除旧版20%涨跌幅条件
                </button>
              </div>
            )}
          </div>
        )}
        <HistoryCutoffFields
          enabled={history}
          value={cutoff}
          onEnabled={(enabled) => {
            setHistory(enabled);
            if (!enabled) {
              setFixedVersion("");
              setFixedIndex("");
            }
          }}
          onChange={setCutoff}
        />
        {validation && <p role="alert">{validation}</p>}
        <button className="primary" disabled={!ready || busy}>
          查询数据
        </button>
      </form>
      {metadata.failure && (
        <p role="alert">
          基金名录概况读取失败
          <button onClick={metadata.refresh}>重读概况</button>
        </p>
      )}
      {metadata.busy && valid && <p role="status">正在读取基金名录概况…</p>}
      {publication && (
        <dl>
          <dt>基金目录版本</dt>
          <dd>
            <Technical>{publication.version ?? "无可用发布"}</Technical>
          </dd>
          <dt>官方指数快照</dt>
          <dd>
            <Technical>
              {publication.index_snapshot_id === "none"
                ? "未提供"
                : publication.index_snapshot_id}
            </Technical>
          </dd>
          <dt>查询截止（北京时间）</dt>
          <dd>{formatBeijingTime(publication.as_of)}</dd>
        </dl>
      )}
      {valid && (
        <RequestPreview request={{ method: "GET", path: requested || draft }} />
      )}
      {busy && <p role="status">正在查询本地基金名录…</p>}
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
            匹配 {result.total} 条基金 · 来源请求 {result.provider_requests}
          </p>
          <p>
            {Object.entries(groups)
              .map(
                ([key, label]) =>
                  `${label} ${result.product_group_counts[key] ?? 0}`,
              )
              .join(" · ")}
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
            label="基金名录结果"
            columns={[
              "代码",
              "基金名称",
              "产品分类",
              "投资属性",
              "交易属性",
              "跟踪目标与依据",
            ]}
            rows={result.rows.map((row) => ({
              id: row.fund_id,
              search: row.instrument + " " + row.name,
              cells: [
                row.instrument,
                row.full_name || row.name,
                row.access_scope === "subscription" &&
                row.fund_type &&
                subscriptionTypes.includes(row.fund_type)
                  ? row.fund_type
                  : groups[row.product_group ?? ""] || "未核实",
                [
                  ...row.management_style,
                  ...row.investment_direction,
                  ...row.investment_scope,
                ].join("、") || "未核实",
                `${statusLabel(row.turnaround_status)} · ${statusLabel(row.limit_20pct_status)}`,
                <details>
                  <summary>
                    {row.tracking_target?.name ||
                      (row.management_style.includes("主动")
                        ? "主动管理"
                        : "未核实")}
                  </summary>
                  <dl>
                    <dt>跟踪指数代码</dt>
                    <dd>{row.tracking_target?.code || "—"}</dd>
                    <dt>官方指数身份</dt>
                    <dd>
                      <Technical>
                        {row.index_link.official_id || "未核实"}
                      </Technical>
                    </dd>
                    <dt>业绩比较基准</dt>
                    <dd>{row.performance_benchmark || "未提供"}</dd>
                    <dt>分类本地可用时间</dt>
                    <dd>
                      {formatBeijingTime(
                        row.subtype_available_at ||
                          row.classification_available_at,
                      )}
                    </dd>
                    <dt>来源有效日期</dt>
                    <dd>{row.subtype_effective_from || "未提供"}</dd>
                    <dt>原始类别</dt>
                    <dd>{row.fund_type_raw || "未提供"}</dd>
                  </dl>
                </details>,
              ],
            }))}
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
        parameters: Record<string, string>;
        identity: string;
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
          <p>{doc.data.identity}</p>
          <CompactTable
            label="基金名录只读接口"
            headers={["接口", "路径"]}
            rows={Object.entries(doc.data.endpoints).map(([key, value]) => [
              key,
              <Technical>{value}</Technical>,
            ])}
          />
          <CompactTable
            label="基金名录查询参数"
            headers={["参数", "说明"]}
            rows={Object.entries(doc.data.parameters).map(([key, value]) => [
              key,
              value,
            ])}
          />
        </>
      )}
    </>
  );
}
function FundQuery(props: FamilyProps) {
  const fields = props.route.fields;
  const linked = [
    "access_scope",
    "fund_type",
    "limit_20pct_status",
    "limit_20pct",
  ].some((field) => fields.has(field));
  return <Query key={linked ? fields.toString() : ""} {...props} />;
}

export const TDX_FUND_ROSTER_READER: RuntimeAssetReader = {
  asset,
  title,
  historyCutoff: true,
  Query: FundQuery,
  ApiHelp: Help,
};
