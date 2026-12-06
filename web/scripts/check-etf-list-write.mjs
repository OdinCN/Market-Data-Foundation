/** Real built UI + HTTP. Use only fixture listeners on explicit loopback ports. */
import assert from "node:assert/strict";
import { writeFile } from "node:fs/promises";
import { chromium } from "playwright";

const [writeOrigin, readOrigin, evidence] = process.argv.slice(2);
for (const value of [writeOrigin, readOrigin]) {
  const url = new URL(value);
  assert.equal(value, url.origin);
  assert.equal(url.hostname, "127.0.0.1");
  assert.equal(url.protocol, "http:");
  assert(Number(url.port) > 0 && url.port !== "18768");
}
assert.notEqual(writeOrigin, readOrigin);
assert(evidence);
const title = "沪深场内基金名录";
const idKey = "mdf.market.tdx.etf.directory@r1";
const jobs = "/api/r5/tdx/live-workbench/etf-list/jobs";
const strategy = jobs.replace(/jobs$/, "strategy");
const query = "/api/r5/tdx/etf/list/query";
const browser = await chromium.launch({
  executablePath: process.env.MDF_BROWSER_EXECUTABLE,
  args: ["--no-sandbox", "--disable-dev-shm-usage"],
});
const route = (page) => new URLSearchParams(new URL(page.url()).hash.slice(1));
const button = (page, name) => page.getByRole("button", { name, exact: true });
const paths = (response, method, path) =>
  response.request().method() === method &&
  new URL(response.url()).pathname === path;
async function catalog(origin) {
  const page = await browser.newPage({
    viewport: { width: 1440, height: 980 },
    serviceWorkers: "block",
  });
  await page.route("**/*", (route) =>
    new URL(route.request().url()).origin === origin
      ? route.continue()
      : route.abort(),
  );
  const writes = [];
  page.on("request", (request) => {
    if (request.method() !== "GET")
      writes.push({
        path: new URL(request.url()).pathname,
        body: request.postDataJSON(),
      });
  });
  await page.goto(origin + "/pce#ui=r5&view=assets");
  await page
    .getByRole("button", { name: new RegExp("^选择 " + title) })
    .click();
  return { page, writes };
}
async function checkQuery(page, version) {
  const response = page.waitForResponse((r) => paths(r, "GET", query));
  await button(page, "查询数据").click();
  const result = await response;
  assert.equal(result.status(), 200);
  const data = await result.json();
  assert.equal(data.total, 7);
  assert.equal(data.provider_requests, 0);
  if (version) assert.equal(data.version, version);
  await page
    .getByRole("region", { name: "基金名录结果" })
    .getByText("样本基金589990", { exact: true })
    .waitFor();
  return data.version;
}
const shell = (page, id) =>
  page.locator(
    `section[data-execution-id="${id}"][data-execution-asset="${idKey}"]`,
  );
try {
  const { page, writes } = await catalog(writeOrigin);
  await page.getByRole("tab", { name: "API说明" }).click();
  await page.getByRole("table", { name: "基金名录只读接口" }).waitFor();
  await button(page, "采集数据").click();
  const submit = button(page, "提交采集任务");
  await submit.locator("xpath=ancestor::form").getByRole("checkbox").check();
  const accepted = page.waitForResponse((r) => paths(r, "POST", jobs));
  await submit.click();
  const response = await accepted;
  assert.equal(response.status(), 202);
  const { request_id: id } = await response.json();
  const brief = page
    .getByRole("complementary", { name: "执行简报" })
    .getByRole("button", { name: new RegExp(id) });
  assert.equal(route(page).get("tab"), "new");
  await brief.click();
  const detail = shell(page, id);
  await detail.waitFor();
  await page
    .locator(`tr[aria-selected="true"][data-execution-id="${id}"]`)
    .waitFor();
  const result = button(detail, "查看资产数据");
  await result.waitFor();
  const canonical = await page.request.get(writeOrigin + jobs + "/" + id);
  const completed = await canonical.json();
  assert.equal(completed.request_id, id);
  assert.equal(completed.state, "COMPLETE");
  assert.equal(completed.rows, 7);
  assert.equal(completed.new_versions, 1);
  await result.click();
  const version = await checkQuery(page, completed.versions[0]);
  await button(page, "返回此执行记录").click();
  await button(shell(page, id), "查看周期任务").click();
  await page
    .locator('tr[aria-selected="true"][data-record-id="tdx-live-etf-list"]')
    .waitFor();
  const toggle = page.getByRole("switch", { name: title + "自动采集策略" });
  for (const enabled of [true, false]) {
    const saved = page.waitForResponse((r) => paths(r, "POST", strategy));
    const read = page.waitForResponse(
      async (r) =>
        paths(r, "GET", strategy) &&
        r.ok() &&
        (await r.json()).configured_enabled === enabled,
    );
    await toggle.click();
    assert.equal((await saved).status(), 200);
    assert.equal((await (await read).json()).configured_enabled, enabled);
    await page.waitForFunction(
      ({ name, enabled }) =>
        document
          .querySelector(`[role="switch"][aria-label="${name}"]`)
          ?.getAttribute("aria-checked") === String(enabled),
      { name: title + "自动采集策略", enabled },
    );
  }
  await button(page, "返回此执行记录").click();
  await shell(page, id).waitFor();
  assert.deepEqual(writes, [
    { path: jobs, body: { request_id: id } },
    { path: strategy, body: { enabled: true } },
    { path: strategy, body: { enabled: false } },
  ]);

  const readonly = await catalog(readOrigin);
  const readVersion = await checkQuery(readonly.page);
  assert.equal(await button(readonly.page, "采集数据").count(), 0);
  await button(readonly.page, "采集任务").click();
  await readonly.page.getByRole("tab", { name: "新建采集" }).click();
  await readonly.page.getByLabel("采集目标").selectOption(idKey);
  assert(await button(readonly.page, "提交采集任务").isDisabled());
  assert.deepEqual(readonly.writes, []);
  const denied = await readonly.page.request.post(readOrigin + jobs, {
    headers: { Origin: readOrigin },
    data: { request_id: id },
  });
  assert([403, 405].includes(denied.status()));
  await writeFile(
    evidence,
    JSON.stringify(
      {
        request_id: id,
        version,
        writes,
        readVersion,
        readOnlyPost: denied.status(),
      },
      null,
      2,
    ) + "\n",
  );
} finally {
  await browser.close();
}
