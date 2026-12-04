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
import {
  BoardStatisticsHelp,
  BoardStatisticsQuery,
} from "./TdxBoardStatistics";

const prefix = "/api/r5/tdx/sector/statistics";
const instant = "2026-12-01T19:19:51.146138Z";
const sha = "1".repeat(64);
const dayRow = {
  code: "880006",
  name: "停板家数",
  metric: "limit_count",
  period: "1d",
  source_day: "2026-11-27",
  source_event_at: "2026-11-27T07:00:00Z",
  metric_value: null,
  metric_unit: null,
  advancing_count: null,
  declining_count: null,
  unchanged_count: null,
  stock_count: null,
  upper_limit_display: 426,
  lower_limit_display: 0.01,
  upper_limit_count: 426,
  lower_limit_count: null,
  native_open: 10,
  native_high: 436000,
  native_low: 1000,
  native_close: 426000,
  native_amount: 0,
  received_at: "2026-11-29T10:32:12.198280Z",
  available_at: instant,
  release_id: "synthetic-statistics-a",
  catalog_id: "synthetic-catalog-a",
  line_number: 7,
  wire_sha256: sha,
};
const weekRow = {
  ...dayRow,
  period: "1w",
  source_day: "2024-03-15",
  week_start: "2024-03-11",
  week_end: "2024-03-15",
  upper_limit_display: null,
  lower_limit_display: null,
  upper_limit_count: null,
  lower_limit_count: null,
  native_open: 10,
  native_high: 102000,
  native_low: 1000,
  native_close: 87000,
  native_amount: 17729488683008000,
};

afterEach(() => cleanup());

function panel(transport: Transport, code = "880006", cutoff = instant) {
  render(
    <BoardStatisticsQuery
      generation={0}
      transport={transport}
      initialCode={code}
      initialCutoff={cutoff}
      onClose={vi.fn()}
    />,
  );
}
function transportFor(
  queries: URL[],
  response?: (url: URL) => Response | undefined,
): Transport {
  return async (input, init) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = new URL(String(input), "https://fixture.invalid");
    queries.push(url);
    const replacement = response?.(url);
    if (replacement) return replacement;
    if (url.pathname === prefix + "/help")
      return Response.json({
        endpoints: { query: prefix + "/query" },
        parameters: { period: ["1d", "1w"], as_of: "带时区的可见时点" },
        fields: { wire_sha256: "来源原件摘要", source_day: "来源日期" },
      });
    expect(url.pathname).toBe(prefix + "/query");
    const p = url.searchParams;
    const weekly = p.get("period") === "1w";
    const offset = Number(p.get("offset"));
    const size = Number(p.get("limit"));
    return Response.json({
      rows:
        p.get("code") === "880097"
          ? [
              {
                ...dayRow,
                code: "880097",
                metric: "unconfirmed",
                name: "REITs",
                metric_value: 0,
                upper_limit_display: null,
                upper_limit_count: null,
                lower_limit_display: null,
              },
            ]
          : [weekly ? weekRow : dayRow],
      total: 48,
      period: weekly ? "1w" : "1d",
      as_of: p.get("as_of") ?? instant,
      offset,
      limit: size,
      next_offset: offset === 0 ? size : null,
      provider_requests: 0,
      local_only: true,
    });
  };
}

it("keeps the daily limit display distinct from its null integer count and preserves raw slots with evidence", async () => {
  const seen: URL[] = [];
  panel(transportFor(seen));
  const table = await screen.findByRole("table", {
    name: "TDX 统计指数值结果",
  });
  const row = within(table.getElementsByTagName("tbody")[0].rows[0]);
  expect(row.getByText("涨停家数").nextElementSibling?.textContent).toBe(
    "426 家",
  );
  expect(row.getByText("跌停显示").nextElementSibling?.textContent).toBe(
    "0.01",
  );
  expect(row.getByText("跌停家数").nextElementSibling?.textContent).toBe(
    "未核实",
  );
  fireEvent.click(row.getByText("原生槽位"));
  expect(row.getByText("OPEN").nextElementSibling?.textContent).toBe("10");
  expect(row.getByText("LOW").nextElementSibling?.textContent).toBe("1000");
  expect(row.getByText("AMOUNT").nextElementSibling?.textContent).toBe("0");
  fireEvent.click(row.getByText("来源证据"));
  expect(row.getByText("SHA-256").nextElementSibling?.textContent).toContain(
    sha,
  );
  expect(seen[0].searchParams.get("code")).toBe("880006");
  expect(seen[0].searchParams.get("as_of")).toBe(instant);
  expect(screen.getByText(/cURL 示例/)).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "原始响应" }));
  const http = within(screen.getByRole("region", { name: "本次原始响应" }));
  expect(http.getByText("HTTP 状态")).toBeTruthy();
  expect(http.getByText("耗时")).toBeTruthy();
  expect(http.getByText("完成时间")).toBeTruthy();
  expect(http.getByText(/北京时间/)).toBeTruthy();
  expect(http.getByLabelText("原始 HTTP 正文").textContent).toContain("0.01");
});

it("shows the original weekly slots and no interpreted daily limit counts", async () => {
  const seen: URL[] = [];
  panel(transportFor(seen));
  await screen.findByText("2026-11-27");
  fireEvent.change(screen.getByRole("combobox", { name: "周期" }), {
    target: { value: "1w" },
  });
  fireEvent.click(screen.getByRole("button", { name: "查询统计值" }));
  expect(await screen.findByText("周统计口径待核实")).toBeTruthy();
  expect(screen.getByText("周 2024-03-11 至 2024-03-15")).toBeTruthy();
  expect(screen.queryByText("涨停家数")).toBeNull();
  expect(screen.queryByText("跌停家数")).toBeNull();
  fireEvent.click(screen.getByText("原生槽位", { selector: "summary" }));
  expect(screen.getByText("AMOUNT").nextElementSibling?.textContent).toBe(
    "17729488683008000",
  );
  expect(seen.at(-1)?.searchParams.get("period")).toBe("1w");
});

it("keeps numeric zero and identifies an unconfirmed unit, including a frozen page cutoff", async () => {
  const seen: URL[] = [];
  panel(transportFor(seen), "880097", "");
  expect(await screen.findByText("0（单位未核实）")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await waitFor(() => expect(seen).toHaveLength(2));
  expect(seen[0].searchParams.has("as_of")).toBe(false);
  expect(seen[1].searchParams.get("as_of")).toBe(instant);
  expect(seen[1].searchParams.get("offset")).toBe("20");
  expect(seen[1].searchParams.get("code")).toBe("880097");
  expect(seen[1].searchParams.get("period")).toBe("1d");
  expect(seen[1].searchParams.get("limit")).toBe("20");
});

it("describes weekly and daily fields using the separate statistics API help", async () => {
  const seen: URL[] = [];
  render(<BoardStatisticsHelp generation={0} transport={transportFor(seen)} />);
  const label = screen.getByText("统计指数值 API 说明");
  fireEvent.click(label);
  const table = await screen.findByRole("table", { name: "统计指数只读接口" });
  expect(within(table).getByText(prefix + "/query")).toBeTruthy();
  expect(
    within(screen.getByRole("table", { name: "统计指数响应字段" })).getByText(
      "wire_sha256",
    ),
  ).toBeTruthy();
  expect(seen.every((url) => url.pathname.endsWith("/help"))).toBe(true);
});

it("refuses a returned page outside the selected cutoff", async () => {
  const seen: URL[] = [];
  panel(
    transportFor(seen, () =>
      Response.json({
        rows: [dayRow],
        total: 1,
        as_of: "2026-12-01T19:19:51.146139Z",
        period: "1d",
        offset: 0,
        limit: 20,
        local_only: true,
        provider_requests: 0,
      }),
    ),
  );
  expect(await screen.findByText("统计指数值读取失败。")).toBeTruthy();
  expect(
    screen.queryByRole("table", { name: "TDX 统计指数值结果" }),
  ).toBeNull();
});
