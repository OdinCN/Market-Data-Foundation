import { afterEach, expect, it } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import App from "./App";
import type { Transport } from "./api";
import { asgi, closeBridges } from "./workflowTestBridge";

const title = "统一 A 股交易日历";
const asset = "mdf.market.ashare.trading-calendar@r1";
const prefix = "/api/r5/tdx/calendar";
const job = "00000000-0000-4000-8000-000000000708";
const policyId = "ashare-calendar-official";
afterEach(() => {
  cleanup();
  closeBridges();
  sessionStorage.clear();
  localStorage.clear();
  location.hash = "";
});

async function openCalendar(
  mode: "read-only" | "offline" | "unverified-timer" | "verified",
) {
  const backend = asgi(
    mode === "read-only" ? "calendar-readonly" : "calendar",
    "collection_submit_fixture.py",
  );
  await backend.exchange({
    control: "availability",
    online: mode !== "offline",
    timer_verified: mode !== "unverified-timer",
  });
  const calls: { path: string; method: string; body?: unknown }[] = [];
  const transport: Transport = async (input, init) => {
    const path = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ path, method, body });
    if (
      /^\/api\/r5\/(packages|sources)/.test(path) ||
      path.startsWith(prefix + "/")
    ) {
      const response = await backend.exchange({ path, method, body });
      return Response.json(response.body, { status: response.status });
    }
    return Response.json(
      { classification: "fixture_unbound" },
      { status: 404 },
    );
  };
  location.hash = "ui=r5&view=assets";
  render(<App transport={transport} />);
  fireEvent.click(
    await screen.findByRole("button", { name: new RegExp("^选择 " + title) }),
  );
  return { backend, calls };
}

async function enterCollection(readOnly = false) {
  if (readOnly) {
    expect(screen.queryByRole("button", { name: "采集数据" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^采集任务$/ }));
    fireEvent.click(await screen.findByRole("tab", { name: "新建采集" }));
    const target = await screen.findByLabelText("采集目标");
    fireEvent.change(target, { target: { value: asset } });
  } else {
    fireEvent.click(screen.getByRole("button", { name: "采集数据" }));
  }
  const form = await screen.findByRole("form", { name: "官方日历采集" });
  expect((screen.getByLabelText("采集目标") as HTMLSelectElement).value).toBe(
    asset,
  );
  return form;
}

async function enterOriginalPolicy() {
  fireEvent.click(await screen.findByRole("button", { name: new RegExp(job) }));
  const shell = await screen.findByRole("region", { name: "执行详情主体" });
  expect(shell.dataset.executionId).toBe(job);
  fireEvent.click(
    await within(shell).findByRole("button", { name: "查看周期任务" }),
  );
  const actions = await screen.findByLabelText("周期操作");
  expect(actions.getAttribute("data-periodic-id")).toBe(policyId);
  expect(new URLSearchParams(location.hash.slice(1)).get("job")).toBe(job);
  return screen.getByRole("switch", {
    name: title + "自动采集策略",
  }) as HTMLButtonElement;
}

it("queries actual calendar data from the catalog and keeps the bound read-only routes navigable", async () => {
  const { backend, calls } = await openCalendar("read-only");
  fireEvent.change(screen.getByLabelText("开始日期"), {
    target: { value: "2027-01-04" },
  });
  fireEvent.change(screen.getByLabelText("结束日期"), {
    target: { value: "2027-01-04" },
  });
  fireEvent.click(screen.getByRole("button", { name: "查询数据" }));
  expect(await screen.findByRole("cell", { name: "2027-01-04" })).toBeTruthy();
  expect(screen.getByRole("cell", { name: /^开市$/ })).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  expect(await screen.findByText(/本装配只读/)).toBeTruthy();
  const form = await enterCollection(true);
  expect(
    (within(form).getByRole("checkbox") as HTMLInputElement).disabled,
  ).toBe(true);
  fireEvent.submit(form);
  expect((await enterOriginalPolicy()).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "返回此执行记录" }));
  await waitFor(() => {
    const selected = screen
      .getByRole("region", { name: "执行记录" })
      .querySelector<HTMLElement>('tr[aria-selected="true"]');
    expect(selected?.dataset.executionId).toBe(job);
    expect(selected?.dataset.executionAsset).toBe(asset);
  });
  await waitFor(() =>
    expect(calls).toContainEqual(
      expect.objectContaining({ path: prefix + "/jobs/" + job, method: "GET" }),
    ),
  );
  expect(calls.filter((call) => call.method !== "GET")).toEqual([]);
  const contract = await backend.exchange({ path: "/openapi.json" });
  expect(contract.body.paths[prefix + "/jobs"].post).toBeUndefined();
  expect(contract.body.paths[prefix + "/strategy"].post).toBeUndefined();
});

it.each(["offline", "unverified-timer", "verified"] as const)(
  "uses independent calendar job and policy eligibility with a %s binding",
  async (mode) => {
    const { backend, calls } = await openCalendar(mode);
    const form = await enterCollection();
    const confirm = within(form).getByRole("checkbox") as HTMLInputElement;
    const status = await backend.exchange({ path: prefix + "/status" });
    expect(status.body.write_eligible).toBe(mode !== "offline");
    if (mode === "offline")
      await screen.findByText("当前装配未核实可用的日历采集写入能力。");
    await waitFor(() => expect(confirm.disabled).toBe(mode === "offline"));
    const control = await enterOriginalPolicy();
    expect(control.disabled).toBe(mode !== "verified");
    if (mode === "verified")
      for (const enabled of [false, true]) {
        await waitFor(() => expect(control.disabled).toBe(false));
        fireEvent.click(control);
        await waitFor(() =>
          expect(control.getAttribute("aria-checked")).toBe(String(enabled)),
        );
        const read = await backend.exchange({ path: prefix + "/strategy" });
        expect(read.body.configured_enabled).toBe(enabled);
      }
    expect(calls.filter((call) => call.method === "POST")).toEqual(
      mode === "verified"
        ? [false, true].map((enabled) => ({
            path: prefix + "/strategy",
            method: "POST",
            body: { enabled },
          }))
        : [],
    );
  },
);

it("locks the exact catalog submission through completion and reopens only after explicit confirmation", async () => {
  const { backend, calls } = await openCalendar("verified");
  const form = await enterCollection();
  for (const label of ["采集开始日期", "采集结束日期"])
    fireEvent.change(within(form).getByLabelText(label), {
      target: { value: "2027-01-04" },
    });
  const confirm = within(form).getByRole("checkbox") as HTMLInputElement;
  await waitFor(() => expect(confirm.disabled).toBe(false));
  fireEvent.click(confirm);
  fireEvent.click(within(form).getByRole("button", { name: "提交采集任务" }));
  fireEvent.submit(form);
  const writes = () => calls.filter((call) => call.method === "POST");
  expect(writes()).toHaveLength(1);
  const id = (writes()[0].body as { request_id: string }).request_id;
  expect(id).toMatch(/^[0-9a-f-]{36}$/);
  expect(writes()[0]).toEqual({
    path: prefix + "/jobs",
    method: "POST",
    body: { request_id: id, start: "2027-01-04", end: "2027-01-04" },
  });
  const card = await screen.findByRole("button", { name: new RegExp(id) });
  expect(new URLSearchParams(location.hash.slice(1)).get("tab")).toBe("new");
  expect(form.querySelector("fieldset")?.disabled).toBe(true);
  expect(screen.queryByRole("button", { name: "开始另一项采集" })).toBeNull();

  const result = await backend.exchange({
    control: "phase",
    id,
    phase: "complete",
  });
  expect(result.body).toMatchObject({ request_id: id, state: "COMPLETE" });
  fireEvent.click(
    await screen.findByRole(
      "button",
      { name: "开始另一项采集" },
      { timeout: 12000 },
    ),
  );
  expect(confirm.checked).toBe(false);
  expect(form.querySelector("fieldset")?.disabled).toBe(false);
  fireEvent.submit(form);
  expect(writes()).toHaveLength(1);

  fireEvent.click(card);
  const detail = await screen.findByRole("region", { name: "执行详情主体" });
  expect(detail.dataset.executionId).toBe(id);
  expect(detail.dataset.executionAsset).toBe(asset);
  expect(within(detail).getByText(/新获取，发布值未变化/)).toBeTruthy();
  fireEvent.click(within(detail).getByRole("button", { name: "查看资产数据" }));
  const context = await screen.findByLabelText("关联执行");
  expect(context.getAttribute("data-execution-id")).toBe(id);
  await waitFor(() => {
    expect((screen.getByLabelText("开始日期") as HTMLInputElement).value).toBe(
      "2027-01-04",
    );
    expect((screen.getByLabelText("结束日期") as HTMLInputElement).value).toBe(
      "2027-01-04",
    );
  });
  fireEvent.click(
    within(context).getByRole("button", { name: "返回此执行记录" }),
  );
  await waitFor(() => {
    const selected = screen
      .getByRole("region", { name: "执行记录" })
      .querySelector<HTMLElement>('tr[aria-selected="true"]');
    expect(selected?.dataset.executionId).toBe(id);
    expect(selected?.dataset.executionAsset).toBe(asset);
  });
});
