// @vitest-environment node
import { afterEach, expect, it } from "vitest";
import { asgi, closeBridges } from "./workflowTestBridge";

const fixture = "workflow_test_bridge_fixture.py";

afterEach(closeBridges);

it("rejects pending exchanges when a partial response is discarded at teardown", async () => {
  const bridge = asgi("teardown", fixture);
  const ready = bridge.exchange({});
  const stopped = expect(bridge.exchange({})).rejects.toThrow(
    "ASGI fixture closed",
  );
  await expect(ready).resolves.toEqual({ ready: true });

  closeBridges();

  await stopped;
  await expect(bridge.exchange({})).rejects.toThrow("ASGI fixture closed");
});

it("rejects a truncated fixture response during a normal exchange", async () => {
  const bridge = asgi("truncated", fixture);
  await expect(bridge.exchange({})).rejects.toThrow(
    "ASGI fixture returned invalid JSON",
  );
});

it("delivers a complete response before a fixture naturally exits", async () => {
  const bridge = asgi("complete", fixture);
  await expect(bridge.exchange({})).resolves.toEqual({ ready: true });
});
