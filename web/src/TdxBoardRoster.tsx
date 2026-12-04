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
import {
  beijingInputToIso,
  beijingInstantKey,
  formatBeijingTime,
  toBeijingIso,
} from "./beijingTime";
import { requestCpiJson, type CpiHttpExchange } from "./cpiTimeSeriesApi";
import type { FamilyProps, RuntimeAssetReader } from "./RuntimeFamily";
import { useVisiblePolling } from "./useVisiblePolling";
import { TDX_BOARD_KLINE_ASSET } from "./TdxLocalBoardKline";
import {
  BoardStatisticsHelp,
  BoardStatisticsQuery,
} from "./TdxBoardStatistics";
import { Technical } from "./WorkflowTable";

const asset = { identity: "mdf.market.tdx.sector.roster", revision: "r1" };
const title = "TDX 板块列表";
const prefix = "/api/r5/tdx/sector";
const categories = {
  all: "全部板块",
  industry: "行业板块",
  concept: "概念板块",
  style: "风格板块",
  region: "地区板块",
  statistics: "统计指数",
};
const industryScopes = {
  ordinary_l2: "普通行业二级",
  ordinary_detail: "普通细分行业",
  research_l1: "研究行业一级",
  research_l2: "研究行业二级",
  research_l3: "研究行业三级",
};
const statisticsUniverses: Record<string, string> = {
  all_a: "全 A 股",
  mainboard: "主板",
  chinext: "创业板",
  star: "科创板",
  beijing: "北证",
  etf: "ETF",
  reit: "REITs",
  convertible: "可转债",
  repo: "逆回购",
};
const taxonomyLabels: Record<string, string> = {
  ordinary: "普通行业",
  research: "研究行业",
  "tdxhy.tdx": "普通行业",
  "tdxhy.sw": "研究行业",
};
const quoteStates: Record<string, string> = {
  NATIVE_DAILY_FIELD_OUT_OF_RANGE: "使用原生统计字段",
  STATISTICS_QUOTE_UNVERIFIED: "历史版本尚未记录统计字段口径",
  STATISTICS_NATIVE_FIELDS: "通达信原生统计指标",
  MAPPING_UNVERIFIED: "未核实原生行情代码",
};
const statisticsSlots = ["open", "high", "low", "close"] as const;
const pageSizes = ["10", "20", "50", "100"];
type Category = keyof typeof categories;
type IndustryScope = keyof typeof industryScopes;
type Board = {
  sector_id: string;
  native_code: string;
  name: string;
  category: Category;
  taxonomy: string;
  level: number | null;
  quote_code: string | null;
  quote_state: string;
  statistics_universe?: string | null;
  statistics_unit?: string | null;
};
type Page = {
  rows: Board[];
  counts?: Partial<Record<Category, number>>;
  offset: number;
  total: number;
  next_offset: number | null;
  snapshot_id: string | null;
  search_as_of?: string;
  available_at?: string | null;
  statistics_pending?: { code: string; name: string }[];
  state: string;
};
type Detail = Board & {
  node?: { name: string; ref: string; parent: string | null } | null;
  evidence?: {
    directory_name?: string;
    statistics_evidence?: {
      definition: string;
      file: string;
      line: number;
      context_line?: number;
    };
    statistics_daily_fields?: Partial<
      Record<(typeof statisticsSlots)[number], string>
    >;
    statistics_daily_field_evidence?: {
      kind: string;
      file?: string;
      line?: number;
      code?: string;
      day?: string;
    };
    unit?: string;
  };
  memberships?: string[];
  originals?: { sha256: string }[];
};
type Publication = { snapshot: string; cutoff: string };

function queryCategory(value: string | null): Category {
  return value && Object.hasOwn(categories, value)
    ? (value as Category)
    : "all";
}

function queryScope(value: string | null): IndustryScope {
  return value && Object.hasOwn(industryScopes, value)
    ? (value as IndustryScope)
    : "ordinary_detail";
}

function membershipLabel(value: string) {
  const [category, scope] = value.split(":");
  const label = Object.hasOwn(categories, category)
    ? categories[category as Category]
    : category;
  return scope && Object.hasOwn(industryScopes, scope)
    ? label + " · " + industryScopes[scope as IndustryScope]
    : label;
}

function verifyPage(
  page: Page,
  snapshot: string | null,
  cutoff: string,
  offset: number,
) {
  if (snapshot && snapshot !== page.snapshot_id)
    throw Error("tdx_board_snapshot_mismatch");
  if (
    cutoff &&
    (page.snapshot_id || page.search_as_of) &&
    beijingInstantKey(cutoff) !== beijingInstantKey(page.search_as_of)
  )
    throw Error("tdx_board_cutoff_mismatch");
  if (page.snapshot_id && offset !== page.offset)
    throw Error("tdx_board_offset_mismatch");
}

function Evidence({
  transport,
  generation,
  board,
  publication,
  onClose,
}: Pick<FamilyProps, "transport" | "generation"> & {
  board: Board;
  publication: Publication;
  onClose: () => void;
}) {
  const params = new URLSearchParams({
    sector_id: board.sector_id,
    snapshot_id: publication.snapshot,
    as_of: publication.cutoff,
  });
  const path = prefix + "/detail?" + params;
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const resource = useVisiblePolling(
    async (signal) => {
      const data = await requestCpiJson<{ row: Detail; snapshot_id: string }>(
        transport,
        path,
        { signal },
        60000,
        setExchange,
      );
      if (data.snapshot_id !== publication.snapshot)
        throw Error("tdx_board_detail_snapshot_mismatch");
      if (data.row.sector_id !== board.sector_id)
        throw Error("tdx_board_identity_mismatch");
      return data.row;
    },
    [transport, generation, path, board.sector_id, publication.snapshot],
    true,
    undefined,
    false,
  );
  const detail = resource.data;
  const originals = new Set(detail?.originals?.map((item) => item.sha256));
  return (
    <section className="board-evidence" aria-label="板块证据详情">
      <div className="actions">
        <h4>
          {board.native_code} {board.name}
        </h4>
        <button type="button" onClick={onClose}>
          关闭详情
        </button>
      </div>
      {resource.busy && <p role="status">正在读取板块证据</p>}
      {resource.failure && <p role="alert">未取得板块证据</p>}
      {detail && (
        <>
          {detail.node && (
            <p>
              分类节点 {detail.node.ref} {detail.node.name}，父节点{" "}
              {detail.node.parent ?? "无"}
            </p>
          )}
          {detail.memberships && detail.memberships.length > 0 && (
            <dl className="fact">
              <div>
                <dt>所属目录</dt>
                <dd>{detail.memberships.map(membershipLabel).join("、")}</dd>
              </div>
            </dl>
          )}
          {detail.evidence?.directory_name && (
            <p>代码名录名称 {detail.evidence.directory_name}</p>
          )}
          {quoteStates[detail.quote_state] && (
            <p>{quoteStates[detail.quote_state]}</p>
          )}
          {detail.evidence?.statistics_evidence && (
            <p>
              {detail.evidence.statistics_evidence.definition}（
              {detail.evidence.statistics_evidence.file} 第{" "}
              {detail.evidence.statistics_evidence.line}
              {detail.evidence.statistics_evidence.context_line &&
                "、" + detail.evidence.statistics_evidence.context_line}{" "}
              行）
            </p>
          )}
          {detail.evidence?.statistics_daily_fields && (
            <div aria-label="日线统计字段">
              <h5>日线统计字段</h5>
              <dl className="fact">
                {statisticsSlots.map((slot) => {
                  const label =
                    detail.evidence?.statistics_daily_fields?.[slot];
                  return label ? (
                    <div key={slot}>
                      <dt>{slot.toUpperCase()}</dt>
                      <dd>{label}</dd>
                    </div>
                  ) : null;
                })}
              </dl>
              {detail.evidence.statistics_daily_field_evidence?.kind ===
                "client_labels_and_native_day" && (
                <p className="small">
                  依据通达信{" "}
                  {detail.evidence.statistics_daily_field_evidence.code ??
                    detail.native_code}{" "}
                  日线标签与原生回包。
                </p>
              )}
              {detail.evidence.statistics_daily_field_evidence?.kind ===
                "vendor_help" && (
                <p className="small">
                  依据 {detail.evidence.statistics_daily_field_evidence.file} 第{" "}
                  {detail.evidence.statistics_daily_field_evidence.line} 行。
                </p>
              )}
            </div>
          )}
          {detail.evidence?.unit && <p>计量单位 {detail.evidence.unit}</p>}
          {originals.size > 0 && (
            <ul aria-label="原件摘要">
              {[...originals].map((sha256) => (
                <li key={sha256}>
                  SHA-256 <Technical>{sha256}</Technical>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
      <details>
        <summary>详情请求与原始响应</summary>
        <RequestPreview request={{ method: "GET", path }} />
        {exchange && <HttpExchangePanel exchange={exchange} showBody={true} />}
      </details>
    </section>
  );
}

function Query({ transport, generation, route, navigate }: FamilyProps) {
  const [category, setCategory] = useState(() =>
    queryCategory(route.fields.get("category")),
  );
  const [scope, setScope] = useState(() =>
    queryScope(route.fields.get("industry_scope")),
  );
  const [search, setSearch] = useState(route.fields.get("search") ?? "");
  const [limit, setLimit] = useState(() => {
    const value = route.fields.get("limit") ?? "";
    return pageSizes.includes(value) ? value : "20";
  });
  const [history, setHistory] = useState(route.fields.has("as_of"));
  const [cutoff, setCutoff] = useState(() =>
    toBeijingIso(route.fields.get("as_of") ?? "").replace(/\+08:00$/, ""),
  );
  const [fixed, setFixed] = useState<Publication | null>(() => {
    const snapshot = route.fields.get("version");
    const cutoff = route.fields.get("as_of");
    return snapshot && cutoff ? { snapshot, cutoff } : null;
  });
  const [offset, setOffset] = useState(0);
  const [reload, setReload] = useState(0);
  const [page, setPage] = useState<Page | null>(null);
  const [exchange, setExchange] = useState<CpiHttpExchange | null>(null);
  const [selected, setSelected] = useState<Board | null>(null);
  const [statisticsBoard, setStatisticsBoard] = useState<Board | null>(null);
  const statisticsTrigger = useRef<HTMLButtonElement>(null);
  const [view, setView] = useState("table");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState(true);
  const cutoffIso = fixed?.cutoff || (history ? beijingInputToIso(cutoff) : "");
  const snapshot = fixed?.snapshot ?? null;
  const params = new URLSearchParams({
    category,
    summary: "true",
    search: search.trim(),
    limit,
    offset: String(offset),
    industry_scope: scope,
  });
  if (cutoffIso) params.set("as_of", cutoffIso);
  if (snapshot) params.set("snapshot_id", snapshot);
  const path = history && !cutoffIso ? "" : prefix + "/query?" + params;
  const hasIndustry = category === "all" || category === "industry";
  const statistics = category === "statistics";

  useEffect(() => {
    setNotice("");
    setExchange(null);
    setPage(null);
    if (!path) {
      setPending(false);
      return;
    }
    const controller = new AbortController();
    setPending(true);
    const timer = window.setTimeout(() => {
      void requestCpiJson<Page>(
        transport,
        path,
        { signal: controller.signal },
        60000,
        (value) => {
          if (!controller.signal.aborted) setExchange(value);
        },
      )
        .then((value) => {
          if (controller.signal.aborted) return;
          verifyPage(value, snapshot, cutoffIso, offset);
          setPage(value);
        })
        .catch(() => {
          if (!controller.signal.aborted) setNotice("目录读取失败。");
        })
        .finally(() => {
          if (!controller.signal.aborted) setPending(false);
        });
    }, 250);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [transport, generation, path, reload, snapshot, cutoffIso, offset]);

  function reset() {
    setOffset(0);
    setSelected(null);
    setStatisticsBoard(null);
    setFixed(null);
  }

  const publication =
    page?.snapshot_id && page.search_as_of
      ? { snapshot: page.snapshot_id, cutoff: page.search_as_of }
      : null;

  return (
    <div className="tdx-board-catalog">
      <div className="actions" role="group" aria-label="板块分类">
        {(Object.keys(categories) as Category[]).map((item) => (
          <button
            key={item}
            type="button"
            aria-pressed={category === item}
            onClick={() => {
              setCategory(item);
              reset();
            }}
          >
            {categories[item]}
            {page?.counts?.[item] === undefined
              ? null
              : " " + page.counts[item].toLocaleString("zh-CN")}
          </button>
        ))}
      </div>
      <form
        className="board-directory-form"
        onSubmit={(event) => {
          event.preventDefault();
          if (!pending && path) {
            setSelected(null);
            setStatisticsBoard(null);
            setReload((value) => value + 1);
          }
        }}
      >
        <div className="board-filters">
          <label>
            代码或名称
            <input
              type="search"
              aria-label="搜索板块"
              value={search}
              maxLength={128}
              placeholder="代码、名称、全拼或简拼"
              onChange={(event) => {
                setSearch(event.target.value);
                reset();
              }}
            />
          </label>
          {hasIndustry && (
            <label>
              行业口径
              <select
                aria-label="行业口径"
                value={scope}
                onChange={(event) => {
                  setScope(queryScope(event.target.value));
                  reset();
                }}
              >
                {(Object.keys(industryScopes) as IndustryScope[]).map(
                  (item) => (
                    <option key={item} value={item}>
                      {industryScopes[item]}
                    </option>
                  ),
                )}
              </select>
            </label>
          )}
          <button type="submit" className="primary" disabled={pending || !path}>
            {notice ? "重试查询" : "查询数据"}
          </button>
        </div>
        <details open={history || undefined}>
          <summary>更多筛选{history && " · 历史截止已启用"}</summary>
          <HistoryCutoffFields
            enabled={history}
            value={cutoff}
            onEnabled={(value) => {
              setHistory(value);
              reset();
            }}
            onChange={(value) => {
              setCutoff(value);
              reset();
            }}
          />
        </details>
        {fixed && (
          <div className="actions">
            <button type="button" disabled={pending} onClick={reset}>
              解除固定快照
            </button>
          </div>
        )}
      </form>
      {path && <RequestPreview request={{ method: "GET", path }} />}
      <div className="board-result-bar">
        <p role={notice ? "alert" : "status"}>
          {notice ||
            (pending
              ? "正在读取板块列表"
              : history && !cutoffIso
                ? "请选择历史截止时间"
                : page?.state === "CATEGORY_UNAVAILABLE"
                  ? "此截止时间暂无已核实的板块发布"
                  : page
                    ? "匹配 " + page.total.toLocaleString("zh-CN") + " 项"
                    : "")}
        </p>
        {(page || exchange) && (
          <QueryResultTabs label={title} value={view} onChange={setView} />
        )}
      </div>
      {exchange && (
        <HttpExchangePanel exchange={exchange} showBody={view === "raw"} />
      )}
      {page && (
        <div className="board-results">
          {statistics && Boolean(page.statistics_pending?.length) && (
            <details>
              <summary>
                {page.statistics_pending?.length} 项候选待逐码核实
              </summary>
              <ul>
                {page.statistics_pending?.map((item) => (
                  <li key={item.code}>
                    {item.code} {item.name}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {view === "table" && (
            <CompactTable
              label="TDX 板块列表结果"
              headers={
                statistics
                  ? ["代码", "名称", "统计范围", "单位", "操作"]
                  : ["代码", "名称", "分类", "原生行情代码", "操作"]
              }
              rows={page.rows.map((row) => [
                row.native_code,
                row.name,
                ...(statistics
                  ? [
                      statisticsUniverses[row.statistics_universe ?? ""] ?? "—",
                      row.statistics_unit ?? "—",
                    ]
                  : [
                      [
                        taxonomyLabels[row.taxonomy] ??
                          categories[row.category],
                        row.level ? row.level + "级" : "",
                      ]
                        .filter(Boolean)
                        .join(" · "),
                      row.quote_code ?? "未核实",
                    ]),
                publication && row.sector_id.startsWith("tdx:board:") ? (
                  <div className="actions">
                    <button
                      type="button"
                      className="text-link"
                      aria-label={"板块详情 " + row.native_code}
                      onClick={() => {
                        setStatisticsBoard(null);
                        setSelected(row);
                      }}
                    >
                      详情
                    </button>
                    {row.category === "statistics" && (
                      <button
                        type="button"
                        aria-label={"查询统计值 " + row.native_code}
                        onClick={(event) => {
                          statisticsTrigger.current = event.currentTarget;
                          setSelected(null);
                          setStatisticsBoard(row);
                        }}
                      >
                        查询统计值
                      </button>
                    )}
                    {row.category !== "statistics" &&
                      row.quote_code &&
                      row.quote_state === "NATIVE_CODE" && (
                        <button
                          type="button"
                          onClick={() =>
                            navigate("assets", {
                              asset: TDX_BOARD_KLINE_ASSET.identity,
                              asset_revision: TDX_BOARD_KLINE_ASSET.revision,
                              tab: "local",
                              sector_id: row.sector_id,
                              board_version: publication.snapshot,
                              as_of: publication.cutoff,
                            })
                          }
                        >
                          查询 K 线
                        </button>
                      )}
                  </div>
                ) : null,
              ])}
            />
          )}
          <div className="actions board-result-footer">
            {page.available_at && (
              <p className="small">
                名录可用时间 · {formatBeijingTime(page.available_at)}
              </p>
            )}
            <label>
              每页条数
              <select
                aria-label="每页条数"
                value={limit}
                onChange={(event) => {
                  setLimit(event.target.value);
                  reset();
                }}
              >
                {pageSizes.map((value) => (
                  <option key={value}>{value}</option>
                ))}
              </select>
            </label>
            <QueryPagination
              label={title}
              offset={page.offset}
              pageSize={Number(limit)}
              total={page.total}
              nextOffset={publication ? page.next_offset : null}
              pending={pending}
              onPage={(value) => {
                if (!publication) return;
                setSelected(null);
                setStatisticsBoard(null);
                setFixed(publication);
                setOffset(value);
              }}
            />
          </div>
          {publication && statisticsBoard && (
            <BoardStatisticsQuery
              key={statisticsBoard.sector_id + "@" + publication.cutoff}
              initialCode={statisticsBoard.native_code}
              initialCutoff={publication.cutoff}
              transport={transport}
              generation={generation}
              onClose={() => {
                setStatisticsBoard(null);
                statisticsTrigger.current?.focus();
              }}
            />
          )}
          {publication && selected && (
            <Evidence
              key={selected.sector_id}
              board={selected}
              publication={publication}
              transport={transport}
              generation={generation}
              onClose={() => setSelected(null)}
            />
          )}
        </div>
      )}
    </div>
  );
}

function Help({ transport, generation }: FamilyProps) {
  const path = prefix + "/help";
  const resource = useVisiblePolling(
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
      <BoardStatisticsHelp transport={transport} generation={generation} />
      {resource.busy && <p role="status">正在读取接口说明…</p>}
      {resource.failure && (
        <p role="alert">
          接口说明读取失败
          <button onClick={resource.refresh}>重读接口说明</button>
        </p>
      )}
      {resource.data && (
        <>
          <CompactTable
            label="板块名录只读接口"
            headers={["接口", "路径"]}
            rows={Object.entries(resource.data.endpoints).map(
              ([name, endpoint]) => [name, <code>{endpoint}</code>],
            )}
          />
          <CompactTable
            label="板块名录查询参数"
            headers={["参数", "说明"]}
            rows={Object.entries(resource.data.parameters).map(
              ([name, value]) => [
                name,
                Array.isArray(value) ? value.join(" / ") : value,
              ],
            )}
          />
          {Boolean(resource.data.notes?.length) && (
            <ul>
              {resource.data.notes?.map((note) => (
                <li key={note}>{note}</li>
              ))}
            </ul>
          )}
        </>
      )}
    </>
  );
}

export const TDX_BOARD_ROSTER_READER: RuntimeAssetReader = {
  asset,
  title,
  historyCutoff: true,
  Query,
  ApiHelp: Help,
};
