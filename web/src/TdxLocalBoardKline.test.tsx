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
  TDX_BOARD_KLINE_ASSET,
  TDX_LOCAL_BOARD_KLINE_READER,
} from "./TdxLocalBoardKline";
import { route } from "./workflowRoute";

const prefix = "/api/r5/tdx/sector/daily";
const instant = "2026-11-29T10:40:10.123456Z";
const board = "synthetic-board-release";
const week = "synthetic-week-release";
const member = {
  identity_evidence: "published_directory",
  sector_id: "tdx:board:sh:880302",
  code: "880302",
  quote_code: "880302",
  category: "industry",
  name: "样本煤炭开采",
  start: "2026-11-23",
  end: "2026-11-27",
};
const second = {
  ...member,
  sector_id: "tdx:board:sh:880301",
  code: "880301",
  quote_code: "880301",
  name: null,
  identity_evidence: "retained_identity",
};
const assetFields = {
  ui: "r5",
  view: "assets",
  asset: TDX_BOARD_KLINE_ASSET.identity,
  asset_revision: TDX_BOARD_KLINE_ASSET.revision,
  tab: "local",
};

afterEach(() => {
  cleanup();
  location.hash = "";
});

function open(transport: Transport, deep = new URLSearchParams()) {
  const navigate = vi.fn();
  render(
    <FamilyAssetReader
      family={TDX_LOCAL_BOARD_KLINE_READER}
      transport={transport}
      navigate={navigate}
      generation={0}
      route={{ view: "assets", fields: deep, invalid: false }}
    />,
  );
  return navigate;
}

const queryButton = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: "查询数据" });

function fixture(
  seen: URL[],
  replace?: (url: URL) => Response | undefined,
): Transport {
  return async (input, init) => {
    expect(init?.method).toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    seen.push(url);
    const custom = replace?.(url);
    if (custom) return custom;
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: {
          query: prefix + "/query",
          instruments: prefix + "/instruments",
        },
        parameters: { period: ["1d", "1w"], sector_id: "完整板块身份" },
      });

    const p = url.searchParams;
    const weekly = p.get("period") === "1w";
    const offset = Number(p.get("offset"));
    const pins = {
      as_of: p.get("as_of") ?? instant,
      board_version: board,
      snapshot_id: weekly ? week : null,
      version: weekly ? week : null,
      period: weekly ? "1w" : "1d",
      total: 53,
      limit: 50,
      offset,
      next_offset: offset === 0 ? 50 : null,
      provider_requests: 0,
    };
    if (url.pathname === prefix + "/instruments") {
      return Response.json({
        ...pins,
        rows: p.has("selection") ? [member] : [member, second],
      });
    }
    expect(url.pathname).toBe(prefix + "/query");
    expect(p.get("local_only")).toBe("true");
    return Response.json({
      ...pins,
      local_only: true,
      rows: (p.has("sector_id") ? [member] : [member, second]).map((item) => ({
        ...item,
        trading_day: "2026-11-27",
        prices: {
          open: "2198.000",
          high: "2240.000",
          low: "2180.000",
          close: "2223.130",
        },
        volume_lots: 54321,
        amount_yuan: "654321.123",
        available_at: instant,
        snapshot_id: pins.snapshot_id ?? "synthetic-daily-release",
        week_start: "2026-11-23",
        week_end: "2026-11-27",
        source_native_day: "2026-11-27",
        is_final: false,
      })),
    });
  };
}

it("admits scoped board links and rejects using the board identifiers on another asset", () => {
  location.hash = new URLSearchParams({
    ...assetFields,
    sector_id: member.sector_id,
    board_version: board,
    as_of: instant,
  }).toString();
  expect(route().invalid).toBe(false);
  location.hash = new URLSearchParams({
    ...assetFields,
    asset: "mdf.market.tdx.etf.daily.native",
    sector_id: member.sector_id,
    board_version: board,
    as_of: instant,
  }).toString();
  expect(route().invalid).toBe(true);
  location.hash = new URLSearchParams({
    ...assetFields,
    sector_id: "880302",
  }).toString();
  expect(route().invalid).toBe(true);
});

it("honors a full pinned board link, shows native weekly economics, and fixes its publication in pagination", async () => {
  const requests: URL[] = [];
  const navigate = open(
    fixture(requests),
    new URLSearchParams({
      sector_id: member.sector_id,
      board_version: board,
      as_of: instant,
    }),
  );
  await waitFor(() =>
    expect(
      screen.getByRole<HTMLSelectElement>("combobox", { name: "板块身份" })
        .value,
    ).toBe(member.sector_id),
  );
  expect(
    screen.getByRole<HTMLInputElement>("textbox", { name: "开始日期" }).value,
  ).toBe(member.start);
  fireEvent.change(screen.getByRole("combobox", { name: "周期" }), {
    target: { value: "1w" },
  });
  await waitFor(() => {
    expect(
      requests.some(
        (url) =>
          url.pathname === prefix + "/instruments" &&
          url.searchParams.get("period") === "1w" &&
          url.searchParams.get("selection") === member.sector_id,
      ),
    ).toBe(true);
    expect(
      screen.getByRole<HTMLInputElement>("textbox", { name: "开始日期" }).value,
    ).toBe(member.start);
    expect(
      screen.getByRole<HTMLInputElement>("textbox", { name: "结束日期" }).value,
    ).toBe(member.end);
    const button = queryButton();
    expect(button.disabled).toBe(false);
    expect(button.form?.checkValidity()).toBe(true);
  });
  const query = () => requests.filter((url) => url.pathname.endsWith("/query"));
  expect(query()).toHaveLength(0);
  fireEvent.click(queryButton());
  await waitFor(() => expect(query()).toHaveLength(1));
  const table = await screen.findByRole("table", { name: "板块K线结果" });
  expect(within(table).getByText("2223.130")).toBeTruthy();
  expect(within(table).getByText("未完成")).toBeTruthy();
  expect(within(table).getByText("成交量（手）")).toBeTruthy();
  expect(within(table).getByText("成交额（元）")).toBeTruthy();
  expect(query()[0].searchParams.get("period")).toBe("1w");
  expect(query()[0].searchParams.get("sector_id")).toBe(member.sector_id);
  expect(query()[0].searchParams.get("board_version")).toBe(board);
  expect(query()[0].searchParams.get("as_of")).toBe(
    "2026-11-29T18:40:10.123456+08:00",
  );
  fireEvent.click(
    within(screen.getByLabelText("TDX 板块原生 K 线 结果分页")).getByRole(
      "button",
      {
        name: "下一页",
      },
    ),
  );
  await waitFor(() => expect(query()).toHaveLength(2));
  expect(query()[1].searchParams.get("offset")).toBe("50");
  expect(query()[1].searchParams.get("version")).toBe(week);
  expect(query()[1].searchParams.get("board_version")).toBe(board);
  expect(query()[1].searchParams.get("as_of")).toBe(
    query()[0].searchParams.get("as_of"),
  );
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  const http = within(
    await screen.findByRole("region", { name: "本次原始响应" }),
  );
  expect(http.getByText("HTTP 状态")).toBeTruthy();
  expect(http.getByText("耗时")).toBeTruthy();
  expect(http.getByText("完成时间")).toBeTruthy();
  expect(http.getByLabelText("原始 HTTP 正文").textContent).toContain(week);
  fireEvent.click(screen.getByRole("button", { name: "查看同截止板块名录" }));
  expect(navigate).toHaveBeenCalledWith(
    "assets",
    expect.objectContaining({
      asset: "mdf.market.tdx.sector.roster",
      version: board,
      as_of: query()[1].searchParams.get("as_of"),
    }),
  );
});

it("uses latest without a fabricated interval and clears the selected ID for cross-section", async () => {
  const requests: URL[] = [];
  open(fixture(requests));
  const modes = screen.getByRole("combobox", { name: "查询方式" });
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  fireEvent.change(modes, { target: { value: "latest" } });
  fireEvent.click(queryButton());
  await screen.findByRole("table", { name: "板块K线结果" });
  const query = () => requests.filter((url) => url.pathname.endsWith("/query"));
  expect(query()[0].searchParams.get("sector_id")).toBe(member.sector_id);
  expect(query()[0].searchParams.has("start")).toBe(false);
  expect(query()[0].searchParams.has("end")).toBe(false);
  fireEvent.change(modes, { target: { value: "cross" } });
  expect(screen.queryByRole("combobox", { name: "板块身份" })).toBeNull();
  fireEvent.click(queryButton());
  expect(await screen.findByText("880301（行情留存）")).toBeTruthy();
  expect(query()[1].searchParams.has("sector_id")).toBe(false);
  expect(query()[1].searchParams.get("start")).toBe(member.end);
  expect(query()[1].searchParams.get("end")).toBe(member.end);
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  const help = await screen.findByRole("table", { name: "板块K线只读接口" });
  expect(within(help).getByText(prefix + "/instruments")).toBeTruthy();
  expect(
    within(screen.getByRole("table", { name: "板块K线查询参数" })).getByText(
      "1d / 1w",
    ),
  ).toBeTruthy();
});

it("refuses a picker response that loses the selected board publication", async () => {
  const requests: URL[] = [];
  open(
    fixture(requests, (url) =>
      url.pathname.endsWith("/instruments")
        ? Response.json({
            rows: [member],
            as_of: instant,
            board_version: "different-release",
            period: "1d",
            provider_requests: 0,
            offset: 0,
          })
        : undefined,
    ),
    new URLSearchParams({
      sector_id: member.sector_id,
      board_version: board,
      as_of: instant,
    }),
  );
  expect(await screen.findByText("板块名录读取失败")).toBeTruthy();
  expect(queryButton().disabled).toBe(true);
  expect(requests.some((url) => url.pathname.endsWith("/query"))).toBe(false);
});
