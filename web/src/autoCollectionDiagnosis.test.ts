import { expect, it } from "vitest";
import {
  autoCollectionDiagnosis,
  type DiagnosisEntry,
} from "./autoCollectionDiagnosis";
const now = Date.parse("2026-11-04T18:50:00Z");
function entry(targets: Record<string, unknown>[] = []): DiagnosisEntry {
  return {
    data: {
      exists: true,
      enabled: true,
      history_start: "1992-01",
      worker: { state: "idle", last_heartbeat_at: null },
      next_due: null,
      next_release_at: "2026-11-17T13:30:00Z",
      policy: {},
      control: {
        registered: true,
        online: true,
        service_state: "active",
        process_id: 123,
        reason: "worker_online",
        worker: { state: "idle", last_heartbeat_at: null },
      },
      schedule: {
        calendar_status: "fresh",
        targets: [
          {
            reference_month: "2026-10",
            release_at: "2026-11-17T13:30:00Z",
            target: { state: "pending" },
          },
          ...targets,
        ],
      },
    },
    saving: false,
    uncertain: false,
    resource: { stale: false },
  };
}
const cpiCalendarNow = Date.parse("2026-12-12T16:24:00Z");
const cpiCalendarRelease = "2027-01-13T13:30:00Z";
function cpiCalendarEntry(
  targetChanges: Record<string, unknown> = {},
  otherTargets: Record<string, unknown>[] = [],
): DiagnosisEntry {
  const v = entry();
  v.data!.next_release_at = null;
  v.data!.schedule = {
    calendar_status: "fresh",
    calendar: {
      format: "ics",
      refresh_mode: "primary",
      cache_valid_until: "2026-12-13T12:53:06Z",
    },
    targets: [
      {
        reference_month: "2026-12",
        release_at: cpiCalendarRelease,
        calendar_validation: "calendar_primary_not_covered",
        fallback_validation: "awaiting_primary_coverage",
        calendar_execution_blocked: true,
        absent_from_latest_calendar: true,
        state: "pending",
        attempts: 0,
        auto: { state: "pending", actual_http: 0 },
        target: { state: "pending", attempts: 0 },
        history: { state: "blocked", attempts: 0 },
        reference_month_evidence: {
          source: "https://www.bls.gov/schedule/news_release/cpi.htm",
          reference_month: "2026-12",
          release_at: cpiCalendarRelease,
        },
        ...targetChanges,
      },
      ...otherTargets,
    ],
  };
  return v;
}

it("shows the future CPI webpage time pending primary confirmation while preserving the calendar block", () => {
  const d = autoCollectionDiagnosis(cpiCalendarEntry(), cpiCalendarNow);
  expect(d.state).toBe("待日历核实");
  expect(d.summary).toContain("2026-12网页排期");
  expect(d.summary).toContain("2027-01-13 21:30:00");
  expect(d.summary).toContain("该期暂不可执行");
  expect(d.issues[0]).toMatchObject({
    kind: "blocked",
    period: "2026-12",
    code: "calendar_primary_not_covered",
  });
  expect(d.listReason).toBe(d.issues[0].summary);
});

it.each([
  { calendar_validation: "calendar_fallback_conflict" },
  { calendar_cancelled_after_completion: true },
  { target: { state: "pending", attempts: 1 } },
  { reference_month_evidence: { reference_month: "2026-11" } },
])(
  "keeps a CPI blocker actionable when the confirmation evidence diverges: %j",
  (target) => {
    const d = autoCollectionDiagnosis(cpiCalendarEntry(target), cpiCalendarNow);
    expect(d.state).toBe("需处理");
    expect(d.issues[0].kind).toBe("blocked");
  },
);

it("keeps overdue or expired CPI calendar blockers actionable", () => {
  const v = cpiCalendarEntry();
  const calendar = v.data!.schedule!.calendar!;
  expect(
    autoCollectionDiagnosis(v, Date.parse(String(calendar.cache_valid_until)))
      .state,
  ).toBe("需处理");
  calendar.cache_valid_until = "2027-01-14T12:53:06Z";
  expect(autoCollectionDiagnosis(v, Date.parse(cpiCalendarRelease)).state).toBe(
    "需处理",
  );
  v.data!.schedule!.calendar_status = "expired";
  expect(autoCollectionDiagnosis(v, cpiCalendarNow).listReason).toContain(
    "当前官方日历已过期",
  );
});

it("distinguishes an older CPI failure from a current calendar confirmation", () => {
  const d = autoCollectionDiagnosis(
    cpiCalendarEntry({}, [
      {
        reference_month: "2026-11",
        release_at: "2026-12-10T13:30:00Z",
        target: { state: "failed", attempts: 1 },
      },
    ]),
    cpiCalendarNow,
  );
  expect(d.state).toBe("待日历核实；历史需处理");
  expect(d.issues[1]).toMatchObject({
    period: "2026-11",
    historical: true,
    kind: "failed",
  });
});

it("prioritizes a concurrent explicit CPI calendar conflict", () => {
  const d = autoCollectionDiagnosis(
    cpiCalendarEntry({}, [
      {
        reference_month: "2027-01",
        release_at: "2027-02-11T13:30:00Z",
        calendar_execution_blocked: true,
        calendar_validation: "calendar_fallback_conflict",
      },
    ]),
    cpiCalendarNow,
  );
  expect(d.state).toBe("需处理");
  expect(d.listReason).toContain("2027-01官方日历阻塞");
  expect(d.issues[1].code).toBe("calendar_primary_not_covered");
});

it("keeps the real retail far TBA isolated from current release and does not use manual success as a diagnosis", () => {
  const v = entry([
    {
      reference_month: "2027-12",
      release_at: null,
      publication_status: "TBA",
      calendar_execution_blocked: true,
      calendar_validation: "calendar_fallback_not_covered",
      target: { state: "pending", attempts: 0 },
      history: { state: "blocked", attempts: 0 },
    },
  ]);
  v.data!.last_result = { state: "complete", origin: "manual" };
  const d = autoCollectionDiagnosis(v, now);
  expect(d.state).toBe("待发布");
  expect(d.summary).toContain("2026-10");
  expect(d.summary).toContain("2026-11-17 21:30:00");
  expect(d.issues).toHaveLength(0);
  expect(d.advisories[0].period).toBe("2027-12");
  expect(d.advisories[0].impact).toContain("不影响2026-10");
});
it.each([
  { reference_month: "2026-10", release_at: null, publication_status: "TBA" },
  {
    reference_month: "2027-12",
    release_at: "2027-12-15T13:30:00Z",
    publication_status: "scheduled",
  },
  {
    reference_month: "2027-12",
    release_at: null,
    publication_status: "TBA",
    target: { attempts: 1, state: "pending" },
  },
])(
  "does not downgrade current, known conflicting, or attempted blocked periods: %j",
  (target) => {
    const d = autoCollectionDiagnosis(
      entry([
        {
          ...target,
          calendar_execution_blocked: true,
          calendar_validation: "calendar_conflict",
        },
      ]),
      now,
    );
    expect(d.state).toBe("需处理");
    expect(d.issues[0].reason).toContain("冲突");
    expect(d.issues[0].targetKey).toBeTruthy();
    expect(d.advisories).toHaveLength(0);
  },
);
it("retains a historical failure separately from a healthy upcoming plan and successful unrelated receipt", () => {
  const v = entry([
    {
      reference_month: "2026-08",
      release_at: "2026-09-15T12:30:00Z",
      target: { state: "failed", classification: "provider_http_403" },
    },
  ]);
  v.data!.last_result = { state: "complete", origin: "manual" };
  const d = autoCollectionDiagnosis(v, now);
  expect(d.state).toBe("待发布；历史需处理");
  expect(d.issues[0].summary).toContain("2026-08");
  expect(d.issues[0].reason).toContain("HTTP403");
  expect(d.issues[0].impact).toContain("不以其他期次或手动成功");
});
it.each([
  ["outcome_unknown", null, "待核实", "回执"],
  ["failed", "2026-11-05T01:00:00Z", "重试中", "09:00:00"],
  ["failed", null, "需处理", "失败分类"],
])(
  "explains %s with period, impact and next step",
  (state, retry, stateText, next) => {
    const v = entry([
      {
        reference_month: "2026-11",
        release_at: "2026-11-04T18:00:00Z",
        target: {
          state,
          next_attempt_at: retry,
          classification: state === "failed" ? "provider_http_429" : undefined,
        },
      },
    ]);
    const d = autoCollectionDiagnosis(v, now);
    expect(d.state).toBe(stateText);
    expect(d.issues[0].period).toBe("2026-11");
    expect(d.issues[0].impact).toBeTruthy();
    expect(d.issues[0].next).toContain(next!);
    expect(d.listReason).toBe(d.issues[0].summary);
  },
);
it("keeps service/source/plan failures distinct without invented repair actions", () => {
  const v = entry();
  v.data!.control!.online = false;
  v.data!.control!.reason = "worker_heartbeat_stale";
  expect(autoCollectionDiagnosis(v, now).issues[0].reason).toContain("心跳");
  v.data!.control = null;
  expect(autoCollectionDiagnosis(v, now).issues[0].next).toContain(
    "不重复启动",
  );
  v.data!.control = {
    registered: true,
    online: true,
    reason: "worker_online",
    service_state: "active",
    process_id: 1,
    worker: { state: "idle", last_heartbeat_at: null },
  };
  v.data!.schedule = null;
  expect(autoCollectionDiagnosis(v, now).issues[0].reason).toContain(
    "计划读取",
  );
});

it("does not hide an unresolved historical failure when automatic collection is paused", () => {
  const v = entry([
    {
      reference_month: "2026-08",
      release_at: "2026-09-16T12:30:00Z",
      target: { state: "failed", classification: "provider_http_403" },
    },
  ]);
  v.data!.enabled = false;
  const d = autoCollectionDiagnosis(v, now);
  expect(d.state).toBe("已暂停");
  expect(d.issues[0].period).toBe("2026-08");
});

it.each([
  [{ calendar_validation: "calendar_fallback_conflict" }, "备用日历与已保留"],
  [
    {
      status: "cancelled",
      calendar_validation: "calendar_fallback_not_covered",
    },
    "移除",
  ],
  [{ calendar_validation: "calendar_conflict" }, "冲突"],
  [
    {
      calendar_validation: "calendar_fallback_not_covered",
      state: "calendar_removed",
    },
    "移除",
  ],
  [
    {
      calendar_validation: "calendar_fallback_not_covered",
      cancellation_evidence: { source: "official" },
    },
    "移除",
  ],
  [
    {
      calendar_validation: "calendar_fallback_not_covered",
      calendar_cancelled_after_completion: true,
    },
    "完成后",
  ],
  [
    {
      calendar_validation: "calendar_fallback_not_covered",
      calendar_changed_after_completion: true,
    },
    "完成后",
  ],
  [{ calendar_validation: "calendar_moved_after_execution" }, "已有执行记录"],
  [
    { calendar_validation: "gdp_calendar_moved_after_execution" },
    "已有执行记录",
  ],
  [
    {
      publication_status: "cancelled",
      calendar_validation: "calendar_fallback_not_covered",
    },
    "移除",
  ],
] as const)(
  "explicit calendar problem outranks unchanged TBA/null/no-attempt placeholder: %j",
  (problem, reason) => {
    const d = autoCollectionDiagnosis(
      entry([
        {
          reference_month: "2027-12",
          publication_status: "TBA",
          release_at: null,
          calendar_execution_blocked: true,
          target: { state: "pending", attempts: 0 },
          history: { state: "blocked", attempts: 0 },
          ...problem,
        },
      ]),
      now,
    );
    expect(d.state).toBe("需处理");
    expect(d.advisories).toHaveLength(0);
    expect(d.issues[0].period).toBe("2027-12");
    expect(d.issues[0].reason).toContain(reason);
    expect(d.issues[0].impact).toContain("不影响2026-10");
    expect(d.issues[0].next).toContain("不自动重放");
    expect(d.summary).toContain("2026-11-17 21:30:00");
  },
);

it("shows the stopped employment October target even with an online worker and a December next release", () => {
  const v = entry([]);
  v.data!.schedule!.targets = [
    {
      reference_month: "2026-10",
      release_at: "2026-11-06T13:30:00Z",
      target_available: false,
      target: {
        state: "awaiting_provider",
        attempts: 1,
        next_attempt_at: null,
        classification: "schedule_actual_http_unknown",
      },
      auto: {
        state: "stopped",
        actual_http: 1,
        reserved_http: 1,
        next_attempt_at: null,
        classification: "schedule_actual_http_unknown",
      },
      history: { state: "blocked", attempts: 0 },
    },
    {
      reference_month: "2026-11",
      release_at: "2026-12-04T13:30:00Z",
      target: { state: "pending" },
    },
  ];
  const d = autoCollectionDiagnosis(v, Date.parse("2026-11-10T06:00:00Z"));
  expect(d.state).toContain("待核实");
  expect(d.state).not.toContain("重试中");
  expect(d.listReason).toContain("2026-10");
  expect(d.listReason).toContain("自动重试已停止");
  expect(d.issues).toHaveLength(1);
  expect(d.issues[0].next).toContain("未知预留不释放");
});

it("does not mistake an explicit verified recovery for the original stopped automatic success", () => {
  const v = entry([]);
  v.data!.schedule!.targets = [
    {
      reference_month: "2026-09",
      release_at: "2026-10-02T13:30:00Z",
      target_available: true,
      target: { state: "complete", recovered_by_job: "new-job" },
      auto: {
        state: "stopped",
        actual_http: 1,
        reserved_http: 1,
        classification: "schedule_actual_http_unknown",
      },
      recovery: {
        state: "confirmed",
        kind: "operator_job_not_natural_capture",
        job_id: "new-job",
      },
      history: { state: "blocked", attempts: 0 },
    },
    {
      reference_month: "2026-10",
      release_at: "2026-11-17T13:30:00Z",
      target: { state: "pending" },
    },
  ];
  const d = autoCollectionDiagnosis(v, now);
  expect(d.state).toBe("待发布");
  expect(d.issues).toEqual([]);
});

it.each(["unknown", "outcome_unknown"])(
  "does not invent a stopped retry for a generic %s receipt",
  (state) => {
    const v = entry([
      {
        reference_month: "2026-11",
        release_at: "2026-11-04T18:00:00Z",
        target: { state },
      },
    ]);
    const d = autoCollectionDiagnosis(v, now);
    expect(d.state).toBe("待核实");
    expect(d.issues[0].next).toContain("原回执");
    expect(d.issues[0].next).toContain("不要重复提交");
    expect(d.issues[0].next).not.toContain("自动重试已停止");
  },
);

it.each([
  "cpi_timeseries_storage_outcome_unknown",
  "schedule_release_window_expired",
])(
  "explains a stopped %s without pretending another retry is scheduled",
  (code) => {
    const v = entry([
      {
        reference_month: "2026-09",
        release_at: "2026-10-01T13:30:00Z",
        target: {
          state: "awaiting_provider",
          attempts: 1,
          classification: code,
        },
        auto: { state: "stopped", classification: code },
        history: { state: "blocked", attempts: 0 },
      },
    ]);
    const d = autoCollectionDiagnosis(v, now);
    expect(d.state).not.toContain("重试中");
    expect(d.listReason).toContain("2026-09");
    expect(d.issues[0].reason).toContain("停止");
  },
);

it("keeps Claims rolling budget and the actual material timeout as distinct current causes", () => {
  const value = entry([
    {
      key: "dol-claims-week-2026-11-12",
      event_id: "dol-claims-2026-11-12",
      release_at: "2026-11-12T13:30:00Z",
      target: {
        state: "awaiting_provider",
        classification: "claims_material_unconfirmed",
        budget_blocked_until: "2026-11-13T13:30:00Z",
        next_attempt_at: "2026-11-13T13:30:00Z",
        result: {
          material: { status: "unavailable", classification: "claims_timeout" },
          readback: { verified: true, actuals_verified: false },
        },
      },
    },
  ]);
  const diagnosis = autoCollectionDiagnosis(
    value,
    Date.parse("2026-11-13T00:00:00Z"),
  );
  const issue = diagnosis.issues.find(
    (i) => i.code === "claims_rolling_http_budget",
  );
  expect(issue?.reason).toContain("官方报告获取超时");
  expect(issue?.next).toContain("2026-11-13");
  expect(issue?.kind).toBe("retry");
});

it("keeps an older Claims readback gap visible when a later report is verified", () => {
  const failedReport = {
    event_id: "dol-claims-2026-12-03",
    release_at: "2026-12-03T13:30:00Z",
    target: {
      state: "pending_exhausted",
      attempts: 8,
      result: {
        material: { actual_weeks: { ICSA: "2026-11-28" } },
        readback: { actuals_verified: false },
      },
    },
    history: { state: "pending" },
  };
  const actualWeeks = {
    ICSA: "2026-12-05",
    ICNSA: "2026-12-05",
    IC4WSA: "2026-12-05",
    CCSA: "2026-11-28",
    CCNSA: "2026-11-28",
    CC4WSA: "2026-11-28",
  };
  const verifiedReport = {
    event_id: "dol-claims-2026-12-10",
    release_at: "2026-12-10T13:30:00Z",
    target: {
      state: "complete",
      result: {
        material: {
          event_id: "dol-claims-2026-12-10",
          status: "available",
          readback_verified: true,
          actual_weeks: actualWeeks,
        },
        readback: {
          as_of_basis: "available",
          verified: true,
          actuals_verified: true,
          actual_weeks: actualWeeks,
        },
      },
    },
  };
  const upcoming = {
    event_id: "dol-claims-2026-12-17",
    release_at: "2026-12-17T13:30:00Z",
    target: { state: "pending" },
  };
  const at = Date.parse("2026-12-12T15:19:00Z");
  const input = entry();
  const schedule = input.data!.schedule!;
  schedule.targets = [failedReport, verifiedReport, upcoming];
  const diagnosis = autoCollectionDiagnosis(input, at);
  expect(diagnosis.state).toBe("待发布；历史需处理");
  expect(diagnosis.issues).toHaveLength(1);
  expect(diagnosis.issues[0]).toMatchObject({
    code: "claims_current_actuals_missing",
    kind: "failed",
    historical: true,
  });
  expect(diagnosis.listReason).toContain("历史事项：发布 2026-12-03");
  expect(failedReport.target.state).toBe("pending_exhausted");
  expect(failedReport.target.result.readback.actuals_verified).toBe(false);

  schedule.targets = [failedReport, upcoming];
  expect(autoCollectionDiagnosis(input, at).state).toBe("需处理");
  schedule.targets = [
    failedReport,
    { ...verifiedReport, event_id: "dol-claims-2026-12-11" },
    upcoming,
  ];
  expect(autoCollectionDiagnosis(input, at).state).toBe("需处理");
  schedule.targets = [
    verifiedReport,
    { ...failedReport, release_at: "2026-12-11T13:30:00Z" },
    upcoming,
  ];
  const latestFailure = autoCollectionDiagnosis(input, at);
  expect(latestFailure.state).toBe("需处理");
  expect(latestFailure.issues[0].historical).toBe(false);
});
