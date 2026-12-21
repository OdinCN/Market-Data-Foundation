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

function link(family: Family, asOf?: string, version?: string) {
  const params = new URLSearchParams({
    ui: "r5",
    view: "assets",
    asset: `mdf.market.tdx.${family}.weekly.native`,
    asset_revision: "r1",
  });
  if (asOf) params.set("as_of", asOf);
  if (version) params.set("version", version);
  return "#" + params;
}

function catalog(family: Family) {
  const ref = {
    identity: `mdf.market.tdx.${family}.daily.native`,
    revision: "r1",
  };
  return {
    status: "OK",
    packages: [
      {
        package_id: "tdx",
        name: "离线测试目录",
        history_completeness: "COMPLETE",
        capabilities: [
          {
            capability_id: family + "_daily_candidate",
            definition_ref: ref,
            title: family,
          },
        ],
        assets: [
          {
            identity: ref.identity,
            revisions: [
              {
                definition_ref: ref,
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
  };
}

const points = [
  {
    input: "2026-11-28T06:30:00.123456-05:00",
    beijing: "2026-11-28T19:30:00.123456+08:00",
  },
  {
    input: "2026-11-28T11:30:00.123457Z",
    beijing: "2026-11-28T19:30:00.123457+08:00",
  },
  { input: undefined, beijing: undefined },
];

it.each(["index", "stock"] as const)(
  "real App and real %s routers retain source, microsecond cutoffs on first load and hash change, then latest",
  async (family) => {
    const bridge = asgi("synthetic_releases", "native_week_links_exchange.py");
    const path =
      family === "index"
        ? "/api/r5/tdx/index/kline/query"
        : "/api/r5/tdx/daily/query";
    const picker = "/api/r5/tdx/stock/weekly/instruments";
    const receipts: { url: URL; method: string; status: number; body: any }[] =
      [];
    const transport: Transport = async (input, init) => {
      const url = new URL(String(input), "https://fixture.invalid");
      const method = init?.method ?? "GET";
      expect(method).toBe("GET");
      if (url.pathname === "/api/r5/packages")
        return Response.json(catalog(family));
      if (
        (url.pathname === path && url.searchParams.get("period") === "1w") ||
        (family === "stock" && url.pathname === picker)
      ) {
        const actual = await bridge.exchange({
          path: url.pathname + url.search,
          method,
        });
        receipts.push({
          url,
          method,
          status: actual.status,
          body: actual.body,
        });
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
      const ui =
        family === "stock"
          ? within(
              await screen.findByRole("region", { name: "沪深北 A 股周 K 线" }),
            )
          : screen;
      const mode = await ui.findByRole("combobox", { name: "查询方式" });
      fireEvent.change(mode, { target: { value: "latest" } });
      const submit = ui.getByRole<HTMLButtonElement>("button", {
        name: "查询数据",
      });
      await waitFor(() => expect(submit.disabled).toBe(false), {
        timeout: 5000,
      });
      fireEvent.click(submit);
      await waitFor(
        () =>
          expect(receipts.filter((r) => r.url.pathname === path)).toHaveLength(
            i + 1,
          ),
        { timeout: 7500 },
      );
      const actual = receipts.filter((r) => r.url.pathname === path)[i];
      const params = actual.url.searchParams;
      expect(actual.status, JSON.stringify(actual.body)).toBe(200);
      expect(params.get("weekly_source")).toBe("native");
      expect(params.get("local_only")).toBe("true");
      expect(actual.body.provider_requests).toBe(0);
      const table = await ui.findByRole("table", {
        name: family === "index" ? "指数K线结果" : "股票周K结果",
      });
      if (family === "index") {
        expect(params.get("as_of")).toBe(point.beijing ?? null);
        expect(actual.body.rows.length).toBe(i === 0 ? 2 : 3);
        expect(
          actual.body.rows.every(
            (r: any) => r.source_mode === "native_retained",
          ),
        ).toBe(true);
        expect(within(table).getByText("tdx-ex:62:5:950108")).toBeTruthy();
        expect(Boolean(within(table).queryByText("index:0:399001"))).toBe(
          i !== 0,
        );
      } else {
        const picks = receipts.filter((r) => r.url.pathname === picker);
        expect(picks.at(-1)?.url.searchParams.get("as_of")).toBe(
          point.beijing ?? null,
        );
        expect(params.get("as_of")).toBe(picks.at(-1)?.body.as_of);
        if (i < 2) expect(params.get("as_of")).toBe(point.beijing);
        else
          expect([
            "2026-11-28T12:00:00Z",
            "2026-11-28T12:00:00+00:00",
          ]).toContain(params.get("as_of"));
        expect(actual.body.rows).toHaveLength(1);
        expect(
          within(table).getByText(i === 0 ? "12.345" : "24.567"),
        ).toBeTruthy();
        expect(within(table).getByText("留存原生周 K")).toBeTruthy();
      }
      console.info(
        "native-week-actual",
        family,
        i,
        actual.url.pathname + actual.url.search,
        actual.status,
        actual.body.as_of,
        actual.body.rows.length,
        actual.body.provider_requests,
      );
    }
  },
  20000,
);

it("refuses an untyped index week version on first load and route changes without querying or rewriting the hash", async () => {
  const bridge = asgi("synthetic_releases", "native_week_links_exchange.py");
  const requests: URL[] = [];
  const receipts: { status: number; body: any }[] = [];
  const path = "/api/r5/tdx/index/kline/query";
  const transport: Transport = async (input, init) => {
    const url = new URL(String(input), "https://fixture.invalid");
    expect(init?.method ?? "GET").toBe("GET");
    if (url.pathname === "/api/r5/packages")
      return Response.json(catalog("index"));
    if (url.pathname.startsWith("/api/r5/tdx/index/")) {
      requests.push(url);
      if (url.pathname === path) {
        const actual = await bridge.exchange({
          path: url.pathname + url.search,
          method: "GET",
        });
        receipts.push(actual);
        return Response.json(actual.body, { status: actual.status });
      }
    }
    return Response.json({ status: "UNKNOWN" }, { status: 404 });
  };
  const selectHash = async (target: string) => {
    await act(async () => {
      history.replaceState(null, "", target);
      window.dispatchEvent(new Event("hashchange"));
    });
  };
  const blocked = async (pin: string, hash: string, count: number) => {
    const alert =
      await screen.findByText(/无法确认它指行情来源版本还是指数目录版本/);
    expect(alert.getAttribute("role")).toBe("alert");
    expect(within(alert).getByText(`version=${pin}`)).toBeTruthy();
    expect(location.hash).toBe(hash);
    expect(screen.queryByRole("button", { name: "查询数据" })).toBeNull();
    expect(screen.queryByRole("button", { name: "搜索名录" })).toBeNull();
    expect(screen.queryByRole("table", { name: "指数K线结果" })).toBeNull();
    expect(requests).toHaveLength(count);
  };
  const read = async (i: number, count: number) => {
    fireEvent.change(
      await screen.findByRole("combobox", { name: "查询方式" }),
      { target: { value: "latest" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "查询数据" }));
    await screen.findByRole("table", { name: "指数K线结果" });
    expect(requests).toHaveLength(i + 1);
    const url = requests[i];
    expect(url.pathname).toBe(path);
    expect(url.searchParams.get("as_of")).toBe(points[i].beijing ?? null);
    expect(url.searchParams.get("weekly_source")).toBe("native");
    expect(url.searchParams.has("version")).toBe(false);
    expect(url.searchParams.has("catalog_snapshot_id")).toBe(false);
    expect(receipts[i].status).toBe(200);
    expect(receipts[i].body.provider_requests).toBe(0);
    expect(receipts[i].body.rows).toHaveLength(count);
    expect(
      receipts[i].body.rows.every(
        (r: any) => r.source_mode === "native_retained",
      ),
    ).toBe(true);
  };

  const initial = link("index", points[0].input, "v-old");
  history.replaceState(null, "", initial);
  render(<App transport={transport} />);
  await blocked("v-old", initial, 0);

  await selectHash(link("index", points[0].input)); // Deliberate unpin; exact cutoff is unchanged.
  await read(0, 2);

  const changed = link("index", points[1].input, "older-directory");
  await selectHash(changed);
  await blocked("older-directory", changed, 1); // The previous result cannot survive the new pin.

  await selectHash(link("index", points[1].input));
  await read(1, 3);

  await selectHash(link("index"));
  await read(2, 3);
  console.info(
    "index-week-untyped-pin",
    "no requests for either opaque pin",
    "unpinned native rows 2/3/3",
  );
}, 20000);

it("the real index weekly routes distinguish the two legacy version meanings and the unified route rejects generic version", async () => {
  const bridge = asgi("synthetic_releases", "native_week_links_exchange.py");
  const legacy = "/api/r5/tdx/index/weekly/query?";
  const fields = "day=2026-11-27&version=directory-held-old";
  const ordinary = await bridge.exchange({
    path: legacy + "market=1&instrument=000001&" + fields,
    method: "GET",
  });
  expect(ordinary.status).toBe(200);
  expect(ordinary.body.snapshot_id).toBe("directory-current");
  expect(ordinary.body.rows).toHaveLength(0); // This value is not a published source version in the fixture.
  const ordinaryKnown = await bridge.exchange({
    path: legacy + "market=1&instrument=000001&day=2026-11-27&version=v-old",
    method: "GET",
  });
  expect(ordinaryKnown.status).toBe(200);
  expect(ordinaryKnown.body.rows).toHaveLength(1);
  expect(ordinaryKnown.body.rows[0].version).toBe("v-old");
  const exact = await bridge.exchange({
    path: legacy + "security_id=index%3A1%3A000001&" + fields,
    method: "GET",
  });
  expect(exact.status).toBe(200);
  expect(exact.body.snapshot_id).toBe("directory-held-old");
  expect(exact.body.rows).toHaveLength(1);
  expect(exact.body.rows[0].version).toBe("v-old"); // Source is not filtered by that directory identity.
  const unified = await bridge.exchange({
    path: "/api/r5/tdx/index/kline/query?period=1w&mode=latest&weekly_source=native&version=directory-held-old",
    method: "GET",
  });
  expect(unified.status).toBe(400);
  expect(unified.body.classification).toBe("tdx_index_parameters");
  expect(
    [ordinary, ordinaryKnown, exact, unified].map(
      (r) => r.body.provider_requests,
    ),
  ).toEqual([0, 0, 0, 0]);
  console.info(
    "index-week-version-contract",
    "ordinary source 0/1 rows",
    "exact directory 1 row",
    "unified 400",
  );
}, 12000);
