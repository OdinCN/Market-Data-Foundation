import "./offlineTestSetup";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Transport } from "./api";
import type { FamilyProps } from "./RuntimeFamily";
import { TDX_FAMILY } from "./TdxDailyFamily";
import { TdxStockWeeklyHelp, TdxStockWeeklyQuery } from "./TdxStockWeekly";

const prefix = "/api/r5/tdx/stock/weekly";
const main = "/api/r5/tdx/daily";
const asOf = "2026-11-30T06:00:00.123456Z";
const version = "synthetic-stock-week-release";
const identities = [
  { market: 0, instrument: "000002", start: "2026-11-23", end: "2026-11-30" },
  { market: 1, instrument: "600000", start: "2026-11-23", end: "2026-11-30" },
  { market: 2, instrument: "920002", start: "2026-11-23", end: "2026-11-30" },
];

afterEach(() => cleanup());

function props(
  transport: Transport,
  asOf?: string,
  fixedVersion?: string,
): FamilyProps {
  const fields = new URLSearchParams(asOf ? { as_of: asOf } : {});
  if (fixedVersion) fields.set("version", fixedVersion);
  return {
    transport,
    generation: 0,
    navigate: vi.fn(),
    route: {
      view: "assets",
      invalid: false,
      fields,
    },
  };
}

function fixture(
  seen: URL[],
  change?: (url: URL) => Response | undefined,
): Transport {
  return async (input, init) => {
    expect(init?.method).toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    seen.push(url);
    const alternate = change?.(url);
    if (alternate) return alternate;
    if (url.pathname === main + "/summary")
      return Response.json({ markets: [] });
    if (url.pathname === main + "/status")
      return Response.json({ defaults: { end: "2026-11-30" } });
    if (url.pathname === main + "/query" && !url.searchParams.has("period"))
      return Response.json({
        rows: [],
        total: 0,
        next_offset: null,
        provider_requests: 0,
        as_of: asOf,
      });
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: {
          query: main + "/query?period=1w",
          instruments: prefix + "/instruments",
        },
        parameters: { day: "周内指定交易日", version: "周发布版本" },
      });
    const p = url.searchParams;
    const offset = Number(p.get("offset"));
    const limit = Number(p.get("limit"));
    const pins = {
      as_of: p.get("as_of") ?? asOf,
      version,
      period: "1w",
      total: limit + 1,
      limit,
      offset,
      next_offset: offset === 0 ? limit : null,
      provider_requests: 0,
    };
    const candidates = identities.filter(
      (row) =>
        (!p.has("market") || String(row.market) === p.get("market")) &&
        (!p.get("search") || row.instrument.includes(p.get("search")!)),
    );
    if (url.pathname === prefix + "/instruments")
      return Response.json({ ...pins, rows: candidates });
    expect(url.pathname).toBe(main + "/query");
    expect(p.get("period")).toBe("1w");
    expect(p.get("local_only")).toBe("true");
    return Response.json({
      ...pins,
      local_only: true,
      rows: candidates
        .filter(
          (item) =>
            !p.has("instrument") || item.instrument === p.get("instrument"),
        )
        .map((item) => ({
          ...item,
          version,
          trading_day: "2026-11-30",
          week_start: "2026-11-30",
          week_end: "2026-12-04",
          source_trading_day: "2026-11-30",
          is_final: item.market !== 2,
          open: 1001,
          amount: 123400,
          native_price_unit: "千分之一元",
          prices: { open: "1.001", close: "1.100" },
          price_unit: "元",
          volume_lots: 12,
          amount_yuan: "123.400",
          received_at_raw: "2026-11-30 13:59:00",
          received_at: "2026-11-30T06:00:00Z",
          first_available_at: asOf,
        })),
    });
  };
}

const visibleWeek = () =>
  within(screen.getByRole("region", { name: "沪深北 A 股周 K 线" }));
const queryButton = () =>
  visibleWeek().getByRole<HTMLButtonElement>("button", { name: "查询数据" });
const queries = (seen: URL[]) =>
  seen.filter(
    (url) =>
      url.pathname === main + "/query" &&
      url.searchParams.get("period") === "1w",
  );

it("keeps the existing day query as the default and preserves its stock when switching back", async () => {
  const seen: URL[] = [];
  render(<TDX_FAMILY.Query {...props(fixture(seen))} />);
  const period = screen.getByRole<HTMLSelectElement>("combobox", {
    name: "周期",
  });
  expect(period.value).toBe("1d");
  expect(
    screen.queryByRole("region", { name: "沪深北 A 股周 K 线" }),
  ).toBeNull();
  expect(seen.some((url) => url.pathname.startsWith(prefix))).toBe(false);
  const dayCode = screen.getByRole<HTMLInputElement>("textbox", {
    name: "证券代码",
  });
  fireEvent.change(dayCode, { target: { value: "600000" } });
  fireEvent.change(period, { target: { value: "1w" } });
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  fireEvent.change(period, { target: { value: "1d" } });
  expect(
    screen.getByRole<HTMLInputElement>("textbox", { name: "证券代码" }).value,
  ).toBe("600000");
});

it("picks a North Exchange identity and keeps the microsecond cutoff without pinning either page", async () => {
  const seen: URL[] = [];
  let releasePicker!: () => void;
  const pickerReady = new Promise<void>((resolve) => {
    releasePicker = resolve;
  });
  const load = fixture(seen);
  const transport: Transport = async (input, init) => {
    const url = new URL(String(input), "https://fixture.invalid");
    if (
      url.pathname === prefix + "/instruments" &&
      url.searchParams.get("market") === "2"
    ) {
      await pickerReady;
    }
    return load(input, init);
  };
  render(<TdxStockWeeklyQuery {...props(transport, asOf)} />);
  fireEvent.change(visibleWeek().getByRole("combobox", { name: "市场" }), {
    target: { value: "2" },
  });
  const button = queryButton();
  expect(button.disabled).toBe(true);
  let firstClickValid: boolean | undefined;
  const observer = new MutationObserver(() => {
    if (button.disabled) return;
    observer.disconnect();
    firstClickValid = button.form?.checkValidity();
    button.click();
  });
  observer.observe(button, { attributes: true, attributeFilter: ["disabled"] });
  let table: HTMLElement;
  try {
    releasePicker();
    table = await screen.findByRole("table", { name: "股票周K结果" });
  } finally {
    observer.disconnect();
  }
  expect(firstClickValid).toBe(true);
  expect(queries(seen)).toHaveLength(1);
  expect(
    visibleWeek().getByRole<HTMLSelectElement>("combobox", { name: "股票身份" })
      .value,
  ).toBe("2:920002");
  expect(within(table).getByText("未收周")).toBeTruthy();
  expect(within(table).getByText("1.100")).toBeTruthy();
  expect(within(table).getByText("123.400")).toBeTruthy();
  fireEvent.click(within(table).getByText("原生字段与来源"));
  expect(within(table).getByText("1001 · 千分之一元")).toBeTruthy();
  expect(queries(seen)[0].searchParams.get("market")).toBe("2");
  expect(queries(seen)[0].searchParams.get("instrument")).toBe("920002");
  expect(queries(seen)[0].searchParams.get("as_of")).toBe(
    "2026-11-30T14:00:00.123456+08:00",
  );
  expect(queries(seen)[0].searchParams.has("version")).toBe(false);
  fireEvent.click(
    within(screen.getByLabelText("沪深北 A 股周 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await waitFor(() => expect(queries(seen)).toHaveLength(2));
  const second = queries(seen)[1].searchParams;
  expect(second.get("offset")).toBe("50");
  expect(second.get("as_of")).toBe(queries(seen)[0].searchParams.get("as_of"));
  const expected = new URLSearchParams(queries(seen)[0].searchParams);
  expected.set("offset", "50");
  expect(second.toString()).toBe(expected.toString());
  fireEvent.click(visibleWeek().getByRole("tab", { name: "原始响应" }));
  const http = within(
    await visibleWeek().findByRole("region", { name: "本次原始响应" }),
  );
  expect(http.getByText("HTTP 状态")).toBeTruthy();
  expect(http.getByText("耗时")).toBeTruthy();
  expect(http.getByText("完成时间")).toBeTruthy();
  expect(http.getByLabelText("原始 HTTP 正文").textContent).toContain(version);
});

it("expresses latest without dates and removes the selected stock for a three-market day cross-section", async () => {
  const seen: URL[] = [];
  render(<TdxStockWeeklyQuery {...props(fixture(seen))} />);
  const modes = visibleWeek().getByRole("combobox", { name: "查询方式" });
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  fireEvent.change(modes, { target: { value: "latest" } });
  fireEvent.click(queryButton());
  await screen.findByRole("table", { name: "股票周K结果" });
  const latest = queries(seen)[0].searchParams;
  expect(latest.get("latest")).toBe("true");
  expect(latest.get("market")).toBe("0");
  expect(latest.get("instrument")).toBe("000002");
  expect(latest.has("day")).toBe(false);
  expect(latest.has("start")).toBe(false);
  expect(latest.has("end")).toBe(false);
  fireEvent.change(modes, { target: { value: "cross" } });
  fireEvent.click(queryButton());
  const table = await screen.findByRole("table", { name: "股票周K结果" });
  expect(within(table).getByText("深市")).toBeTruthy();
  expect(within(table).getByText("沪市")).toBeTruthy();
  expect(within(table).getByText("北交所")).toBeTruthy();
  const cross = queries(seen)[1].searchParams;
  expect(cross.get("day")).toBe("2026-11-30");
  expect(cross.has("market")).toBe(false);
  expect(cross.has("instrument")).toBe(false);
  expect(cross.has("latest")).toBe(false);
});

it("keeps the edited cross-section day and completes the independently pinned request while an old picker resolves", async () => {
  const seen: URL[] = [];
  const lookups: URL[] = [];
  const read = fixture(seen);
  let returnPicker!: (response: Response) => void;
  const pendingPicker = new Promise<Response>((fulfill) => {
    returnPicker = fulfill;
  });
  let finishCross!: () => void;
  const pendingCross = new Promise<void>((fulfill) => {
    finishCross = fulfill;
  });
  let crossRequest: AbortSignal | null | undefined;
  const transport: Transport = async (input, init) => {
    const url = new URL(String(input), "https://fixture.invalid");
    if (url.pathname.endsWith("/instruments")) {
      lookups.push(url);
      return pendingPicker;
    }
    if (url.searchParams.get("offset") === "0") {
      crossRequest = init?.signal;
      await pendingCross;
    }
    return read(input, init);
  };
  render(<TdxStockWeeklyQuery {...props(transport, asOf)} />);
  await waitFor(() => expect(lookups).toHaveLength(1));
  fireEvent.change(visibleWeek().getByRole("combobox", { name: "查询方式" }), {
    target: { value: "cross" },
  });
  const day = visibleWeek().getByRole<HTMLInputElement>("textbox", {
    name: "交易日",
  });
  expect(day.value).toBe("2026-11-30");
  fireEvent.change(day, { target: { value: "2026-11-27" } });
  fireEvent.blur(day);
  fireEvent.change(visibleWeek().getByRole("combobox", { name: "市场" }), {
    target: { value: "2" },
  });
  expect(day.value).toBe("2026-11-27");
  fireEvent.click(queryButton());
  await waitFor(() => expect(crossRequest).toBeTruthy());
  await act(async () => {
    returnPicker(
      Response.json({
        rows: identities,
        total: identities.length,
        limit: 50,
        offset: 0,
        next_offset: null,
        as_of: "2026-11-20T06:00:00Z",
        period: "1w",
        provider_requests: 0,
        version: "old-picker-release",
      }),
    );
  });
  expect(crossRequest?.aborted).toBe(false);
  expect(lookups).toHaveLength(1);
  finishCross();
  expect(
    within(await screen.findByRole("table", { name: "股票周K结果" })).getByText(
      "920002",
    ),
  ).toBeTruthy();
  const first = queries(seen)[0].searchParams;
  expect(first.get("market")).toBe("2");
  expect(first.get("day")).toBe("2026-11-27");
  expect(first.get("as_of")).toBe("2026-11-30T14:00:00.123456+08:00");
  expect(first.has("version")).toBe(false);
  fireEvent.click(
    within(screen.getByLabelText("沪深北 A 股周 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await waitFor(() => expect(queries(seen)).toHaveLength(2));
  expect(queries(seen)[1].searchParams.has("version")).toBe(false);
  expect(queries(seen)[1].searchParams.get("as_of")).toBe(first.get("as_of"));
  expect(lookups).toHaveLength(1);
});

it("pages through different weekly releases without fixing the result to one release", async () => {
  const seen: URL[] = [];
  const instrument = "002436";
  const newer = "week-ending-2026-12-04";
  const older = "week-ending-2026-11-27";
  const queryTime = "2026-12-08T06:00:00.123456Z";
  const member = {
    market: 0,
    instrument,
    start: "2026-11-27",
    end: "2026-12-04",
  };
  const transport = fixture(seen, (url) => {
    const p = url.searchParams;
    const isPicker = url.pathname === prefix + "/instruments";
    const offset = Number(p.get("offset"));
    const limit = Number(p.get("limit"));
    const trading_day = offset === 0 ? "2026-12-04" : "2026-11-27";
    return Response.json({
      as_of: queryTime,
      version: isPicker ? newer : null,
      period: "1w",
      provider_requests: 0,
      local_only: true,
      offset,
      limit,
      total: limit + 1,
      next_offset: offset === 0 ? limit : null,
      rows: isPicker
        ? [offset === 0 ? identities[0] : member]
        : [
            {
              ...member,
              trading_day,
              week_end: trading_day,
              version: offset === 0 ? newer : older,
            },
          ],
    });
  });
  render(<TdxStockWeeklyQuery {...props(transport)} />);
  fireEvent.click(
    within(await screen.findByLabelText("周线股票候选 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  expect(seen[1].searchParams.get("offset")).toBe("50");
  expect(seen[1].searchParams.get("as_of")).toBe(queryTime);
  expect(seen[1].searchParams.has("version")).toBe(false);
  fireEvent.click(queryButton());
  const table = await screen.findByRole("table", { name: "股票周K结果" });
  expect(within(table).getAllByText("2026-12-04")).toHaveLength(2);
  expect(within(table).getByText(newer)).toBeTruthy();
  expect(queries(seen)[0].searchParams.get("instrument")).toBe(instrument);
  expect(queries(seen)[0].searchParams.get("as_of")).toBe(queryTime);
  expect(queries(seen)[0].searchParams.has("version")).toBe(false);

  fireEvent.click(
    within(screen.getByLabelText("沪深北 A 股周 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  expect(await within(table).findByText(older)).toBeTruthy();
  expect(queries(seen)).toHaveLength(2);
  const expected = new URLSearchParams(queries(seen)[0].searchParams);
  expected.set("offset", "50");
  expect(queries(seen)[1].searchParams.toString()).toBe(expected.toString());
});

it("honors an explicitly linked weekly release in the picker and both result pages", async () => {
  const seen: URL[] = [];
  render(<TdxStockWeeklyQuery {...props(fixture(seen), asOf, version)} />);
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  expect(seen[0].searchParams.get("version")).toBe(version);
  expect(seen[0].searchParams.has("source")).toBe(false);
  fireEvent.click(queryButton());
  await screen.findByRole("table", { name: "股票周K结果" });
  expect(queries(seen)[0].searchParams.get("version")).toBe(version);

  fireEvent.click(
    within(screen.getByLabelText("沪深北 A 股周 K 线 结果分页")).getByRole(
      "button",
      { name: "下一页" },
    ),
  );
  await waitFor(() => expect(queries(seen)).toHaveLength(2));
  const expected = new URLSearchParams(queries(seen)[0].searchParams);
  expected.set("offset", "50");
  expect(queries(seen)[1].searchParams.toString()).toBe(expected.toString());
});

it("uses the daily directory for synthesis and can switch to retained native weeks", async () => {
  const seen: URL[] = [];
  const transport = fixture(seen, (url) => {
    if (url.pathname !== main + "/query") return undefined;
    const native = url.searchParams.get("weekly_source") === "native";
    return Response.json({
      as_of: url.searchParams.get("as_of"),
      version: native ? version : null,
      period: "1w",
      offset: 0,
      limit: 50,
      next_offset: null,
      total: 1,
      provider_requests: 0,
      local_only: true,
      rows: [
        {
          ...identities[0],
          trading_day: "2026-11-30",
          source: native ? "native_weekly_retained" : "derived_daily",
          coverage_state: native ? undefined : "MISSING_DAILY_SESSIONS",
        },
      ],
    });
  });
  render(<TdxStockWeeklyQuery {...props(transport)} />);
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  expect(seen[0].searchParams.get("source")).toBe("daily");
  fireEvent.click(queryButton());
  let table = await screen.findByRole("table", { name: "股票周K结果" });
  expect(within(table).getByText("本地日 K 合成")).toBeTruthy();
  expect(within(table).getByText("日 K 有缺口")).toBeTruthy();

  fireEvent.change(visibleWeek().getByRole("combobox", { name: "周 K 来源" }), {
    target: { value: "native" },
  });
  await waitFor(() => expect(queryButton().disabled).toBe(false));
  fireEvent.click(queryButton());
  table = await screen.findByRole("table", { name: "股票周K结果" });
  expect(within(table).getByText("留存原生周 K")).toBeTruthy();
  const pickers = seen.filter(
    (url) => url.pathname === prefix + "/instruments",
  );
  expect(pickers.at(-1)?.searchParams.has("source")).toBe(false);
  expect(queries(seen).at(-1)?.searchParams.get("weekly_source")).toBe(
    "native",
  );
});

it("reads the weekly help separately and lists the unified primary query", async () => {
  const seen: URL[] = [];
  render(<TdxStockWeeklyHelp {...props(fixture(seen))} />);
  expect(seen).toHaveLength(0);
  fireEvent.click(screen.getByText("原生周线 API 说明"));
  const help = within(
    await screen.findByRole("table", { name: "股票周线只读接口" }),
  );
  expect(help.getByText(main + "/query?period=1w")).toBeTruthy();
  expect(help.getByText(prefix + "/instruments")).toBeTruthy();
});
