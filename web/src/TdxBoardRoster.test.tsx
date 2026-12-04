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
import type { Transport } from "./api";
import { FamilyAssetReader } from "./RuntimeFamily";
import {
  READ_ONLY_RUNTIME_ASSET_READERS,
  RUNTIME_FAMILIES,
} from "./runtimeFamilies";
import { TDX_BOARD_ROSTER_READER } from "./TdxBoardRoster";

const prefix = "/api/r5/tdx/sector";
const snapshot = "synthetic-board-release";
const asOf = "2026-11-29T10:40:09.123456Z";
const row = {
  sector_id: "tdx:board:sh:880901",
  native_code: "880901",
  name: "样本板块",
  category: "industry",
  taxonomy: "ordinary",
  level: 2,
  quote_code: "880901",
  quote_state: "NATIVE_CODE",
};
const statistics = {
  ...row,
  sector_id: "tdx:board:sh:880006",
  native_code: "880006",
  name: "停板家数",
  category: "statistics",
  statistics_universe: "all_a",
  statistics_unit: "家",
  quote_state: "NATIVE_DAILY_FIELD_OUT_OF_RANGE",
};

afterEach(() => cleanup());

function viewer(transport: Transport, fields = new URLSearchParams()) {
  const reader = TDX_BOARD_ROSTER_READER;
  const navigate = vi.fn();
  render(
    <FamilyAssetReader
      family={reader}
      transport={transport}
      navigate={navigate}
      generation={0}
      route={{ view: "assets", fields, invalid: false }}
    />,
  );
  return navigate;
}

function fixture(
  requests: URL[],
  change?: (url: URL) => Response | undefined,
): Transport {
  return async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    requests.push(url);
    const custom = change?.(url);
    if (custom) return custom;
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: { query: prefix + "/query", detail: prefix + "/detail" },
        parameters: {
          as_of: "可用时间截止",
          industry_scope: ["ordinary_detail", "research_l2"],
          snapshot_id: "固定发布",
        },
      });
    if (url.pathname === prefix + "/detail")
      return Response.json({
        snapshot_id: snapshot,
        row: {
          ...statistics,
          memberships: ["statistics"],
          node: { ref: "synthetic:node", name: "样本统计节点", parent: null },
          evidence: {
            directory_name: "沪市代码名录样本",
            statistics_daily_fields: { open: "跌停数", close: "涨停数" },
            statistics_daily_field_evidence: {
              kind: "client_labels_and_native_day",
              code: "880006",
            },
            unit: "家",
          },
          originals: [{ sha256: "1".repeat(64) }],
        },
      });
    expect(url.pathname).toBe(prefix + "/query");
    const offset = Number(url.searchParams.get("offset"));
    const isStatistics = url.searchParams.get("category") === "statistics";
    return Response.json({
      rows: [
        isStatistics
          ? statistics
          : offset > 0
            ? { ...row, name: "后页板块" }
            : row,
      ],
      counts: { all: 542, industry: 110, statistics: 48 },
      snapshot_id: snapshot,
      search_as_of: url.searchParams.get("as_of") ?? asOf,
      available_at: asOf,
      offset,
      total: 23,
      next_offset: offset === 0 ? 20 : null,
      statistics_pending: [{ code: "881234", name: "候选统计项" }],
      state: "OK",
      provider_requests: 0,
    });
  };
}

it("registers the read-only board roster and pins snapshot and microsecond cutoff on paging and retry", async () => {
  expect(READ_ONLY_RUNTIME_ASSET_READERS).toContain(TDX_BOARD_ROSTER_READER);
  expect(
    RUNTIME_FAMILIES.some(
      (family) =>
        family.asset.identity === TDX_BOARD_ROSTER_READER.asset.identity,
    ),
  ).toBe(false);
  const requests: URL[] = [];
  viewer(fixture(requests));
  const query = () => requests.filter((url) => url.pathname.endsWith("/query"));
  const preview = within(screen.getByRole("region", { name: "请求预览" }));
  expect(preview.getByLabelText("请求 URL").textContent).toContain(
    "category=all&summary=true",
  );
  expect(preview.getByText(/cURL 示例/)).toBeTruthy();
  await screen.findByText("样本板块");
  expect(query()[0].searchParams.get("industry_scope")).toBe("ordinary_detail");
  expect(
    screen
      .getByRole("button", { name: "全部板块 542" })
      .getAttribute("aria-pressed"),
  ).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await screen.findByText("后页板块");
  expect(query()[1].searchParams.get("snapshot_id")).toBe(snapshot);
  expect(query()[1].searchParams.get("as_of")).toBe(asOf);
  expect(query()[1].searchParams.get("offset")).toBe("20");
  expect(preview.getByLabelText("请求 URL").textContent).toContain(
    "snapshot_id=" + snapshot,
  );
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  const exchange = within(screen.getByRole("region", { name: "本次原始响应" }));
  expect(exchange.getByText("HTTP 状态")).toBeTruthy();
  expect(exchange.getByText("耗时")).toBeTruthy();
  expect(exchange.getByText("完成时间")).toBeTruthy();
  expect(exchange.getByText(/北京时间/)).toBeTruthy();
  expect(exchange.getByLabelText("原始 HTTP 正文").textContent).toContain(
    "后页板块",
  );
  fireEvent.click(screen.getByRole("button", { name: "查询数据" }));
  await waitFor(() => expect(query()).toHaveLength(3));
  expect(query()[2].search).toBe(query()[1].search);
});

it("keeps the explicit Beijing historical instant while switching industry scopes and searching", async () => {
  const requests: URL[] = [];
  viewer(
    fixture(requests),
    new URLSearchParams({ as_of: asOf, category: "industry" }),
  );
  await screen.findByText("样本板块");
  const query = () => requests.filter((url) => url.pathname.endsWith("/query"));
  expect(query()[0].searchParams.get("as_of")).toBe(
    "2026-11-29T18:40:09.123456+08:00",
  );
  expect(
    screen.getByRole<HTMLSelectElement>("combobox", { name: "行业口径" }).value,
  ).toBe("ordinary_detail");
  fireEvent.change(screen.getByRole("combobox", { name: "行业口径" }), {
    target: { value: "research_l2" },
  });
  fireEvent.change(screen.getByRole("searchbox", { name: "搜索板块" }), {
    target: { value: "yangben" },
  });
  await waitFor(() =>
    expect(query().at(-1)?.searchParams.get("search")).toBe("yangben"),
  );
  expect(query().at(-1)?.searchParams.get("industry_scope")).toBe(
    "research_l2",
  );
  expect(query().at(-1)?.searchParams.get("as_of")).toBe(
    "2026-11-29T18:40:09.123456+08:00",
  );
});

it("uses the published statistics identity and pinned detail evidence, with API help on its own tab", async () => {
  const requests: URL[] = [];
  viewer(fixture(requests));
  await screen.findByText("样本板块");
  fireEvent.click(screen.getByRole("button", { name: "统计指数 48" }));
  await screen.findByText("停板家数");
  expect(screen.getByText("1 项候选待逐码核实")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "查询 K 线" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "板块详情 880006" }));
  const detail = await screen.findByRole("region", { name: "板块证据详情" });
  expect(await within(detail).findByText("涨停数")).toBeTruthy();
  const slots = within(within(detail).getByLabelText("日线统计字段"));
  expect(slots.getByText("OPEN").nextElementSibling?.textContent).toBe(
    "跌停数",
  );
  expect(slots.getByText("CLOSE").nextElementSibling?.textContent).toBe(
    "涨停数",
  );
  expect(within(detail).getByText("统计指数")).toBeTruthy();
  expect(within(detail).getByText("1".repeat(64))).toBeTruthy();
  const request = requests.find((url) => url.pathname.endsWith("/detail"));
  expect(request?.searchParams.get("snapshot_id")).toBe(snapshot);
  expect(request?.searchParams.get("as_of")).toBe(asOf);
  expect(request?.searchParams.get("sector_id")).toBe(statistics.sector_id);
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  const endpoints = await screen.findByRole("table", {
    name: "板块名录只读接口",
  });
  expect(
    within(endpoints)
      .getByText(prefix + "/detail")
      .closest("details"),
  ).toBeNull();
  expect(
    within(screen.getByRole("table", { name: "板块名录查询参数" })).getByText(
      "ordinary_detail / research_l2",
    ),
  ).toBeTruthy();
});

it("rejects a changed snapshot when reading a later page", async () => {
  const requests: URL[] = [];
  viewer(
    fixture(requests, (url) =>
      url.searchParams.get("offset") === "20"
        ? Response.json({
            rows: [{ ...row, name: "错误版本板块" }],
            snapshot_id: "unexpected-release",
            search_as_of: asOf,
            offset: 20,
          })
        : undefined,
    ),
  );
  await screen.findByText("样本板块");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  expect((await screen.findByRole("alert")).textContent).toContain(
    "目录读取失败",
  );
  expect(screen.queryByText("错误版本板块")).toBeNull();
});

it("opens mapped ordinary bars at the list publication and historical cutoff", async () => {
  const seen: URL[] = [];
  const navigate = viewer(fixture(seen));
  await screen.findByText("样本板块");
  fireEvent.click(screen.getByRole("button", { name: "查询 K 线" }));
  expect(navigate).toHaveBeenCalledWith("assets", {
    asset: "mdf.market.tdx.sector.daily.native",
    asset_revision: "r1",
    tab: "local",
    sector_id: row.sector_id,
    board_version: snapshot,
    as_of: asOf,
  });
});

it("opens statistics values at the board cutoff without a price K-line link", async () => {
  const requests: URL[] = [];
  viewer(
    fixture(requests, (url) =>
      url.pathname.endsWith("/statistics/query")
        ? Response.json({
            rows: [],
            total: 0,
            period: "1d",
            as_of: asOf,
            offset: 0,
            limit: 20,
            next_offset: null,
            local_only: true,
            provider_requests: 0,
          })
        : undefined,
    ),
  );
  await screen.findByText("样本板块");
  fireEvent.click(screen.getByRole("button", { name: "统计指数 48" }));
  await screen.findByText("停板家数");
  expect(screen.queryByRole("button", { name: "查询 K 线" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "查询统计值 880006" }));
  const panel = await screen.findByRole("region", { name: "TDX 统计指数值" });
  expect(document.activeElement).toBe(panel);
  expect(await within(panel).findByText("此范围暂无已发布统计值")).toBeTruthy();
  const query = requests.find((url) =>
    url.pathname.endsWith("/statistics/query"),
  );
  expect(query?.searchParams.get("code")).toBe("880006");
  expect(query?.searchParams.get("as_of")).toBe(asOf);
});
