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
import {
  READ_ONLY_RUNTIME_ASSET_READERS,
  RUNTIME_FAMILIES,
} from "./runtimeFamilies";
import { TDX_OFFICIAL_INDEX_READER } from "./TdxOfficialIndexRoster";

afterEach(() => {
  cleanup();
  location.hash = "";
  sessionStorage.clear();
});

const prefix = "/api/r5/tdx/index/roster";
const publication = {
  snapshot_id: "index-v1",
  as_of: "2026-12-03T08:00:00.123456Z",
  available_at: "2026-12-02T09:00:00Z",
  coverage_snapshot_id: "none",
};
const metadata = {
  ...publication,
  total: 52,
  category_options: [{ value: "规模", label: "规模" }],
  compiler_options: [{ value: "中证指数有限公司", label: "中证指数有限公司" }],
};
const first = {
  official_id: "series:csi:000300",
  official_code: "000300",
  official_name: "沪深300",
  series: "csi",
  series_memberships: ["sse", "csi"],
  index_category: "规模",
  operator: "中证指数有限公司",
  joint_developers: ["上海证券交易所"],
};

function setup(transport: Transport) {
  render(
    <FamilyAssetReader
      family={TDX_OFFICIAL_INDEX_READER}
      transport={transport}
      navigate={vi.fn()}
      generation={0}
      route={{ view: "assets", fields: new URLSearchParams(), invalid: false }}
    />,
  );
}
const button = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: "查询数据" });

it("queries the official series at the Beijing cutoff and locks filters and version for the next page", async () => {
  const requests: URL[] = [];
  const transport: Transport = async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    requests.push(url);
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: {
          metadata: prefix + "/metadata",
          query: prefix + "/query",
          picker: prefix + "/picker",
          help: prefix + "/help",
        },
        parameters: { as_of: "按本地可用时间截止" },
      });
    if (url.pathname === prefix + "/metadata") return Response.json(metadata);
    expect(url.pathname).toBe(prefix + "/query");
    const offset = Number(url.searchParams.get("offset"));
    return Response.json({
      ...metadata,
      offset,
      limit: 50,
      next_offset: offset ? null : 50,
      provider_requests: 0,
      rows: [
        offset
          ? {
              ...first,
              official_id: "series:csi:932000",
              official_code: "932000",
              official_name: "中证2000",
              daily_available: true,
            }
          : first,
      ],
    });
  };
  setup(transport);
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.change(screen.getByRole("combobox", { name: "官方系列" }), {
    target: { value: "csi" },
  });
  fireEvent.click(screen.getByRole("checkbox", { name: "历史截止查询" }));
  expect(button().disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("截止时间（北京时间）"), {
    target: { value: "2026-12-03T16:00:00.123456" },
  });
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.change(screen.getByRole("combobox", { name: "指数类别" }), {
    target: { value: "规模" },
  });
  fireEvent.change(screen.getByRole("combobox", { name: "编制机构" }), {
    target: { value: "中证指数有限公司" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "代码或名称" }), {
    target: { value: "hs300" },
  });
  fireEvent.click(button());
  const table = await screen.findByRole("region", { name: "指数列表结果" });
  expect(within(table).getByText("沪深300")).toBeTruthy();
  expect(within(table).getByRole("cell", { name: "未核验" })).toBeTruthy();
  expect(within(table).getByText("上证、中证")).toBeTruthy();
  expect(
    within(table).getByText("中证指数有限公司、上海证券交易所"),
  ).toBeTruthy();
  expect(screen.getByText("覆盖证据批次").nextElementSibling?.textContent).toBe(
    "未提供",
  );
  const historyMetadata = requests.find(
    (url) =>
      url.pathname.endsWith("/metadata") && url.searchParams.has("as_of"),
  );
  expect(historyMetadata?.searchParams.get("as_of")).toBe(
    "2026-12-03T16:00:00.123456+08:00",
  );
  const queryUrls = () =>
    requests.filter((url) => url.pathname === prefix + "/query");
  const firstParams = Object.fromEntries(queryUrls()[0].searchParams);
  expect(firstParams).toEqual({
    view: "official_series",
    projection: "summary",
    series: "csi",
    index_category: "规模",
    compiler: "中证指数有限公司",
    search: "hs300",
    as_of: publication.as_of,
    snapshot_id: publication.snapshot_id,
    coverage_snapshot_id: "none",
    offset: "0",
    limit: "50",
  });

  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  const exRow = await screen.findByRole("row", { name: /中证2000/ });
  expect(within(exRow).getByRole("cell", { name: "可用" })).toBeTruthy();
  expect(Object.fromEntries(queryUrls()[1].searchParams)).toEqual({
    ...firstParams,
    offset: "50",
  });
  const facts = screen.getByRole("region", { name: "本次原始响应" });
  expect(within(facts).getByText("200")).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  expect(screen.getByLabelText("原始 HTTP 正文").textContent).toContain(
    '"official_code":"932000"',
  );
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  expect(await screen.findByText("按本地可用时间截止")).toBeTruthy();
  expect(
    RUNTIME_FAMILIES.some(
      (family) => family.asset === TDX_OFFICIAL_INDEX_READER.asset,
    ),
  ).toBe(false);
  expect(READ_ONLY_RUNTIME_ASSET_READERS).toContain(TDX_OFFICIAL_INDEX_READER);
});

it("rejects a page returning a different coverage batch while retaining the last valid page", async () => {
  setup(async (input) => {
    const url = new URL(String(input), "https://fixture.invalid");
    if (url.pathname.endsWith("/help"))
      return Response.json({ endpoints: {}, parameters: {} });
    if (url.pathname.endsWith("/metadata"))
      return Response.json({
        ...metadata,
        coverage_snapshot_id: "coverage-v1",
      });
    const offset = Number(url.searchParams.get("offset"));
    expect(url.searchParams.get("coverage_snapshot_id")).toBe("coverage-v1");
    return Response.json({
      ...metadata,
      coverage_snapshot_id: offset ? "coverage-v2" : "coverage-v1",
      offset,
      limit: 50,
      next_offset: offset ? null : 50,
      rows: offset ? [{ ...first, official_name: "错误批次" }] : [first],
    });
  });
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("沪深300");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "official_series_coverage_mismatch",
  );
  expect(screen.getByText("沪深300")).toBeTruthy();
  expect(screen.queryByText("错误批次")).toBeNull();
});

it("opens the registered index reader from the data asset catalog without offering collection", async () => {
  const asset = TDX_OFFICIAL_INDEX_READER.asset;
  const urls: string[] = [];
  const transport: Transport = async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    urls.push(url.pathname);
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
                capability_id: "index_roster_candidate",
                definition_ref: asset,
                title: "指数列表",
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
    if (url.pathname === prefix + "/metadata") return Response.json(metadata);
    if (url.pathname === prefix + "/help")
      return Response.json({ endpoints: {}, parameters: {} });
    if (url.pathname === prefix + "/query")
      return Response.json({
        ...metadata,
        offset: 0,
        limit: 50,
        next_offset: null,
        provider_requests: 0,
        rows: [first],
      });
    return Response.json({ status: "UNKNOWN" }, { status: 404 });
  };
  location.hash = "ui=r5&view=assets";
  render(<App transport={transport} />);
  fireEvent.click(
    await screen.findByRole("button", { name: /^选择 指数列表/ }),
  );
  const route = new URLSearchParams(location.hash.slice(1));
  expect(route.get("view")).toBe("assets");
  expect(route.get("asset")).toBe(asset.identity);
  expect(route.get("asset_revision")).toBe("r1");
  expect(screen.queryByRole("button", { name: "采集数据" })).toBeNull();
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  expect(await screen.findByText("沪深300")).toBeTruthy();
  expect(urls).toContain(prefix + "/query");
  expect(urls.filter((url) => url.startsWith(prefix + "/"))).toEqual(
    expect.arrayContaining([
      prefix + "/metadata",
      prefix + "/help",
      prefix + "/query",
    ]),
  );
  expect(
    urls.some(
      (url) => url.startsWith(prefix + "/") && /jobs|strategy|quote/.test(url),
    ),
  ).toBe(false);
});
