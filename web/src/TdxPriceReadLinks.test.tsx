import "./offlineTestSetup";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Transport } from "./api";
import {
  READ_ONLY_RUNTIME_ASSET_READERS,
  RUNTIME_FAMILIES,
} from "./runtimeFamilies";
import { route } from "./workflowRoute";

afterEach(() => {
  cleanup();
  history.replaceState(null, "", "#");
});

const families = ["sector", "etf", "index", "stock"];
const quoteAt = "2026-12-03T08:00:00.123456Z";

function retainedResult(family: string) {
  const common = {
    period: "1w",
    as_of: quoteAt,
    offset: 0,
    limit: 50,
    total: 1,
    next_offset: null,
    provider_requests: 0,
    local_only: true,
  };
  const week = {
    week_start: "2026-11-30",
    week_end: "2026-12-04",
    source_mode: "native_retained",
  };
  if (family === "index")
    return {
      ...common,
      snapshot_id: "local-official",
      coverage_snapshot_id: "none",
      coverage_status: "partial",
      coverage_reason: "session_not_closed",
      rows: [
        {
          ...week,
          official_id: "series:csi:932000",
          security_id: "tdx-ex:62:5:932000",
          date: "2026-12-02",
          source_date: "2026-12-02",
          is_complete: false,
          open: 23,
          high: 25,
          low: 22,
          close: 24,
          volume: null,
          amount: null,
          units: "EXHQ_NATIVE_INDEX_PRICE_ACTIVITY_UNVERIFIED",
        },
      ],
    };
  return {
    ...common,
    catalog_version: "local-catalog",
    version: "local-etf-week",
    rows: [
      {
        ...week,
        market: 1,
        instrument: "519990",
        name: "样本沪ETF",
        trading_day: "2026-12-02",
        source_trading_day: "2026-12-02",
        is_final: false,
        storage: "local",
        available_at: quoteAt,
        snapshot_available_at: quoteAt,
        received_at_raw: quoteAt,
        prices: { open: "4", high: "4.2", low: "3.9", close: "4.1" },
        amount_yuan: "987",
        volume_lots: 123,
      },
    ],
  };
}

it.each(families)(
  "opens the retained %s weekly read link on its current registered reader",
  async (family) => {
    const identity = `mdf.market.tdx.${family}.daily.native`;
    location.hash = `ui=r5&view=assets&asset=mdf.market.tdx.${family}.weekly.native&asset_revision=r1`;
    const page = route();
    expect(page.invalid).toBe(false);
    expect(page.fields.get("asset")).toBe(identity);
    expect(page.fields.get("weekly_source")).toBe("native");
    const reader = [
      ...RUNTIME_FAMILIES,
      ...READ_ONLY_RUNTIME_ASSET_READERS,
    ].find((item) => item.asset.identity === page.fields.get("asset"))!;
    const reqs: { url: URL; method: string }[] = [];
    const transport: Transport = async (input, init) => {
      const url = new URL(String(input), "https://fixture.invalid");
      reqs.push({ url, method: init?.method ?? "GET" });
      if (
        family === "etf" &&
        url.pathname === "/api/r5/tdx/etf/daily/instruments"
      )
        return Response.json({
          period: "1w",
          as_of: quoteAt,
          catalog_version: "local-catalog",
          version: "local-etf-week",
          provider_requests: 0,
          total: 1,
          limit: 50,
          offset: 0,
          next_offset: null,
          rows: [
            {
              market: 1,
              instrument: "519990",
              name: "样本沪ETF",
              start: "2026-11-30",
              end: "2026-12-02",
            },
          ],
        });
      return ["etf", "index"].includes(family) &&
        url.pathname.endsWith("/query")
        ? Response.json(retainedResult(family))
        : Response.json({ reason: "fixture_offline" }, { status: 503 });
    };
    const Query = reader.Query;
    await act(async () => {
      render(
        <Query
          route={page}
          generation={0}
          navigate={vi.fn()}
          transport={transport}
        />,
      );
    });
    expect(
      (screen.getByRole("combobox", { name: "周期" }) as HTMLSelectElement)
        .value,
    ).toBe("1w");
    if (family === "etf" || family === "index") {
      if (family === "etf") {
        fireEvent.click(screen.getByRole("button", { name: "搜索名录与留存" }));
        await screen.findByRole("option", { name: /SH 519990/ });
        fireEvent.change(screen.getByLabelText("ETF 标的"), {
          target: { value: "1:519990" },
        });
        fireEvent.change(screen.getByLabelText("开始日期"), {
          target: { value: "2026-11-30" },
        });
        fireEvent.change(screen.getByLabelText("结束日期"), {
          target: { value: "2026-12-02" },
        });
        expect(
          reqs.filter(
            ({ url }) => url.pathname === "/api/r5/tdx/etf/daily/instruments",
          ),
        ).toHaveLength(1);
      } else {
        fireEvent.change(screen.getByRole("combobox", { name: "查询方式" }), {
          target: { value: "latest" },
        });
      }
      const button = screen.getByRole<HTMLButtonElement>("button", {
        name: "查询数据",
      });
      expect(button.disabled).toBe(false);
      fireEvent.click(button);
      const table = await screen.findByRole("table", {
        name: family === "etf" ? "ETF K线结果" : "指数K线结果",
      });
      expect(
        within(table).getByText(
          family === "etf" ? "SH 519990" : "tdx-ex:62:5:932000",
        ),
      ).toBeTruthy();
      expect(within(table).getByText("原生周 K")).toBeTruthy();
      const queries = reqs.filter(({ url }) => url.pathname.endsWith("/query"));
      expect(queries).toHaveLength(1);
      const query = queries[0].url;
      expect(query.pathname).toBe(
        family === "etf"
          ? "/api/r5/tdx/etf/daily/query"
          : "/api/r5/tdx/index/kline/query",
      );
      expect(Object.fromEntries(query.searchParams)).toEqual(
        family === "etf"
          ? {
              period: "1w",
              local_only: "true",
              order: "desc",
              limit: "50",
              offset: "0",
              weekly_source: "native",
              market: "1",
              instrument: "519990",
              as_of: quoteAt,
              catalog_version: "local-catalog",
              start: "2026-11-30",
              end: "2026-12-02",
            }
          : {
              period: "1w",
              mode: "latest",
              local_only: "true",
              limit: "50",
              offset: "0",
              weekly_source: "native",
            },
      );
    }
    expect(reqs.length).toBeGreaterThan(0);
    expect(reqs.every(({ method }) => method === "GET")).toBe(true);
  },
);

it.each(families)(
  "does not reinterpret a %s collection link as a daily write",
  (family) => {
    const identity = `mdf.market.tdx.${family}.weekly.native`;
    location.hash = `ui=r5&view=collection&asset=${identity}&asset_revision=r1&period=1w`;
    const page = route();
    expect(page.invalid).toBe(true);
    expect(page.fields.get("asset")).toBe(identity);
  },
);

it("an explicit read period keeps the current source policy", () => {
  location.hash =
    "ui=r5&view=assets&asset=mdf.market.tdx.stock.daily.native&asset_revision=r1&period=1w";
  const page = route();
  expect(page.invalid).toBe(false);
  expect(page.fields.get("period")).toBe("1w");
  expect(page.fields.has("weekly_source")).toBe(false);
});
