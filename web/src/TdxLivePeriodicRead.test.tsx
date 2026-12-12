import "./offlineTestSetup";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import App from "./App";
import type { Transport } from "./api";
import { TDX_BOARD_ROSTER_READER } from "./TdxBoardRoster";
import { TDX_FUND_ROSTER_READER } from "./TdxFundRoster";
import {
  TDX_BOARD_KLINE_ASSET as asset,
  TDX_LOCAL_BOARD_KLINE_READER,
} from "./TdxLocalBoardKline";
import { TDX_LOCAL_ETF_KLINE_READER } from "./TdxLocalEtfKline";
import { TDX_LOCAL_INDEX_KLINE_READER } from "./TdxLocalIndexKline";
import { TDX_OFFICIAL_INDEX_READER } from "./TdxOfficialIndexRoster";
import { TDX_DAILY } from "./TdxDailyWorkbench";
import { TDX_ROSTER } from "./TdxRosterFamily";
import { keyOf } from "./workflowModel";

const prefix = "/api/r5/tdx/live-workbench/sector-daily";
const id = "9bdf1c62-f1a4-5b2d-ba78-6416bec72479";
const manualId = "4b0e9ae5-b611-4899-a789-d8b4e1a683fb";
const strategyId = "tdx-live-sector-daily";
const job = {
  request_id: id,
  kind: "sector-daily",
  state: "COMPLETE",
  created_at: "2026-12-11T07:35:04.076492+00:00",
  finished_at: "2026-12-11T07:49:59.799161+00:00",
  origin: "periodic",
  strategy_id: strategyId,
  scheduled_for: "2026-12-11",
  provider_requests: 1071,
};
const policy = {
  id: strategyId,
  exists: true,
  enabled: true,
  configured_enabled: true,
  worker_online: true,
  capability_enabled: true,
  write_eligible: true,
  schedule: "Asia/Shanghai trading day 15:35",
  calendar_state: "CLOSED",
  next_scheduled_at: "2026-12-14T15:35:00+08:00",
  latest_data_period: "2026-12-11",
  last_successful_collection_at: job.finished_at,
  latest_periodic_execution: job,
};

const kinds = [
  ["sector-daily", TDX_LOCAL_BOARD_KLINE_READER.asset],
  ["sector-list", TDX_BOARD_ROSTER_READER.asset],
  ["index-daily", TDX_LOCAL_INDEX_KLINE_READER.asset],
  ["index-list", TDX_OFFICIAL_INDEX_READER.asset],
  ["etf-daily", TDX_LOCAL_ETF_KLINE_READER.asset],
  ["etf-list", TDX_FUND_ROSTER_READER.asset],
] as const;

function showPeriodic({
  bound = true,
  kind = "sector-daily",
  target = asset,
  setting = {},
  loss = false,
  accept = true,
  blockRead = false,
}: {
  bound?: boolean;
  kind?: string;
  target?: typeof asset;
  setting?: Partial<typeof policy>;
  loss?: boolean;
  accept?: boolean;
  blockRead?: boolean;
} = {}) {
  const kindPrefix = `/api/r5/tdx/live-workbench/${kind}`;
  const kindStrategy = `tdx-live-${kind}`;
  let enabled = setting.configured_enabled ?? policy.configured_enabled;
  let unavailable = blockRead;
  const calls: { path: string; method: string; body?: unknown }[] = [];
  const transport: Transport = async (input, init) => {
    const path = String(input).split("?")[0];
    const method = init?.method ?? "GET";
    const body =
      typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    calls.push({ path, method, body });
    switch (path) {
      case "/api/r5/sources":
        return Response.json({
          status: "OK",
          entries: [
            {
              identity: "mdf.fixture.sector",
              source_name: "TDX",
              domain: "TDX",
              component_identity: "historical.tdx_sector",
              operation: "sector.daily",
              asset: target,
            },
          ],
        });
      case "/api/r5/packages":
        return Response.json({
          status: "OK",
          packages: [
            {
              package_id: "tdx",
              assets: [
                {
                  identity: target.identity,
                  revisions: [{ definition_ref: target, collect: null }],
                },
              ],
            },
          ],
        });
      case kindPrefix + "/strategy":
        if (method === "POST") {
          if (accept) enabled = body.enabled;
          if (loss) throw Error("response unavailable");
          return Response.json({
            ...policy,
            configured_enabled: body.enabled,
            enabled: body.enabled,
          });
        }
        if (unavailable && calls.some((call) => call.method === "POST"))
          return Response.json(
            { classification: "tdx_live_read_unavailable" },
            { status: 503 },
          );
        return bound
          ? Response.json({
              ...policy,
              ...setting,
              id: kindStrategy,
              configured_enabled: enabled,
              enabled: enabled && (setting.enabled ?? true),
              latest_periodic_execution: {
                ...job,
                kind,
                strategy_id: kindStrategy,
              },
            })
          : Response.json(
              { classification: "tdx_live_read_not_assembled" },
              { status: 503 },
            );
      case kindPrefix + "/jobs":
        return Response.json({
          jobs: [
            { ...job, kind, strategy_id: kindStrategy },
            { ...job, kind, request_id: manualId, origin: "manual" },
          ],
        });
      case prefix + "/jobs/" + id:
        return Response.json(job);
      default:
        return Response.json({ status: "NOT_AVAILABLE" }, { status: 404 });
    }
  };
  location.hash = new URLSearchParams({
    ui: "r5",
    view: "collection",
    tab: "periodic",
    periodic_asset: keyOf(target),
  }).toString();
  render(<App transport={transport} />);
  return {
    calls,
    recover: () => {
      unavailable = false;
    },
  };
}

afterEach(() => {
  cleanup();
  location.hash = "";
});

it("shows the verified TDX strategy and returns from the owning original job", async () => {
  const { calls } = showPeriodic();
  const row = await screen.findByRole("row", { name: /执行器在线/ });
  expect(row.textContent).toContain("2026-12-14 15:35:00 北京时间");
  expect(row.textContent).toContain("休市，等待交易日");
  fireEvent.click(within(row).getByRole("button"));
  const period = await screen.findByRole("region", { name: "周期详情主体" });
  fireEvent.click(
    within(period).getByRole("button", { name: `查看原执行 ${id}` }),
  );
  const jobDetail = await screen.findByRole("region", { name: "执行详情主体" });
  expect(jobDetail.dataset.executionId).toBe(id);
  expect(jobDetail.dataset.executionAsset).toBe(keyOf(asset));
  expect(screen.queryByRole("row", { name: /手动采集/ })).toBeNull();
  fireEvent.click(
    await within(jobDetail).findByRole("button", { name: "查看周期任务" }),
  );
  const action = await screen.findByRole("button", { name: "返回此执行记录" });
  fireEvent.click(action);
  await waitFor(() => {
    expect(
      screen.getByRole("region", { name: "执行详情主体" }).dataset.executionId,
    ).toBe(id);
  });
  expect(calls.every((call) => call.method === "GET")).toBe(true);
});

it("leaves an unassembled TDX scope without a strategy row", async () => {
  const { calls } = showPeriodic({ bound: false });
  await waitFor(() =>
    expect(calls.some((call) => call.path === prefix + "/strategy")).toBe(true),
  );
  expect(screen.queryByRole("row", { name: /执行器/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /查看原执行/ })).toBeNull();
});

it.each(kinds)(
  "writes the %s pause intent once and confirms it through GET",
  async (kind, target) => {
    const { calls } = showPeriodic({ kind, target });
    const toggle = await screen.findByRole<HTMLButtonElement>("switch");
    const row = toggle.closest("tr")!;
    const path = `/api/r5/tdx/live-workbench/${kind}/strategy`;
    expect(row.textContent).toContain("最新数据期：2026-12-11");
    expect(row.textContent).toContain("2026-12-11 15:49:59");
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(toggle.getAttribute("aria-checked")).toBe("false"),
    );
    expect(row.textContent).toContain("已暂停");
    expect(row.textContent).not.toContain("下次计划");
    expect(screen.queryByRole("region", { name: "周期详情主体" })).toBeNull();
    const write = calls.findIndex((call) => call.method === "POST");
    expect(calls.filter((call) => call.method === "POST")).toEqual([
      { path, method: "POST", body: { enabled: false } },
    ]);
    expect(
      calls
        .slice(write + 1)
        .some((call) => call.path === path && call.method === "GET"),
    ).toBe(true);
  },
);

it("keeps an unknown strategy result locked until an independent reread succeeds", async () => {
  const { calls, recover } = showPeriodic({ loss: true, blockRead: true });
  const toggle = await screen.findByRole<HTMLButtonElement>("switch");
  fireEvent.click(toggle);
  const readback = await screen.findByRole("button", { name: "核实策略" });
  expect(toggle.disabled).toBe(true);
  expect(toggle.getAttribute("data-unconfirmed")).toBe("true");
  fireEvent.click(toggle);
  recover();
  fireEvent.click(readback);
  await waitFor(() => expect(toggle.disabled).toBe(false));
  expect(toggle.getAttribute("aria-checked")).toBe("false");
  expect(calls.filter((call) => call.method === "POST")).toHaveLength(1);
});

it("keeps the prior state and permits another decision when a write is not observed", async () => {
  const { calls } = showPeriodic({ accept: false });
  const toggle = await screen.findByRole<HTMLButtonElement>("switch");
  fireEvent.click(toggle);
  await screen.findByText("独立回读显示策略状态未变更，可重新操作。");
  expect(toggle.getAttribute("aria-checked")).toBe("true");
  expect(toggle.disabled).toBe(false);
  expect(calls.filter((call) => call.method === "POST")).toHaveLength(1);
});

it("offers no write without explicit authorization and separates executor liveness", async () => {
  const { calls } = showPeriodic({
    setting: { write_eligible: false, worker_online: false },
  });
  const toggle = await screen.findByRole<HTMLButtonElement>("switch");
  expect(toggle.disabled).toBe(true);
  expect(toggle.closest("tr")?.textContent).toContain("执行器离线");
  expect(toggle.closest("tr")?.textContent).not.toContain("下次计划");
  fireEvent.click(toggle);
  expect(calls.some((call) => call.method === "POST")).toBe(false);
});

function showStock(capability = true) {
  const strategyPath = "/api/r5/tdx/daily/strategy";
  const writes: unknown[] = [];
  let enabled = true;
  let complete: (() => void) | undefined;
  const transport: Transport = async (input, init) => {
    const path = String(input).split("?")[0];
    if (path === "/api/r5/sources")
      return Response.json({ status: "OK", entries: [] });
    if (path === "/api/r5/packages")
      return Response.json({
        status: "OK",
        packages: [
          {
            package_id: "tdx",
            assets: [TDX_DAILY, TDX_ROSTER].map((definition) => ({
              identity: definition.identity,
              revisions: [{ definition_ref: definition, collect: null }],
            })),
          },
        ],
      });
    if (path === "/api/r5/tdx/daily/status")
      return Response.json({ collect: capability });
    if (path === strategyPath) {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        writes.push(body);
        await new Promise<void>((resolve) => {
          complete = resolve;
        });
        enabled = body.enabled;
      }
      return Response.json({
        enabled: enabled && capability,
        configured_enabled: enabled,
        worker_online: true,
        latest_data_period: "2026-12-11",
        last_successful_collection_at: job.finished_at,
        next_scheduled_at: "2026-12-14T15:35:00+08:00",
        roster_facts: {
          capability_enabled: false,
          latest_data_period: "2026-12-10",
          last_successful_collection_at: "2026-12-11T01:00:39Z",
          next_scheduled_at: "2026-12-14T09:00:00+08:00",
        },
      });
    }
    return Response.json({ status: "NOT_AVAILABLE" }, { status: 404 });
  };
  location.hash = "ui=r5&view=collection&tab=periodic";
  render(<App transport={transport} />);
  return { writes, complete: () => complete?.() };
}

it("lets the roster and stock daily rows pause the same policy without parallel writes", async () => {
  const { writes, complete } = showStock();
  const roster = await screen.findByRole<HTMLButtonElement>("switch", {
    name: /基础名册自动采集策略/,
  });
  const daily = await screen.findByRole<HTMLButtonElement>("switch", {
    name: /原生日线自动采集策略/,
  });
  expect(roster.closest("tr")?.textContent).toContain("名册采集能力未启用");
  expect(roster.closest("tr")?.textContent).toContain("最新数据期：2026-12-10");
  expect(daily.closest("tr")?.textContent).toContain("最新数据期：2026-12-11");
  fireEvent.click(roster);
  expect(daily.disabled).toBe(true);
  fireEvent.click(daily);
  expect(writes).toEqual([{ enabled: false }]);
  complete();
  await waitFor(() => {
    expect(daily.getAttribute("aria-checked")).toBe("false");
    expect(roster.getAttribute("aria-checked")).toBe("false");
  });
  expect(daily.closest("tr")?.textContent).not.toContain("下次计划");
});

it("distinguishes an enabled stock strategy intent from unavailable execution in its detail", async () => {
  const { writes } = showStock(false);
  const daily = await screen.findByRole<HTMLButtonElement>("switch", {
    name: /原生日线自动采集策略/,
  });
  expect(daily.getAttribute("aria-checked")).toBe("true");
  expect(daily.disabled).toBe(true);
  fireEvent.click(within(daily.closest("tr")!).getByRole("button"));
  const detail = within(
    await screen.findByRole("region", { name: "TDX 周期任务详情" }),
  );
  expect(detail.getByText("自动采集意图").nextElementSibling?.textContent).toBe(
    "已开启",
  );
  expect(detail.getByText("策略是否生效").nextElementSibling?.textContent).toBe(
    "未生效",
  );
  expect(writes).toEqual([]);
});
