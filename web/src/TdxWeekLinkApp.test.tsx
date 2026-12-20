import "./offlineTestSetup";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import App from "./App";
import type { Transport } from "./api";
import { asgi, closeBridges } from "./workflowTestBridge";

afterEach(() => {
  cleanup();
  closeBridges();
  history.replaceState(null, "", "#");
  sessionStorage.clear();
});

type Family = "index" | "stock";

function link(family: Family, asOf?: string) {
  const params = new URLSearchParams({
    ui: "r5", view: "assets", asset: `mdf.market.tdx.${family}.weekly.native`,
    asset_revision: "r1",
  });
  if (asOf) params.set("as_of", asOf);
  return "#" + params;
}

function catalog(family: Family) {
  const ref = { identity: `mdf.market.tdx.${family}.daily.native`, revision: "r1" };
  return { status: "OK", packages: [{
    package_id: "tdx", name: "离线测试目录", history_completeness: "COMPLETE",
    capabilities: [{ capability_id: family + "_daily_candidate", definition_ref: ref, title: family }],
    assets: [{ identity: ref.identity, revisions: [{
      definition_ref: ref, capability_enabled: true, source_entries: [],
      collect: { eligible: false }, plan: { eligible: false },
    }] }],
  }] };
}

const points = [
  { input: "2026-11-28T06:30:00.123456-05:00", beijing: "2026-11-28T19:30:00.123456+08:00" },
  { input: "2026-11-28T11:30:00.123457Z", beijing: "2026-11-28T19:30:00.123457+08:00" },
  { input: undefined, beijing: undefined },
];

it.each(["index", "stock"] as const)(
  "real App and real %s routers retain source, microsecond cutoffs on first load and hash change, then latest",
  async (family) => {
    const bridge = asgi("synthetic_releases", "native_week_links_exchange.py");
    const path = family === "index" ? "/api/r5/tdx/index/kline/query" : "/api/r5/tdx/daily/query";
    const picker = "/api/r5/tdx/stock/weekly/instruments";
    const receipts: { url: URL; method: string; status: number; body: any }[] = [];
    const transport: Transport = async (input, init) => {
      const url = new URL(String(input), "https://fixture.invalid");
      const method = init?.method ?? "GET";
      expect(method).toBe("GET");
      if (url.pathname === "/api/r5/packages") return Response.json(catalog(family));
      if ((url.pathname === path && url.searchParams.get("period") === "1w") ||
          (family === "stock" && url.pathname === picker)) {
        const actual = await bridge.exchange({ path: url.pathname + url.search, method });
        receipts.push({ url, method, status: actual.status, body: actual.body });
        return Response.json(actual.body, { status: actual.status });
      }
      return Response.json({ status: "UNKNOWN" }, { status: 404 });
    };

    history.replaceState(null, "", link(family, points[0].input));
    render(<App transport={transport} />);
    for (const [i, point] of points.entries()) {
      if (i) {
        await act(async () => {
          history.replaceState(null, "", link(family, point.input));
          window.dispatchEvent(new Event("hashchange"));
        });
      }
      const ui = family === "stock"
        ? within(await screen.findByRole("region", { name: "沪深北 A 股周 K 线" }))
        : screen;
      const mode = await ui.findByRole("combobox", { name: "查询方式" });
      fireEvent.change(mode, { target: { value: "latest" } });
      const submit = ui.getByRole<HTMLButtonElement>("button", { name: "查询数据" });
      await waitFor(() => expect(submit.disabled).toBe(false), { timeout: 5000 });
      fireEvent.click(submit);
      await waitFor(() => expect(receipts.filter((r) => r.url.pathname === path)).toHaveLength(i + 1), { timeout: 7500 });
      const actual = receipts.filter((r) => r.url.pathname === path)[i];
      const params = actual.url.searchParams;
      expect(actual.status, JSON.stringify(actual.body)).toBe(200);
      expect(params.get("weekly_source")).toBe("native");
      expect(params.get("local_only")).toBe("true");
      expect(actual.body.provider_requests).toBe(0);
      const table = await ui.findByRole("table", { name: family === "index" ? "指数K线结果" : "股票周K结果" });
      if (family === "index") {
        expect(params.get("as_of")).toBe(point.beijing ?? null);
        expect(actual.body.rows.length).toBe(i === 0 ? 2 : 3);
        expect(actual.body.rows.every((r: any) => r.source_mode === "native_retained")).toBe(true);
        expect(within(table).getByText("tdx-ex:62:5:950108")).toBeTruthy();
        expect(Boolean(within(table).queryByText("index:0:399001"))).toBe(i !== 0);
      } else {
        const picks = receipts.filter((r) => r.url.pathname === picker);
        expect(picks.at(-1)?.url.searchParams.get("as_of")).toBe(point.beijing ?? null);
        expect(params.get("as_of")).toBe(picks.at(-1)?.body.as_of);
        if (i < 2) expect(params.get("as_of")).toBe(point.beijing);
        else expect(["2026-11-28T12:00:00Z", "2026-11-28T12:00:00+00:00"]).toContain(params.get("as_of"));
        expect(actual.body.rows).toHaveLength(1);
        expect(within(table).getByText(i === 0 ? "12.345" : "24.567")).toBeTruthy();
        expect(within(table).getByText("留存原生周 K")).toBeTruthy();
      }
      console.info("native-week-actual", family, i, actual.url.pathname + actual.url.search,
        actual.status, actual.body.as_of, actual.body.rows.length, actual.body.provider_requests);
    }
  }, 20000,
);
