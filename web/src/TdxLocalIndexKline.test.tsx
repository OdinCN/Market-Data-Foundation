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
import App from "./App";
import { FamilyAssetReader } from "./RuntimeFamily";
import { TDX_LOCAL_INDEX_KLINE_READER } from "./TdxLocalIndexKline";

const queryPath = "/api/r5/tdx/index/kline/query";
const pickerPath = "/api/r5/tdx/index/roster/picker";
const officialId = "series:csi:932000";
const publication = {
  snapshot_id: "official-v1",
  coverage_snapshot_id: "none",
  as_of: "2026-12-03T08:00:00.123456Z",
};
const member = {
  official_id: officialId,
  official_code: "932000",
  official_name: "中证2000指数",
};
const bar = {
  official_id: officialId,
  security_id: "tdx-ex:62:5:932000",
  date: "2026-12-02",
  open: 23,
  high: 25,
  low: 22,
  close: 24,
  volume: null,
  amount: null,
  units: "EXHQ_NATIVE_INDEX_PRICE_ACTIVITY_UNVERIFIED",
};
const empty = {
  ...publication,
  offset: 0,
  limit: 50,
  total: 0,
  next_offset: null,
  provider_requests: 0,
  coverage_status: "empty",
  coverage_reason: "calendar_coverage_unknown",
  rows: [],
};

afterEach(() => {
  cleanup();
  location.hash = "";
  sessionStorage.clear();
});

const query = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: "查询数据" });
const change = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

function setup(transport: Transport) {
  render(
    <FamilyAssetReader
      family={TDX_LOCAL_INDEX_KLINE_READER}
      transport={transport}
      navigate={vi.fn()}
      generation={0}
      route={{ view: "assets", fields: new URLSearchParams(), invalid: false }}
    />,
  );
}

async function chooseIndex() {
  change("查找官方指数", "932000");
  fireEvent.click(screen.getByRole("button", { name: "搜索名录" }));
  await screen.findByRole("option", { name: /932000 中证2000指数/ });
  change("官方指数", officialId);
}

it("queries the chosen official index at a Beijing cutoff and preserves weekly source and page pins", async () => {
  const urls: URL[] = [];
  setup(async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    urls.push(url);
    if (url.pathname === pickerPath)
      return Response.json({ ...publication, rows: [member] });
    expect(url.pathname).toBe(queryPath);
    const offset = Number(url.searchParams.get("offset"));
    return Response.json(
      {
        ...publication,
        period: "1w",
        offset,
        total: 51,
        limit: 50,
        next_offset: offset ? null : 50,
        provider_requests: 0,
        coverage_status: "partial",
        coverage_reason: "session_not_closed",
        rows: [
          {
            ...bar,
            week_start: offset ? "2026-11-23" : "2026-11-30",
            week_end: offset ? "2026-11-27" : "2026-12-04",
            source_date: offset ? "2026-11-27" : "2026-12-02",
            is_complete: offset !== 0,
            source_mode: offset ? "native_retained" : "derived_daily",
          },
        ],
      },
      {
        headers: {
          "content-type": "application/json",
          "x-request-id": "local-kline-1",
        },
      },
    );
  });
  expect(query().disabled).toBe(true);
  change("周期", "1w");
  fireEvent.click(screen.getByRole("checkbox", { name: "历史截止查询" }));
  change("截止时间（北京时间）", "2026-12-03T16:00:00.123456");
  change("开始日期", "2026-11-23");
  change("结束日期", "2026-12-02");
  expect(query().disabled).toBe(true);
  await chooseIndex();
  fireEvent.click(query());

  const table = await screen.findByRole("table", { name: "指数K线结果" });
  expect(within(table).getByText("tdx-ex:62:5:932000")).toBeTruthy();
  expect(within(table).getByText("2026-12-04")).toBeTruthy();
  expect(within(table).getByText("2026-12-02")).toBeTruthy();
  expect(within(table).getByText("未完成")).toBeTruthy();
  expect(within(table).getByText("日 K 合成")).toBeTruthy();
  expect(screen.getByText(/本地覆盖部分可用.*交易时段尚未结束/)).toBeTruthy();
  expect(screen.getByText("覆盖证据批次").nextElementSibling?.textContent).toBe(
    "未提供",
  );
  const cutoff = "2026-12-03T16:00:00.123456+08:00";
  expect(Object.fromEntries(urls[0].searchParams)).toEqual({
    search: "932000",
    limit: "20",
    as_of: cutoff,
  });
  const fields = {
    period: "1w",
    mode: "range",
    official_id: officialId,
    start: "2026-11-23",
    end: "2026-12-02",
    local_only: "true",
    offset: "0",
    limit: "50",
    as_of: cutoff,
    catalog_snapshot_id: "official-v1",
    coverage_snapshot_id: "none",
  };
  expect(Object.fromEntries(urls[1].searchParams)).toEqual(fields);
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await within(table).findByText("已完成");
  expect(within(table).getByText("原生周 K")).toBeTruthy();
  expect(Object.fromEntries(urls[2].searchParams)).toEqual({
    ...fields,
    offset: "50",
    as_of: publication.as_of,
  });
  const preview = screen.getByRole("region", { name: "请求预览" });
  expect(within(preview).getByLabelText("请求 URL").textContent).toContain(
    "offset=50",
  );
  expect(screen.getByRole("region", { name: "本次原始响应" })).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  expect(screen.getByLabelText("原始 HTTP 正文").textContent).toContain(
    '"coverage_snapshot_id":"none"',
  );
});

it("uses one local endpoint for latest and weekly cross-section with correct fields and unknown calendar evidence", async () => {
  const urls: URL[] = [];
  setup(async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    expect(url.pathname).toBe(queryPath);
    urls.push(url);
    return Response.json({ ...empty, period: url.searchParams.get("period") });
  });

  change("查询方式", "latest");
  fireEvent.click(query());
  expect(await screen.findByText(/交易日历覆盖待核实/)).toBeTruthy();
  expect(screen.queryByRole("table", { name: "指数K线结果" })).toBeNull();
  change("周期", "1w");
  change("查询方式", "cross-section");
  expect(screen.queryByLabelText("官方指数")).toBeNull();
  expect(query().disabled).toBe(true);
  change("交易日", "2026-12-02");
  fireEvent.click(query());
  await waitFor(() => expect(urls).toHaveLength(2));
  expect(urls.map((url) => Object.fromEntries(url.searchParams))).toEqual([
    {
      period: "1d",
      mode: "latest",
      local_only: "true",
      limit: "50",
      offset: "0",
    },
    {
      period: "1w",
      mode: "cross-section",
      date: "2026-12-02",
      local_only: "true",
      limit: "50",
      offset: "0",
    },
  ]);
});

it("keeps the first page when a later page returns a different publication pin", async () => {
  setup(async (input) => {
    const url = new URL(String(input), "https://fixture.invalid");
    const offset = Number(url.searchParams.get("offset"));
    return Response.json({
      ...empty,
      period: "1d",
      offset,
      total: 51,
      next_offset: offset ? null : 50,
      coverage_status: "complete",
      coverage_reason: null,
      coverage_snapshot_id: offset ? "changed-coverage" : "first-coverage",
      rows: [{ ...bar, close: offset ? 27 : 24 }],
    });
  });
  change("查询方式", "latest");
  fireEvent.click(query());
  const table = await screen.findByRole("table", { name: "指数K线结果" });
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "tdx_index_kline_scope_mismatch",
  );
  expect(within(table).getByRole("cell", { name: "24" })).toBeTruthy();
  expect(within(table).queryByRole("cell", { name: "27" })).toBeNull();
});

it("opens the local K-line reader from the actual data asset screen with query and API help", async () => {
  const asset = TDX_LOCAL_INDEX_KLINE_READER.asset;
  const paths: string[] = [];
  const transport: Transport = async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    paths.push(url.pathname);
    if (url.pathname === "/api/r5/packages")
      return Response.json({
        status: "OK",
        packages: [
          {
            package_id: "tdx",
            name: "TDX 行情接入包",
            history_completeness: "COMPLETE",
            capabilities: [
              {
                capability_id: "index_daily_candidate",
                definition_ref: asset,
                title: "指数原生 K 线",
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
      });
    if (url.pathname === queryPath)
      return Response.json({ ...empty, period: "1d" });
    return Response.json({ status: "UNKNOWN" }, { status: 404 });
  };
  location.hash = "ui=r5&view=assets";
  render(<App transport={transport} />);
  fireEvent.click(
    await screen.findByRole("button", { name: /^选择 指数原生 K 线/ }),
  );
  const route = new URLSearchParams(location.hash.slice(1));
  expect(route.get("view")).toBe("assets");
  expect(route.get("asset")).toBe(asset.identity);
  expect(route.get("asset_revision")).toBe("r1");
  expect(screen.queryByRole("button", { name: "采集数据" })).toBeNull();
  change("查询方式", "latest");
  fireEvent.click(query());
  expect(await screen.findByText(/交易日历覆盖待核实/)).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  expect(screen.getByRole("table", { name: "指数K线查询参数" })).toBeTruthy();
  expect(paths.filter((path) => path.startsWith("/api/r5/tdx/index/"))).toEqual(
    [queryPath],
  );
});
