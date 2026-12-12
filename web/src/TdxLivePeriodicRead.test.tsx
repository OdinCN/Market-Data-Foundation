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
import { TDX_BOARD_KLINE_ASSET as asset } from "./TdxLocalBoardKline";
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
  write_eligible: true,
  schedule: "Asia/Shanghai trading day 15:35",
  next_scheduled_at: "2026-12-14T15:35:00+08:00",
  latest_data_period: "2026-12-11",
  latest_periodic_execution: job,
};

function showPeriodic(bound = true) {
  const calls: { path: string; method: string }[] = [];
  const transport: Transport = async (input, init) => {
    const path = String(input).split("?")[0];
    calls.push({ path, method: init?.method ?? "GET" });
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
              asset,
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
                  identity: asset.identity,
                  revisions: [{ definition_ref: asset, collect: null }],
                },
              ],
            },
          ],
        });
      case prefix + "/strategy":
        return bound
          ? Response.json(policy)
          : Response.json(
              { classification: "tdx_live_read_not_assembled" },
              { status: 503 },
            );
      case prefix + "/jobs":
        return Response.json({
          jobs: [job, { ...job, request_id: manualId, origin: "manual" }],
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
    periodic_asset: keyOf(asset),
  }).toString();
  render(<App transport={transport} />);
  return calls;
}

afterEach(() => {
  cleanup();
  location.hash = "";
});

it("shows the verified TDX strategy and returns from the owning original job", async () => {
  const calls = showPeriodic();
  const row = await screen.findByRole("row", { name: /执行器在线/ });
  expect(row.textContent).toContain("2026-12-14 15:35:00 北京时间");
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
  const calls = showPeriodic(false);
  await waitFor(() =>
    expect(calls.some((call) => call.path === prefix + "/strategy")).toBe(true),
  );
  expect(screen.queryByRole("row", { name: /执行器/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /查看原执行/ })).toBeNull();
});
