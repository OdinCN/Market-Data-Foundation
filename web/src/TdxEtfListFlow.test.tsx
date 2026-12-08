import "./offlineTestSetup";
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

const asset = "mdf.market.tdx.etf.directory";
const title = "沪深场内基金名录";
const jobs = "/api/r5/tdx/live-workbench/etf-list/jobs";
const status = jobs.replace(/jobs$/, "status");
const strategy = jobs.replace(/jobs$/, "strategy");
const query = "/api/r5/tdx/etf/list/query";
const route = () => new URLSearchParams(location.hash.slice(1));
const button = (name: string) =>
  screen.findByRole<HTMLButtonElement>("button", { name });

afterEach(() => {
  cleanup();
  closeBridges();
  location.hash = "";
  sessionStorage.clear();
});

function open(
  readOnly: boolean,
  submitJob?: (
    backend: ReturnType<typeof asgi>,
    input: Parameters<Transport>[0],
    init: RequestInit,
  ) => Promise<Response>,
) {
  const backend = asgi(
    readOnly ? "etf-list-readonly" : "etf-list-browser",
    "collection_submit_fixture.py",
  );
  const calls: { path: string; method: string; status?: number; body?: any }[] =
    [];
  const transport: Transport = async (input, init) => {
    const call = {
      path: String(input),
      method: init?.method ?? "GET",
      status: undefined as number | undefined,
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    };
    calls.push(call);
    const response =
      submitJob && call.path === jobs && init?.method === "POST"
        ? await submitJob(backend, input, init)
        : await backend.transport(input, init);
    call.status = response.status;
    return Response.json(await response.json(), { status: response.status });
  };
  location.hash = "ui=r5&view=assets";
  render(<App transport={transport} />);
  return { backend, calls, transport };
}

it("clicks the catalog's actual form, looks up one publication and saves strategy through independent GET", async () => {
  const { backend, calls } = open(false);
  fireEvent.click(
    await screen.findByRole("button", { name: new RegExp("^选择 " + title) }),
  );
  fireEvent.click(await button("采集数据"));
  const submit = await button("提交采集任务");
  const confirm = within(submit.closest("form")!).getByRole<HTMLInputElement>(
    "checkbox",
  );
  await waitFor(() => expect(confirm.disabled).toBe(false));
  fireEvent.click(confirm);
  fireEvent.click(submit);
  await waitFor(() =>
    expect(
      calls.filter((r) => r.method === "POST" && r.path === jobs),
    ).toHaveLength(1),
  );
  const receipt = calls.find((r) => r.method === "POST")!;
  const id = receipt.body.request_id;
  const brief = await within(
    await screen.findByRole("complementary", { name: "执行简报" }),
  ).findByRole("button", { name: new RegExp(id) });
  expect(route().get("tab")).toBe("new");
  fireEvent.click(brief);
  const shell = await screen.findByRole("region", { name: "执行详情主体" });
  expect(shell.getAttribute("data-execution-id")).toBe(id);
  const resultAction = await screen.findByRole(
    "button",
    { name: "查看资产数据" },
    { timeout: 12000 },
  );
  const completed = await backend.exchange({ path: jobs + "/" + id });
  expect(completed.body).toMatchObject({
    state: "COMPLETE",
    new_versions: 1,
    rows: 7,
    request_id: id,
  });
  fireEvent.click(resultAction);
  expect(route().get("job")).toBe(id);
  const queryButton = await button("查询数据");
  await waitFor(() => expect(queryButton.disabled).toBe(false));
  fireEvent.click(queryButton);
  await waitFor(
    () =>
      expect(calls.find((r) => r.path.startsWith(query + "?"))?.status).toBe(
        200,
      ),
    { timeout: 10000 },
  );
  const table = await screen.findByRole(
    "region",
    { name: "基金名录结果" },
    { timeout: 10000 },
  );
  expect(within(table).getByText("样本基金589990")).toBeTruthy();
  const data = calls.filter((r) => r.path.startsWith(query + "?"));
  expect(data).toHaveLength(1);
  expect(data[0].status).toBe(200);
  expect(
    new URL(data[0].path, "http://fixture.invalid").searchParams.get("version"),
  ).toBe(completed.body.versions[0]);
  fireEvent.click(await button("返回此执行记录"));
  fireEvent.click(await button("查看周期任务"));
  const toggle = await screen.findByRole<HTMLButtonElement>("switch", {
    name: title + "自动采集策略",
  });
  for (const enabled of [true, false]) {
    await waitFor(() => expect(toggle.disabled).toBe(false));
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(toggle.getAttribute("aria-checked")).toBe(String(enabled)),
    );
    const index = calls.findIndex(
      (r) =>
        r.method === "POST" &&
        r.path === strategy &&
        r.body.enabled === enabled,
    );
    expect(calls[index].status).toBe(200);
    expect(
      calls
        .slice(index + 1)
        .some(
          (r) => r.method === "GET" && r.path === strategy && r.status === 200,
        ),
    ).toBe(true);
  }
  expect(
    calls.filter((r) => r.method === "POST" && r.path === strategy),
  ).toHaveLength(2);
  fireEvent.click(await button("返回此执行记录"));
  const selected = await screen.findByRole("region", { name: "执行详情主体" });
  expect(selected.getAttribute("data-execution-id")).toBe(id);
}, 30000);

it("keeps the ordinary fund query readable while a read-only page cannot submit", async () => {
  const { backend, calls } = open(true);
  fireEvent.click(
    await screen.findByRole("button", { name: new RegExp("^选择 " + title) }),
  );
  const queryButton = await button("查询数据");
  await waitFor(() => expect(queryButton.disabled).toBe(false));
  fireEvent.click(queryButton);
  await waitFor(
    () =>
      expect(calls.find((r) => r.path.startsWith(query + "?"))?.status).toBe(
        200,
      ),
    { timeout: 10000 },
  );
  expect(
    await screen.findByText("样本基金589990", {}, { timeout: 10000 }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "采集数据" })).toBeNull();
  fireEvent.click(await button("采集任务"));
  fireEvent.click(await screen.findByRole("tab", { name: "新建采集" }));
  fireEvent.change(await screen.findByLabelText("采集目标"), {
    target: { value: asset + "@r1" },
  });
  const submit = await button("提交采集任务");
  expect(submit.disabled).toBe(true);
  fireEvent.submit(submit.closest("form")!);
  expect(calls.every((r) => r.method === "GET")).toBe(true);
  expect(
    (await backend.exchange({ path: jobs, method: "POST", body: {} })).status,
  ).toBe(405);
  expect(
    (
      await backend.exchange({
        path: strategy,
        method: "POST",
        body: { enabled: true },
      })
    ).status,
  ).toBe(405);
});

async function enterSubmission() {
  fireEvent.click(
    await screen.findByRole("button", { name: new RegExp("^选择 " + title) }),
  );
  fireEvent.click(await button("采集数据"));
  return submissionControls();
}

async function submissionControls() {
  const submit = await button("提交采集任务");
  const confirm = within(submit.form!).getByRole<HTMLInputElement>("checkbox");
  return { submit, confirm };
}

it.each([
  ["capability", 403, "基金名录采集写入未启用。"],
  ["unresolved", 409, "还有发布结果待核实。"],
])(
  "releases only the unaccepted ETF reservation when %s denies admission",
  async (cause, rejectedStatus, reason) => {
    const other = "00000000-0000-4000-8000-000000000080";
    let deny = true;
    const { backend, calls, transport } = open(
      false,
      async (bridge, input, init) => {
        if (!deny) return bridge.transport(input, init);
        deny = false;
        if (cause === "capability") {
          await bridge.exchange({ control: "capability", available: false });
        } else {
          expect(
            (
              await bridge.exchange({
                path: jobs,
                method: "POST",
                body: { request_id: other },
              })
            ).status,
          ).toBe(202);
          await bridge.exchange({
            control: "phase",
            id: other,
            phase: "unknown",
          });
        }
        const response = await bridge.transport(input, init);
        if (cause === "capability") {
          await bridge.exchange({ control: "capability", available: true });
        } else {
          await bridge.exchange({
            control: "phase",
            id: other,
            phase: "failed",
          });
        }
        return response;
      },
    );
    const first = await enterSubmission();
    await waitFor(() => expect(first.confirm.disabled).toBe(false));
    fireEvent.click(first.confirm);
    fireEvent.click(first.submit);
    const alert = await screen.findByText(
      "采集未受理。" + reason + "请在可写时重新确认。",
    );
    expect(alert.getAttribute("role")).toBe("alert");
    const submissions = () =>
      calls.filter((r) => r.path === jobs && r.method === "POST");
    expect(submissions()).toHaveLength(1);
    expect(submissions()[0].status).toBe(rejectedStatus);
    const rejected = submissions()[0].body.request_id;
    expect(
      (await backend.exchange({ path: jobs + "/" + rejected })).status,
    ).toBe(404);
    expect((await backend.exchange({ path: status })).body.write_eligible).toBe(
      true,
    );
    expect(Object.values(sessionStorage)).not.toContain(rejected);
    expect(first.confirm.checked).toBe(false);
    fireEvent.submit(first.submit.form!);
    expect(submissions()).toHaveLength(1);

    cleanup();
    render(<App transport={transport} />);
    const second = await submissionControls();
    await waitFor(() => expect(second.confirm.disabled).toBe(false));
    expect(second.confirm.checked).toBe(false);
    expect(second.submit.disabled).toBe(true);
    fireEvent.click(second.confirm);
    fireEvent.click(second.submit);
    await waitFor(() => expect(submissions()[1]?.status).toBe(202));
    const accepted = submissions()[1].body.request_id;
    expect(accepted).not.toBe(rejected);
    expect(
      (await backend.exchange({ path: jobs + "/" + accepted })).status,
    ).toBe(200);
    expect(submissions()).toHaveLength(2);
  },
);

it("keeps the original ETF reservation after a timeout and a missing GET across remount", async () => {
  const { backend, calls, transport } = open(false, async () => {
    throw new DOMException("Simulated transport timeout", "TimeoutError");
  });
  const first = await enterSubmission();
  await waitFor(() => expect(first.confirm.disabled).toBe(false));
  fireEvent.click(first.confirm);
  fireEvent.click(first.submit);
  const submissions = () =>
    calls.filter((r) => r.path === jobs && r.method === "POST");
  await screen.findByText(/回执待核实/);
  const hold = await button("核实原请求");
  const original = submissions()[0].body.request_id;
  const readOriginal = () =>
    calls.filter((r) => r.method === "GET" && r.path === jobs + "/" + original);

  fireEvent.click(hold);
  await waitFor(() =>
    expect(readOriginal().some((r) => r.status === 404)).toBe(true),
  );
  expect((await backend.exchange({ path: status })).body.write_eligible).toBe(
    true,
  );
  expect(Object.values(sessionStorage)).toContain(original);
  expect(screen.queryByText(/采集未受理/)).toBeNull();

  cleanup();
  render(<App transport={transport} />);
  const second = await submissionControls();
  await screen.findByText(/回执待核实/);
  fireEvent.click(await button("核实原请求"));
  expect(second.submit.disabled).toBe(true);
  fireEvent.submit(second.submit.form!);
  expect(Object.values(sessionStorage)).toContain(original);
  expect(submissions()).toHaveLength(1);
});
