import "./offlineTestSetup";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "./App";
import type { Transport } from "./api";
import { FamilyAssetReader } from "./RuntimeFamily";
import { TDX_LOCAL_ETF_KLINE_READER } from "./TdxLocalEtfKline";

afterEach(() => {
  cleanup();
  location.hash = "";
  sessionStorage.clear();
  vi.useRealTimers();
});
const prefix = "/api/r5/tdx/etf/daily";
const pub = {
  as_of: "2026-05-11T18:00:00.123456+08:00",
  catalog_version: "synthetic-roster",
  version: null,
};
const row = {
  market: 1,
  instrument: "519990",
  name: "样本沪ETF",
  trading_day: "2026-05-08",
  open: 4000,
  high: 4200,
  low: 3900,
  close: 4100,
  volume: 123,
  amount: 987000,
  prices: { open: "4", high: "4.2", low: "3.9", close: "4.1" },
  amount_yuan: "987",
  volume_lots: 123,
  economic_units: "go-v1.0.0-native-r1",
  version: "synthetic-day-a",
  available_at: "2026-05-11T09:00:00Z",
};
function response(url: URL) {
  const period = url.searchParams.get("period") ?? "1d";
  const offset = Number(url.searchParams.get("offset") ?? "0");
  const pins = {
    ...pub,
    period,
    version: period === "1w" ? "synthetic-week-a" : null,
    as_of: url.searchParams.get("as_of") ?? pub.as_of,
  };
  if (url.pathname.endsWith("/instruments"))
    return Response.json({
      ...pins,
      rows: [{ ...row }, { ...row, market: 0, name: "样本同码深ETF" }],
      provider_requests: 0,
      total: 2,
      limit: 50,
      offset: 0,
      next_offset: null,
    });
  if (url.pathname.endsWith("/help"))
    return Response.json({
      query_parameters: { market: "市场＋代码身份", period: "1d/1w" },
      boundaries: ["零上游，本地缺口"],
    });
  return Response.json({
    ...pins,
    provider_requests: 0,
    local_only: true,
    offset,
    total: 51,
    limit: 50,
    next_offset: offset ? null : 50,
    calendar: {
      open_sessions: 5,
      unknown_days: 0,
      unclosed_sessions: 4,
      closure_reasons: ["WEEKEND"],
    },
    rows: [
      {
        ...row,
        market: Number(url.searchParams.get("market") ?? "1"),
        ...(period === "1w"
          ? {
              version: pins.version,
              week_start: offset ? "2026-05-04" : "2026-05-11",
              week_end: offset ? "2026-05-08" : "2026-05-15",
              source_trading_day: "2026-05-11",
              is_final: !!offset,
              snapshot_available_at: pub.as_of,
              received_at_raw: "2026-05-11T09:00:00.123456789Z",
            }
          : {}),
      },
    ],
  });
}
function fixture(
  urls: URL[],
  change?: (url: URL) => Response | undefined,
): Transport {
  return async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    urls.push(url);
    return change?.(url) ?? response(url);
  };
}
function setup(transport: Transport, fields = new URLSearchParams()) {
  const navigate = vi.fn();
  render(
    <FamilyAssetReader
      family={TDX_LOCAL_ETF_KLINE_READER}
      transport={transport}
      route={{ view: "assets", invalid: false, fields }}
      navigate={navigate}
      generation={0}
    />,
  );
  return navigate;
}
const change = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const query = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: "查询数据" });
async function select(market = 1) {
  fireEvent.click(screen.getByRole("button", { name: "搜索名录与留存" }));
  await screen.findByRole("option", { name: /SH 519990/ });
  change("ETF 标的", `${market}:519990`);
}

it("uses exchange/code, preserves precise history, and pins daily pagination without collapsing row versions", async () => {
  const urls: URL[] = [];
  const navigate = setup(fixture(urls));
  fireEvent.click(screen.getByRole("checkbox", { name: "历史截止查询" }));
  change("截止时间（北京时间）", "2026-05-11T18:00:00.123456");
  change("开始日期", "2026-05-07");
  change("结束日期", "2026-05-08");
  await select(0);
  fireEvent.click(query());
  const table = await screen.findByRole("table", { name: "ETF K线结果" });
  expect(within(table).getByText("SZ 519990")).toBeTruthy();
  expect(within(table).getByText("4.1")).toBeTruthy();
  expect(urls.filter((u) => u.pathname.endsWith("/query"))).toHaveLength(1);
  fireEvent.click(
    within(screen.getByLabelText("沪深 ETF 原生 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await waitFor(() =>
    expect(urls.filter((u) => u.pathname.endsWith("/query"))).toHaveLength(2),
  );
  const next = urls.at(-1)!;
  expect(next.searchParams.get("as_of")).toBe(pub.as_of);
  expect(next.searchParams.get("catalog_version")).toBe(pub.catalog_version);
  expect(next.searchParams.has("version")).toBe(false);
  expect(next.searchParams.get("market")).toBe("0");
  await waitFor(() => expect(query().disabled).toBe(false));
  expect(
    within(screen.getByRole("region", { name: "请求预览" })).getByLabelText(
      "请求 URL",
    ).textContent,
  ).toContain("offset=50");
  expect(
    screen.getByRole("region", { name: "本次原始响应" }).textContent,
  ).toMatch(/200/);
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  expect(screen.getByLabelText("原始 HTTP 正文").textContent).toContain(
    '"provider_requests":0',
  );
  fireEvent.click(screen.getByRole("button", { name: "查看同截止基金名录" }));
  expect(navigate).toHaveBeenCalledWith(
    "assets",
    expect.objectContaining({
      asset: "mdf.market.tdx.etf.directory",
      as_of: pub.as_of,
    }),
  );
  change("顺序", "asc");
  expect(screen.queryByRole("table", { name: "ETF K线结果" })).toBeNull();
});

it("switches period on the primary route, shows native unfinished week and pins the selected release", async () => {
  const urls: URL[] = [];
  setup(fixture(urls));
  change("周期", "1w");
  change("开始日期", "2026-05-04");
  change("结束日期", "2026-05-15");
  await select();
  fireEvent.click(query());
  const table = await screen.findByRole("table", { name: "ETF K线结果" });
  expect(within(table).getByText("未收周")).toBeTruthy();
  expect(
    within(table).getByText("2026-05-11T09:00:00.123456789Z"),
  ).toBeTruthy();
  fireEvent.click(
    within(screen.getByLabelText("沪深 ETF 原生 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await within(table).findByText("已收周");
  expect(urls.at(-1)?.pathname).toBe(prefix + "/query");
  expect(urls.at(-1)?.searchParams.get("version")).toBe("synthetic-week-a");
  change("查询方式", "cross");
  change("交易日", "2026-05-06");
  fireEvent.click(query());
  await screen.findByRole("table", { name: "ETF K线结果" });
  const cross = urls.at(-1)!;
  expect(cross.searchParams.get("start")).toBe("2026-05-06");
  expect(cross.searchParams.get("end")).toBe("2026-05-06");
  expect(cross.searchParams.has("instrument")).toBe(false);
});

it("keeps a valid page on HTTP failure and rejects wrong identity/cutoff without another implicit query", async () => {
  const urls: URL[] = [];
  let fail = true;
  setup(
    fixture(urls, (url) => {
      if (url.searchParams.get("offset") !== "50") return;
      if (fail)
        return Response.json(
          { classification: "tdx_etf_read_unavailable", provider_requests: 0 },
          { status: 503 },
        );
      return Response.json({
        ...pub,
        as_of: "2026-05-12T00:00:00Z",
        period: "1d",
        rows: [],
        offset: 50,
        provider_requests: 0,
        local_only: true,
      });
    }),
  );
  change("查询方式", "latest");
  fireEvent.click(query());
  const table = await screen.findByRole("table", { name: "ETF K线结果" });
  fireEvent.click(
    within(screen.getByLabelText("沪深 ETF 原生 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await screen.findByRole("alert");
  expect(within(table).getByText("4.1")).toBeTruthy();
  fail = false;
  fireEvent.click(
    within(screen.getByLabelText("沪深 ETF 原生 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await screen.findByText("tdx_etf_kline_scope_mismatch");
  expect(urls.filter((url) => url.pathname.endsWith("/query"))).toHaveLength(3);
  expect(within(table).getByText("4.1")).toBeTruthy();
});

it("enters the readonly reader through the actual catalog and loads API help", async () => {
  const urls: URL[] = [];
  const asset = TDX_LOCAL_ETF_KLINE_READER.asset;
  const transport = fixture(urls, (url) =>
    url.pathname === "/api/r5/packages"
      ? Response.json({
          status: "OK",
          packages: [
            {
              package_id: "tdx",
              name: "TDX",
              history_completeness: "COMPLETE",
              capabilities: [
                {
                  capability_id: "etf_daily_candidate",
                  definition_ref: asset,
                  title: "沪深 ETF 原生 K 线",
                },
              ],
              assets: [
                {
                  identity: asset.identity,
                  revisions: [
                    {
                      definition_ref: asset,
                      capability_enabled: true,
                      source_entries: [],
                      collect: { eligible: false },
                      plan: { eligible: false },
                    },
                  ],
                },
              ],
            },
          ],
        })
      : undefined,
  );
  location.hash = "ui=r5&view=assets";
  render(<App transport={transport} />);
  fireEvent.click(
    await screen.findByRole("button", { name: /^选择 沪深 ETF 原生 K 线/ }),
  );
  expect(new URLSearchParams(location.hash.slice(1)).get("asset")).toBe(
    asset.identity,
  );
  expect(screen.queryByRole("button", { name: "采集数据" })).toBeNull();
  change("查询方式", "latest");
  fireEvent.click(query());
  await screen.findByRole("table", { name: "ETF K线结果" });
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  await screen.findByRole("table", { name: "ETF K线查询参数" });
  expect(urls.filter((u) => u.pathname === prefix + "/help")).toHaveLength(1);
});

it("restores fractional route cutoff and cancels an obsolete in-flight result after edits", async () => {
  const urls: URL[] = [];
  let complete: ((response: Response) => void) | undefined;
  setup(
    async (input, init) => {
      const url = new URL(String(input), "https://fixture.invalid");
      urls.push(url);
      if (url.pathname.endsWith("/query")) {
        expect(init?.signal).toBeTruthy();
        return await new Promise<Response>((resolve) => {
          complete = resolve;
        });
      }
      return response(url);
    },
    new URLSearchParams({ as_of: pub.as_of }),
  );
  expect(
    (screen.getByLabelText("截止时间（北京时间）") as HTMLInputElement).value,
  ).toBe("2026-05-11T18:00:00.123456");
  change("查询方式", "latest");
  fireEvent.click(query());
  await waitFor(() => expect(complete).toBeTruthy());
  change("顺序", "asc");
  complete!(response(urls[0]));
  await waitFor(() => expect(query().disabled).toBe(false));
  expect(screen.queryByRole("table", { name: "ETF K线结果" })).toBeNull();
});

it("rejects the other market even when the returned ETF code matches", async () => {
  const urls: URL[] = [];
  setup(
    fixture(urls, (url) => {
      if (!url.pathname.endsWith("/query")) return;
      return Response.json({
        ...pub,
        period: "1d",
        offset: 0,
        rows: [row],
        provider_requests: 0,
        local_only: true,
      });
    }),
  );
  change("开始日期", "2026-05-07");
  change("结束日期", "2026-05-08");
  await select(0);
  fireEvent.click(query());
  await screen.findByText("tdx_etf_kline_scope_mismatch");
  expect(screen.queryByRole("table", { name: "ETF K线结果" })).toBeNull();
  expect(urls.filter((url) => url.pathname.endsWith("/query"))).toHaveLength(1);
});

const sourceOptIn = () =>
  screen.getByRole<HTMLInputElement>("checkbox", {
    name: "允许近期周线临时回源",
  });

function fixedRecentWeek() {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-05-13T09:30:00Z"));
}

function weeklyResult() {
  return {
    ...pub,
    period: "1w",
    version: "synthetic-week-a",
    offset: 0,
    total: 2,
    limit: 50,
    next_offset: null,
    calendar: null,
  };
}

function isSourceQuery(url: URL) {
  return (
    url.pathname.endsWith("/query") &&
    url.searchParams.get("local_only") === "false"
  );
}

it("uses daily-derived weeks without a raw picker version and distinguishes opt-in temporary rows", async () => {
  fixedRecentWeek();
  const urls: URL[] = [];
  setup(
    fixture(urls, (url) =>
      isSourceQuery(url)
        ? Response.json({
            ...weeklyResult(),
            provider_requests: 1,
            provider_requests_complete: false,
            local_only: false,
            readthrough: {
              state: "FILLED",
              attempted: true,
              requested_weeks: ["2026-05-04", "2026-05-11"],
              filled_weeks: ["2026-05-11"],
            },
            rows: [
              {
                ...row,
                storage: "published",
                week_start: "2026-05-04",
                week_end: "2026-05-08",
                source_trading_day: "2026-05-08",
                is_final: true,
                version: "synthetic-retained-week",
              },
              {
                ...row,
                storage: "temporary",
                week_start: "2026-05-11",
                week_end: "2026-05-15",
                source_trading_day: "2026-05-13",
                is_final: false,
                version: null,
                available_at: null,
                snapshot_available_at: null,
                received_at: "2026-05-13T09:25:00Z",
                received_at_raw: "2026-05-13T09:25:00.123456789Z",
              },
            ],
          })
        : url.pathname.endsWith("/query")
          ? Response.json({
              ...weeklyResult(),
              version: null,
              provider_requests: 0,
              local_only: true,
              rows: [
                {
                  ...row,
                  source_mode: "derived_daily",
                  storage: "derived",
                  week_start: "2026-05-11",
                  week_end: "2026-05-15",
                  version: null,
                },
              ],
            })
          : undefined,
    ),
  );
  change("周期", "1w");
  change("开始日期", "2026-05-04");
  change("结束日期", "2026-05-13");
  await select();
  expect(sourceOptIn().disabled).toBe(false);
  expect(sourceOptIn().checked).toBe(false);
  fireEvent.click(query());
  await screen.findByRole("table", { name: "ETF K线结果" });
  const local = urls.filter((url) => url.pathname.endsWith("/query"))[0];
  expect(local.searchParams.get("local_only")).toBe("true");
  expect(local.searchParams.has("version")).toBe(false);
  expect(local.searchParams.get("catalog_version")).toBe(pub.catalog_version);
  expect(screen.getByText("日 K 合成")).toBeTruthy();
  await waitFor(() => expect(sourceOptIn().disabled).toBe(false));
  fireEvent.click(sourceOptIn());
  expect(urls.filter(isSourceQuery)).toHaveLength(0);
  expect(
    within(screen.getByRole("region", { name: "请求预览" })).getByLabelText(
      "请求 URL",
    ).textContent,
  ).toContain("local_only=false");
  fireEvent.click(query());
  expect(
    await screen.findByText(/临时补取 1 \/ 2 周，部分缺口待补/),
  ).toBeTruthy();
  expect(screen.getByText(/来源请求 至少 1（计数未完整核实）/)).toBeTruthy();
  const temp = urls.find(isSourceQuery)!;
  expect(temp.searchParams.get("market")).toBe("1");
  expect(temp.searchParams.get("instrument")).toBe("519990");
  expect(temp.searchParams.get("period")).toBe("1w");
  for (const key of ["version", "catalog_version", "as_of"]) {
    expect(temp.searchParams.has(key)).toBe(false);
  }
  const table = within(
    await screen.findByRole("table", { name: "ETF K线结果" }),
  );
  expect(table.getByText("原生周 K")).toBeTruthy();
  expect(table.getByText("临时回源")).toBeTruthy();
  expect(table.getByText("临时，未发布")).toBeTruthy();
  expect(table.getByText("synthetic-retained-week")).toBeTruthy();
  expect(table.getByText("2026-05-13T09:25:00.123456789Z")).toBeTruthy();
  expect(table.getByText("未收周")).toBeTruthy();
  expect(table.getByText("已收周")).toBeTruthy();
});

it("keeps out-of-scope weeks and cross-sections local and clears consent when the dates change", async () => {
  fixedRecentWeek();
  const urls: URL[] = [];
  setup(fixture(urls));
  change("周期", "1w");
  change("开始日期", "2026-04-12");
  change("结束日期", "2026-05-13");
  await select();
  expect(sourceOptIn().disabled).toBe(true);
  change("开始日期", "2026-04-13");
  expect(sourceOptIn().disabled).toBe(false);
  fireEvent.click(sourceOptIn());
  change("结束日期", "2026-05-12");
  expect(sourceOptIn().checked).toBe(false);
  change("查询方式", "cross");
  change("交易日", "2026-05-13");
  expect(sourceOptIn().disabled).toBe(true);
  await waitFor(() => expect(query().disabled).toBe(false));
  fireEvent.click(query());
  await screen.findByRole("table", { name: "ETF K线结果" });
  expect(urls.filter(isSourceQuery)).toHaveLength(0);
  expect(urls.at(-1)?.searchParams.get("local_only")).toBe("true");
});

it("locks a route time or user historical query to the local reader", async () => {
  fixedRecentWeek();
  const urls: URL[] = [];
  setup(
    fixture(urls),
    new URLSearchParams({ as_of: pub.as_of, version: "synthetic-week-a" }),
  );
  change("周期", "1w");
  change("开始日期", "2026-05-04");
  change("结束日期", "2026-05-13");
  await select();
  expect(sourceOptIn().disabled).toBe(true);
  fireEvent.click(query());
  await screen.findByRole("table", { name: "ETF K线结果" });
  expect(urls.filter(isSourceQuery)).toHaveLength(0);
  expect(urls.at(-1)?.searchParams.get("as_of")).toBe(pub.as_of);
});

it("renders authoritative pending and unassembled local fallback without inventing a temporary row", async () => {
  fixedRecentWeek();
  const urls: URL[] = [];
  let asLocal = false;
  setup(
    fixture(urls, (url) =>
      isSourceQuery(url)
        ? Response.json({
            ...weeklyResult(),
            rows: [],
            total: 0,
            provider_requests: asLocal ? 0 : 1,
            local_only: asLocal,
            ...(asLocal
              ? {}
              : {
                  readthrough: {
                    state: "NO_QUOTE",
                    attempted: true,
                    filled_weeks: [],
                    requested_weeks: ["2026-05-11"],
                  },
                }),
          })
        : undefined,
    ),
  );
  change("周期", "1w");
  change("开始日期", "2026-05-11");
  change("结束日期", "2026-05-13");
  await select();
  fireEvent.click(sourceOptIn());
  fireEvent.click(query());
  expect(await screen.findByText(/本次未取得可用周线，缺口待补/)).toBeTruthy();
  expect(screen.queryByRole("table", { name: "ETF K线结果" })).toBeNull();
  await waitFor(() => expect(query().disabled).toBe(false));
  asLocal = true;
  fireEvent.click(query());
  expect(await screen.findByText(/本次按本地返回/)).toBeTruthy();
  expect(screen.queryByRole("table", { name: "ETF K线结果" })).toBeNull();
});
