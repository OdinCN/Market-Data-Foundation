import "./offlineTestSetup";
import { act, cleanup, render, screen } from "@testing-library/react";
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
it.each(families)("opens the retained %s weekly read link on its current registered reader", async (family) => {
  const identity = `mdf.market.tdx.${family}.daily.native`;
  location.hash = `ui=r5&view=assets&asset=mdf.market.tdx.${family}.weekly.native&asset_revision=r1`;
  const page = route();
  expect(page.invalid).toBe(false);
  expect(page.fields.get("asset")).toBe(identity);
  expect(page.fields.get("weekly_source")).toBe("native");
  const reader = [...RUNTIME_FAMILIES, ...READ_ONLY_RUNTIME_ASSET_READERS].find(
    (item) => item.asset.identity === page.fields.get("asset"),
  )!;
  const methods: string[] = [];
  const transport: Transport = async (_url, init) => {
    methods.push(init?.method ?? "GET");
    return Response.json({ reason: "fixture_offline" }, { status: 503 });
  };
  const Query = reader.Query;
  await act(async () => {
    render(
      <Query route={page} generation={0} navigate={vi.fn()} transport={transport} />,
    );
  });
  expect((screen.getByRole("combobox", { name: "周期" }) as HTMLSelectElement).value).toBe("1w");
  expect(methods.length).toBeGreaterThan(0);
  expect(methods.every((method) => method === "GET")).toBe(true);
});

it.each(families)("does not reinterpret a %s collection link as a daily write", (family) => {
  const identity = `mdf.market.tdx.${family}.weekly.native`;
  location.hash = `ui=r5&view=collection&asset=${identity}&asset_revision=r1&period=1w`;
  const page = route();
  expect(page.invalid).toBe(true);
  expect(page.fields.get("asset")).toBe(identity);
});

it("an explicit read period keeps the current source policy", () => {
  location.hash = "ui=r5&view=assets&asset=mdf.market.tdx.stock.daily.native&asset_revision=r1&period=1w";
  const page = route();
  expect(page.invalid).toBe(false);
  expect(page.fields.get("period")).toBe("1w");
  expect(page.fields.has("weekly_source")).toBe(false);
});
