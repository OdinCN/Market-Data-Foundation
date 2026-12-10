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
import App from "./App";
import { FamilyAssetReader } from "./RuntimeFamily";
import {
  READ_ONLY_RUNTIME_ASSET_READERS,
  RUNTIME_FAMILIES,
} from "./runtimeFamilies";
import { TDX_FUND_ROSTER_READER } from "./TdxFundRoster";
import { route as readRoute } from "./workflowRoute";

afterEach(() => {
  cleanup();
  location.hash = "";
  sessionStorage.clear();
});
const prefix = "/api/r5/tdx/etf/list";
const publication = {
  version: "synthetic-funds-a",
  index_snapshot_id: "synthetic-index-a",
  as_of: "2026-05-11T10:00:00.123456Z",
  available_at: "2026-05-11T09:00:00Z",
};
const openSubscriptionType = "挂牌开放式基金（仅申赎）";
const moneySubscriptionType = "实时申赎货币基金";
const legacyOpenSubscriptionType = "类型待核（官方类型20）";
const metadata = {
  ...publication,
  options: {
    fund_type: ["ETF", openSubscriptionType, moneySubscriptionType],
    management_style: ["主动", "被动", "指数增强"],
    investment_direction: ["股票型"],
    investment_scope: ["跨市场"],
  },
  product_group_counts: { etf: 51, lof: 1, closed: 0, reits: 1 },
  compatibility: "classified_members_at",
};
const first = {
  fund_id: "fund:SH:519990",
  instrument: "519990",
  name: "样本主动基金",
  product_group: "etf",
  fund_type_raw: "ETF",
  management_style: ["主动"],
  investment_direction: ["股票型"],
  investment_scope: [],
  turnaround_status: "unknown",
  limit_20pct_status: "unknown",
  tracking_target: null,
  performance_benchmark: "样本比较基准收益率",
  index_link: { official_id: null, status: "active_not_applicable" },
};
const result = (offset = 0) => ({
  ...metadata,
  offset,
  total: 53,
  limit: 50,
  next_offset: offset ? null : 50,
  provider_requests: 0,
  rows: [
    offset
      ? {
          ...first,
          fund_id: "fund:SH:519991",
          instrument: "519991",
          name: "样本增强LOF",
          product_group: "lof",
          management_style: ["指数增强"],
          tracking_target: { code: "009999", name: "样本官方指数" },
          index_link: {
            official_id: "series:csi:009999",
            status: "verified_exact",
          },
        }
      : first,
  ],
});
const button = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: "查询数据" });
function setup(transport: Transport, fields = new URLSearchParams()) {
  render(
    <FamilyAssetReader
      family={TDX_FUND_ROSTER_READER}
      transport={transport}
      navigate={vi.fn()}
      generation={0}
      route={{ view: "assets", fields, invalid: false }}
    />,
  );
}
function transportFixture(
  queries: URL[],
  change?: (url: URL) => Response,
): Transport {
  return async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    if (url.pathname === prefix + "/filters")
      return Response.json({
        ...metadata,
        as_of: url.searchParams.get("as_of") ?? metadata.as_of,
      });
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: { query: prefix + "/query", filters: prefix + "/filters" },
        parameters: { as_of: "本地发布截止" },
        identity: "精确核验官方身份",
      });
    expect(url.pathname).toBe(prefix + "/query");
    queries.push(url);
    return (
      change?.(url) ??
      Response.json(result(Number(url.searchParams.get("offset"))))
    );
  };
}

it("uses the normal query form, preserves unknowns and benchmark, and pins both snapshots for paging", async () => {
  const queries: URL[] = [];
  setup(transportFixture(queries));
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.change(screen.getByRole("combobox", { name: "产品分类" }), {
    target: { value: "etf" },
  });
  fireEvent.click(button());
  const table = await screen.findByRole("region", { name: "基金名录结果" });
  expect(within(table).getByText("样本主动基金")).toBeTruthy();
  expect(within(table).getByText("未核实 · 未核实")).toBeTruthy();
  fireEvent.click(within(table).getByText("主动管理"));
  expect(screen.getByText("样本比较基准收益率")).toBeTruthy();
  expect(screen.getByText("跟踪指数代码").nextElementSibling?.textContent).toBe(
    "—",
  );
  expect(queries).toHaveLength(1);
  expect(queries[0].searchParams.get("security_type")).toBe("fund");
  expect(queries[0].searchParams.get("access_scope")).toBe("listed");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  expect(await screen.findByText("样本增强LOF")).toBeTruthy();
  expect(queries).toHaveLength(2);
  for (const key of ["version", "index_snapshot_id", "as_of"] as const)
    expect(queries[1].searchParams.get(key)).toBe(publication[key]);
  expect(
    screen
      .getAllByText(/curl/)
      .some((node) =>
        node.textContent?.includes("index_snapshot_id=synthetic-index-a"),
      ),
  ).toBe(true);
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  expect(screen.getByLabelText("原始 HTTP 正文").textContent).toContain(
    "series:csi:009999",
  );
  expect(screen.getByText("HTTP 状态").nextElementSibling?.textContent).toBe(
    "200",
  );
});

it("queries subscription categories on the server and clears listed filters when changing scope", async () => {
  const queries: URL[] = [];
  setup(
    transportFixture(queries),
    new URLSearchParams({
      access_scope: "subscription",
      fund_type: legacyOpenSubscriptionType,
      version: publication.version,
      index_snapshot_id: publication.index_snapshot_id,
      as_of: publication.as_of,
    }),
  );
  const scope = screen.getByRole("combobox", { name: "基金范围" });
  const category = screen.getByRole<HTMLSelectElement>("combobox", {
    name: "申赎基金类别",
  });
  await waitFor(() => expect(category.value).toBe(openSubscriptionType));
  expect(within(category).queryByRole("option", { name: "ETF" })).toBeNull();
  expect(screen.queryByRole("combobox", { name: "20%涨跌幅" })).toBeNull();

  async function query(at: number) {
    await waitFor(() => expect(button().disabled).toBe(false));
    fireEvent.click(button());
    await screen.findByText("样本主动基金");
    return queries[at].searchParams;
  }

  const fromLink = await query(0);
  expect(fromLink.get("fund_type")).toBe(legacyOpenSubscriptionType);
  expect(fromLink.get("access_scope")).toBe("subscription");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await screen.findByText("样本增强LOF");
  const nextPage = queries[1].searchParams;
  expect(nextPage.get("fund_type")).toBe(legacyOpenSubscriptionType);
  expect(nextPage.get("offset")).toBe("50");
  expect(nextPage.get("version")).toBe(publication.version);

  fireEvent.change(category, { target: { value: moneySubscriptionType } });
  const money = await query(2);
  expect(money.get("fund_type")).toBe(moneySubscriptionType);
  expect(money.get("offset")).toBe("0");

  fireEvent.change(scope, { target: { value: "listed" } });
  const limit = screen.getByRole("combobox", { name: "20%涨跌幅" });
  fireEvent.change(limit, { target: { value: "applies" } });
  const listed = await query(3);
  expect(listed.get("access_scope")).toBe("listed");
  expect(listed.get("limit_20pct_status")).toBe("applies");
  expect(listed.has("fund_type")).toBe(false);
  fireEvent.change(scope, { target: { value: "subscription" } });
  const subscription = await query(4);
  expect(subscription.get("access_scope")).toBe("subscription");
  expect(subscription.has("limit_20pct_status")).toBe(false);
  expect(subscription.has("fund_type")).toBe(false);
  expect(subscription.get("offset")).toBe("0");
});

const legacyFundRoute = {
  ui: "r5",
  view: "assets",
  asset: TDX_FUND_ROSTER_READER.asset.identity,
  asset_revision: TDX_FUND_ROSTER_READER.asset.revision,
  version: publication.version,
  index_snapshot_id: publication.index_snapshot_id,
  as_of: publication.as_of,
  access_scope: "subscription",
  limit_20pct_status: "applies",
  fund_type: legacyOpenSubscriptionType,
};

it("accepts the existing ETF directory filters and preserves exact values", () => {
  const params = new URLSearchParams({
    ...legacyFundRoute,
    limit_20pct: "true",
  });
  location.hash = params.toString();
  const route = readRoute();
  expect(route.invalid).toBe(false);
  for (const [key, value] of params) expect(route.fields.get(key)).toBe(value);
});

it.each([
  ["asset", "mdf.market.tdx.stock.roster"],
  ["asset_revision", "r2"],
  ["view", "collection"],
  ["tab", "local"],
  ["operation", "collect"],
  ["access_scope", "off-exchange"],
  ["limit_20pct_status", "true"],
  ["limit_20pct", "applies"],
  ["fund_type", ""],
  ["fund_type", "旧名称\u0000"],
  ["fund_type", "名".repeat(101)],
  ["fund_subtype", "equity"],
  ["constructor", "listed"],
])("rejects an ETF legacy route with invalid %s", (key, value) => {
  const params = new URLSearchParams(legacyFundRoute);
  // Isolate the filter gate from the separate index-snapshot route rule.
  params.delete("index_snapshot_id");
  params.set(key, value);
  location.hash = params.toString();
  expect(readRoute().invalid).toBe(true);
});

it("rejects repeated legacy ETF filters", () => {
  const params = new URLSearchParams(legacyFundRoute);
  params.append("access_scope", "listed");
  location.hash = params.toString();
  expect(readRoute().invalid).toBe(true);
});

it.each([
  {
    field: "limit_20pct_status",
    value: "applies",
    label: "20%涨跌幅状态 · 适用20%",
    remove: "清除20%涨跌幅状态",
  },
  {
    field: "limit_20pct",
    value: "true",
    label: "旧版20%涨跌幅 · 适用20%",
    remove: "清除旧版20%涨跌幅条件",
  },
])(
  "shows and clears the inherited $field without dropping other filters",
  async (condition) => {
    const queries: URL[] = [];
    const pinned = {
      version: publication.version,
      index_snapshot_id: publication.index_snapshot_id,
      as_of: publication.as_of,
    };
    const filters = {
      access_scope: "subscription",
      fund_type: legacyOpenSubscriptionType,
      market: "1",
      tag: "旧标签",
    };
    setup(
      transportFixture(queries, (url) =>
        Response.json(
          url.searchParams.has(condition.field)
            ? { ...result(), rows: [], total: 0, next_offset: null }
            : { ...result(), total: 117 },
        ),
      ),
      new URLSearchParams({
        ...pinned,
        ...filters,
        [condition.field]: condition.value,
      }),
    );

    const inherited = screen.getByRole("group", { name: "旧链接继承的条件" });
    expect(within(inherited).getByText(condition.label)).toBeTruthy();
    await waitFor(() => expect(button().disabled).toBe(false));
    fireEvent.click(button());
    await screen.findByText(/匹配 0 条基金/);
    expect(queries[0].searchParams.get(condition.field)).toBe(condition.value);

    fireEvent.click(
      within(inherited).getByRole("button", { name: condition.remove }),
    );
    expect(
      screen.queryByRole("group", { name: "旧链接继承的条件" }),
    ).toBeNull();
    expect(queries).toHaveLength(1);
    fireEvent.click(button());
    await screen.findByText(/匹配 117 条基金/);
    expect(queries[1].searchParams.has(condition.field)).toBe(false);
    for (const [field, value] of Object.entries({ ...pinned, ...filters })) {
      expect(queries[1].searchParams.get(field)).toBe(
        field === "as_of" ? queries[0].searchParams.get(field) : value,
      );
    }
  },
);

it("keeps fractional Beijing cutoffs, cancels old results on edits, and starts an unpinned new query", async () => {
  const queries: URL[] = [];
  setup(
    transportFixture(queries, (url) =>
      Response.json({
        ...result(),
        as_of: url.searchParams.get("as_of") ?? publication.as_of,
      }),
    ),
  );
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(screen.getByRole("checkbox", { name: "历史截止查询" }));
  expect(button().disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("截止时间（北京时间）"), {
    target: { value: "2026-05-11T18:00:00.123456" },
  });
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  expect(queries[0].searchParams.get("as_of")).toBe(
    "2026-05-11T18:00:00.123456+08:00",
  );
  fireEvent.change(screen.getByRole("textbox", { name: "代码或名称" }), {
    target: { value: "519990" },
  });
  expect(screen.queryByText("样本主动基金")).toBeNull();
  expect(queries).toHaveLength(1);
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  expect(queries).toHaveLength(2);
  expect(queries[1].searchParams.has("version")).toBe(false);
  expect(queries[1].searchParams.has("index_snapshot_id")).toBe(false);
});

it("rejects a mismatched index snapshot and preserves the selected page for retry", async () => {
  const queries: URL[] = [];
  let mismatch = true;
  setup(
    transportFixture(queries, (url) => {
      const offset = Number(url.searchParams.get("offset"));
      return Response.json({
        ...result(offset),
        index_snapshot_id:
          offset && mismatch ? "wrong-index" : publication.index_snapshot_id,
      });
    }),
  );
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  expect((await screen.findByRole("alert")).textContent).toBe(
    "fund_roster_index_snapshot_mismatch",
  );
  expect(screen.queryByText("样本增强LOF")).toBeNull();
  expect(screen.getByText("样本主动基金")).toBeTruthy();
  mismatch = false;
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await screen.findByText("样本增强LOF");
  expect(queries).toHaveLength(3);
  expect(queries[2].searchParams.get("index_snapshot_id")).toBe(
    publication.index_snapshot_id,
  );
});

it("registers in the catalog and opens query and API help without collection or strategy calls", async () => {
  const asset = TDX_FUND_ROSTER_READER.asset;
  const queries: URL[] = [];
  const paths: string[] = [];
  const reads = transportFixture(queries);
  const transport: Transport = async (input, init) => {
    const url = new URL(String(input), "https://fixture.invalid");
    paths.push(url.pathname);
    if (url.pathname === "/api/r5/packages")
      return Response.json({
        status: "OK",
        packages: [
          {
            package_id: "tdx",
            name: "TDX",
            history_completeness: "COMPLETE",
            capabilities: [
              {
                capability_id: "etf_list",
                definition_ref: asset,
                title: TDX_FUND_ROSTER_READER.title,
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
                    collect: { allowed: false },
                    plan: { eligible: false },
                  },
                ],
              },
            ],
          },
        ],
      });
    return reads(input, init);
  };
  location.hash = "ui=r5&view=assets";
  render(<App transport={transport} />);
  fireEvent.click(
    await screen.findByRole("button", { name: /^选择 沪深场内基金名录/ }),
  );
  await waitFor(() => expect(button().disabled).toBe(false));
  expect(new URLSearchParams(location.hash.slice(1)).get("asset")).toBe(
    asset.identity,
  );
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  fireEvent.click(screen.getByRole("tab", { name: "API说明" }));
  expect(await screen.findByText("精确核验官方身份")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "采集数据" })).toBeNull();
  expect(paths.some((path) => /jobs|strategy|source-query/.test(path))).toBe(
    false,
  );
  expect(queries).toHaveLength(1);
  expect(READ_ONLY_RUNTIME_ASSET_READERS).not.toContain(TDX_FUND_ROSTER_READER);
  expect(
    RUNTIME_FAMILIES.some((family) => family.asset.identity === asset.identity),
  ).toBe(true);
});

it("restores a dated version deep link and releases its pins when switching to latest", async () => {
  const queries: URL[] = [];
  setup(
    transportFixture(queries),
    new URLSearchParams({
      version: publication.version,
      index_snapshot_id: publication.index_snapshot_id,
      as_of: publication.as_of,
    }),
  );
  expect(
    screen.getByLabelText<HTMLInputElement>("截止时间（北京时间）").value,
  ).toBe("2026-05-11T18:00:00.123456");
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  expect(queries[0].searchParams.get("version")).toBe(publication.version);
  expect(queries[0].searchParams.get("index_snapshot_id")).toBe(
    publication.index_snapshot_id,
  );
  fireEvent.click(screen.getByRole("checkbox", { name: "历史截止查询" }));
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  for (const key of ["version", "index_snapshot_id", "as_of"])
    expect(queries[1].searchParams.has(key)).toBe(false);
});

it("opens an actual App historical link, pins pagination and updates the same asset on history navigation", async () => {
  const queries: URL[] = [];
  const filters: URL[] = [];
  const asset = TDX_FUND_ROSTER_READER.asset;
  const transport: Transport = async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    if (url.pathname === "/api/r5/packages")
      return Response.json({
        status: "OK",
        packages: [
          {
            package_id: "tdx",
            name: "TDX",
            history_completeness: "COMPLETE",
            capabilities: [
              {
                capability_id: "etf_list",
                definition_ref: asset,
                title: TDX_FUND_ROSTER_READER.title,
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
                    collect: { allowed: false },
                    plan: { eligible: false },
                  },
                ],
              },
            ],
          },
        ],
      });
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: { query: prefix + "/query" },
        parameters: {},
        identity: "样本帮助",
      });
    const pins = {
      version: url.searchParams.get("version") ?? publication.version,
      index_snapshot_id:
        url.searchParams.get("index_snapshot_id") ??
        publication.index_snapshot_id,
      as_of: url.searchParams.get("as_of") ?? publication.as_of,
    };
    if (url.pathname === prefix + "/filters") {
      filters.push(url);
      expect(url.searchParams.has("security_type")).toBe(false);
      return Response.json({ ...metadata, ...pins });
    }
    expect(url.pathname).toBe(prefix + "/query");
    queries.push(url);
    return Response.json({
      ...result(Number(url.searchParams.get("offset"))),
      ...pins,
    });
  };
  const fields = new URLSearchParams({
    ui: "r5",
    view: "assets",
    asset: asset.identity,
    asset_revision: "r1",
    version: publication.version,
    as_of: publication.as_of,
    index_snapshot_id: publication.index_snapshot_id,
  });
  location.hash = fields.toString();
  expect(readRoute().invalid).toBe(false);
  render(<App transport={transport} />);
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await screen.findByText("样本增强LOF");
  expect(queries).toHaveLength(2);
  for (const key of ["version", "as_of", "index_snapshot_id"])
    expect(queries[1].searchParams.get(key)).toBe(
      queries[0].searchParams.get(key),
    );
  fields.set("version", "synthetic-funds-b");
  fields.set("index_snapshot_id", "synthetic-index-b");
  fields.set("as_of", "2026-05-11T10:00:00.123457Z");
  await act(async () => {
    location.hash = fields.toString();
    window.dispatchEvent(new Event("hashchange"));
  });
  await waitFor(() =>
    expect(
      screen.getByLabelText<HTMLInputElement>("截止时间（北京时间）").value,
    ).toBe("2026-05-11T18:00:00.123457"),
  );
  await waitFor(() => expect(button().disabled).toBe(false));
  expect(screen.queryByText("样本增强LOF")).toBeNull();
  expect(queries).toHaveLength(2);
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  expect(queries).toHaveLength(3);
  expect(queries[2].searchParams.get("version")).toBe("synthetic-funds-b");
  expect(queries[2].searchParams.get("index_snapshot_id")).toBe(
    "synthetic-index-b",
  );
  expect(queries[2].searchParams.get("as_of")).toBe(
    "2026-05-11T18:00:00.123457+08:00",
  );
  expect(filters.length).toBeGreaterThanOrEqual(2);

  fields.set("access_scope", "subscription");
  fields.set("fund_type", legacyOpenSubscriptionType);
  fields.set("limit_20pct_status", "applies");
  await act(async () => {
    location.hash = fields.toString();
    window.dispatchEvent(new Event("hashchange"));
  });
  const inherited = await screen.findByRole("group", {
    name: "旧链接继承的条件",
  });
  await waitFor(() => expect(button().disabled).toBe(false));
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  expect(queries[3].searchParams.get("limit_20pct_status")).toBe("applies");
  fireEvent.click(
    within(inherited).getByRole("button", { name: "清除20%涨跌幅状态" }),
  );
  expect(screen.queryByRole("group", { name: "旧链接继承的条件" })).toBeNull();
  fireEvent.click(button());
  await screen.findByText("样本主动基金");
  expect(queries[4].searchParams.has("limit_20pct_status")).toBe(false);
  for (const key of [
    "access_scope",
    "fund_type",
    "version",
    "as_of",
    "index_snapshot_id",
  ])
    expect(queries[4].searchParams.get(key)).toBe(
      queries[3].searchParams.get(key),
    );

  fields.set("as_of", "2026-05-11T10:00:00.123458Z");
  await act(async () => {
    location.hash = fields.toString();
    window.dispatchEvent(new Event("hashchange"));
  });
  expect(
    await screen.findByRole("group", { name: "旧链接继承的条件" }),
  ).toBeTruthy();
});

it.each(["mdf.market.tdx.index.roster", "mdf.market.tdx.stock.roster"])(
  "rejects a fund index snapshot parameter on the unrelated asset %s",
  (identity) => {
    location.hash = new URLSearchParams({
      ui: "r5",
      view: "assets",
      asset: identity,
      asset_revision: "r1",
      version: publication.version,
      as_of: publication.as_of,
      index_snapshot_id: publication.index_snapshot_id,
    }).toString();
    expect(readRoute().invalid).toBe(true);
  },
);
