import {
  useEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import type { Transport } from "./api";
import { formatBeijingTime } from "./beijingTime";
import { requestCpiJson } from "./cpiTimeSeriesApi";
import type { FamilyProps } from "./RuntimeFamily";
import { StrategySwitch } from "./StrategySwitch";

type StrategyIntent = { enabled: boolean; writable: boolean };
type Mutation = {
  controller: AbortController;
  requested: boolean;
  observation?: StrategyIntent | null;
};

// Daily prices and the stock roster share an endpoint and a mutation lock.
export class PeriodicStrategyControls {
  private mutations = new Map<string, Mutation>();
  private observers = new Set<() => void>();

  readonly subscribe = (notify: () => void) => {
    this.observers.add(notify);
    return () => {
      this.observers.delete(notify);
    };
  };

  get(path: string) {
    return this.mutations.get(path);
  }

  private set(path: string, mutation: Mutation) {
    this.mutations.set(path, mutation);
    this.observers.forEach((notify) => notify());
  }

  start(path: string, requested: boolean) {
    const existing = this.get(path);
    if (existing && existing.observation === undefined) return null;
    const controller = new AbortController();
    this.set(path, { controller, requested });
    return controller;
  }

  finish(
    path: string,
    controller: AbortController,
    observation: StrategyIntent | null,
  ) {
    const active = this.get(path);
    if (active?.controller === controller && !controller.signal.aborted)
      this.set(path, { ...active, observation });
  }

  dispose() {
    this.mutations.forEach(({ controller }) => controller.abort());
    this.mutations.clear();
  }
}

export function TdxPeriodicStrategyControl({
  title,
  path,
  policy,
  intent,
  props,
  observe,
  refresh,
  children,
}: {
  title: string;
  path: string;
  policy: unknown;
  intent: StrategyIntent;
  props: FamilyProps;
  observe: (
    transport: Transport,
    signal: AbortSignal,
  ) => Promise<StrategyIntent>;
  refresh: () => void;
  children?: (configured: boolean | null) => ReactNode;
}) {
  const { transport, generation, stale, strategyControls } = props;
  const local = useMemo(
    () => new PeriodicStrategyControls(),
    [transport, generation, path],
  );
  useEffect(() => () => local.dispose(), [local]);
  const scope = strategyControls ?? local;
  const mutation = useSyncExternalStore(scope.subscribe, () => scope.get(path));
  const basis = useRef<{ mutation?: Mutation; policy: unknown }>({ policy });
  if (basis.current.mutation !== mutation) basis.current = { mutation, policy };

  const saving = !!mutation && mutation.observation === undefined;
  const current = basis.current.policy === policy ? mutation : undefined;
  const uncertain = current?.observation === null;
  const facts = current?.observation ?? intent;
  const writable = facts.writable && !stale;

  async function toggle() {
    if (!writable || saving || uncertain) return;
    const requested = !facts.enabled;
    const action = scope.start(path, requested);
    if (!action) return;
    await requestCpiJson<unknown>(
      transport,
      path,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: requested }),
        signal: action.signal,
      },
      60000,
    ).catch(() => {});
    if (action.signal.aborted) return;
    const actual = await observe(transport, action.signal).catch(() => null);
    if (action.signal.aborted) return;
    scope.finish(path, action, actual);
    refresh();
  }

  return (
    <>
      <span className="auto-control-line">
        <span className="small">自动采集</span>
        <StrategySwitch
          asset={title}
          enabled={uncertain ? null : facts.enabled}
          saving={saving}
          uncertain={uncertain}
          disabled={!writable || saving || uncertain}
          onToggle={() => void toggle()}
        />
      </span>
      {children?.(uncertain ? null : facts.enabled)}
      {uncertain ? (
        <span className="strategy-control-note" role="status">
          保存结果待核实。{" "}
          <button
            type="button"
            onClick={(event) => {
              event.stopPropagation();
              refresh();
            }}
          >
            核实策略
          </button>
        </span>
      ) : stale ? (
        <span className="strategy-control-note">策略暂未读到最新状态。</span>
      ) : !facts.writable ? (
        <span className="strategy-control-note">当前策略开关未核实可写。</span>
      ) : mutation?.observation &&
        mutation.requested !== mutation.observation.enabled &&
        facts.enabled === mutation.observation.enabled ? (
        <span className="strategy-control-note" role="status">
          独立回读显示策略状态未变更，可重新操作。
        </span>
      ) : null}
    </>
  );
}

export function liveTdxStrategyIntent(policy: {
  configured_enabled: boolean;
  write_eligible?: boolean;
  capability_enabled?: boolean;
}): StrategyIntent {
  return {
    enabled: policy.configured_enabled,
    writable:
      policy.write_eligible === true &&
      (policy.configured_enabled || policy.capability_enabled === true),
  };
}

export function TdxPeriodicData({
  period,
  lastSuccess,
}: {
  period?: string | null;
  lastSuccess?: string | null;
}) {
  return (
    <span className="strategy-data">
      <span>
        最近成功采集（北京时间）：
        <br />
        {formatBeijingTime(lastSuccess, "尚未核实").replace(" 北京时间", "")}
      </span>
      <span>最新数据期：{period ?? "待核实"}</span>
    </span>
  );
}

export function TdxPeriodicRunState({
  configured,
  effective,
  workerOnline,
  nextAt,
  calendarState,
}: {
  configured: boolean | null;
  effective: boolean | null;
  workerOnline?: boolean | null;
  nextAt?: string | null;
  calendarState?: string | null;
}) {
  const worker =
    workerOnline == null ? "待核实" : workerOnline ? "在线" : "离线";
  const waiting =
    configured === null
      ? "策略待核实"
      : !configured
        ? "已暂停"
        : effective === false
          ? "策略未生效"
          : effective === null
            ? "策略待核实"
            : calendarState === "CLOSED" && workerOnline
              ? "休市，等待交易日"
              : null;
  return (
    <>
      <span className="auto-state">
        运行情况：{waiting && `${waiting} · `}执行器{worker}
      </span>
      {configured && effective === true && workerOnline === true && (
        <span>下次计划：{formatBeijingTime(nextAt, "尚未核实")}</span>
      )}
    </>
  );
}
