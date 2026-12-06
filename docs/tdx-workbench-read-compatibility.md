# TDX workbench GET compatibility

Baseline: `4a88bedfb5f5193dc56e815825b1cf63a9d63040`.
Response reference: retained implementation at `2b51df4d`.
This slice adds thirteen GET operations and no mutation routes.

| Paths | Binding | Read facts |
| --- | --- | --- |
| `/api/r5/tdx/etf/{list,daily}/executions[/{identity}]` | `tdx_execution_read_session` | Canonical ETF publications at the exact definition key/revision |
| `/api/r5/tdx/index/daily/executions[/{identity}]` | Same canonical session | Each retained native replay segment, without merging its dates or identity |
| `/api/r5/tdx/index/roster/executions[/{identity}]` | Existing `index_roster_read_session` | Relational eligible snapshots, directory row count and distinct SDKs |
| `/api/r5/tdx/live-workbench/{kind}/jobs[/{identity}]` | `tdx_workbench_read_session` | Stored `live_jobs`, preserving kind, UUID, state, origin and historical request counts |
| `/api/r5/tdx/live-workbench/{kind}/{status,plan,strategy}` | Same archive session; optional explicit `WorkbenchReadBinding` | Archived strategy/execution facts and separately supplied current binding facts |

Historical lists and details accept an optional aware `as_of` instant. Omission
uses the snapshot's clock. Publication decision, usable and effective times all
participate in eligibility, including withdrawal and restoration. ETF availability
retains the original PUBLISH usable time after restoration. Each segment keeps
its original run and version identity. `provenance.mode=live` is excluded.
Index roster uses `index_eligible_snapshots`; it never loads old original content.
Definition revisions remain ordered as in the reference relational reader.

The ETF missing-reader list preserves the reference 200 `NOT_ASSEMBLED` envelope;
its detail returns 503. Missing index readers return 503. An assembled reader
returns the reference asset-specific 404 only when the original execution is
absent at the cutoff. Live job misses return 404 `job_not_found`; malformed UUIDs
return 400. Storage failures return classifications without raw driver messages.

Historical executions never populate `live_jobs`. A stored COMPLETE, RUNNING or
UNKNOWN state stays a stored execution fact; it does not establish worker
liveness. An archived strategy establishes `exists` and `configured_enabled`.
Without a current binding, effective `enabled`, `capability_enabled`,
`worker_online`, calendar and next schedule remain null. The GET adapter always
reports `write_eligible=false`, including when a separately verified worker is
online. No strategy row is seeded when absent. Weekly strategies retain the
reference `tdx_weekly_no_natural_strategy` rejection.

## Assembly and shared-file merge points

The independent registration entry is
`web.tdx_workbench_reads.register_workbench_reads`. It installs only GET routes
inside the enclosing FastAPI application's existing admission boundary. Host,
peer, Origin, forwarding-header and method checks remain the host's real checks.
No read-origin allowlist or write admission was expanded.

`create_timeseries_preview` has four appended optional keyword parameters:

```text
tdx_execution_read_session=None,
tdx_workbench_read_session=None,
tdx_execution_schema=None,
tdx_workbench_schema=None,
```

Its shared-file diff is limited to these parameters, one registration call after
`catalog_router`, and adding live-workbench/index-daily to the existing GET body
rejection prefixes. Existing ETF/fund and roster prefixes already cover those
historical paths. The registration call passes the runtime, both schemas, both
new sessions and the existing index roster session. Schema and explicit-session
arguments for the same capability are mutually exclusive.

The launcher adds only `--tdx-execution-schema` and `--tdx-workbench-schema`, and
passes them to those keywords. The new schemas have no default or implicit
fallback. These options alone do not construct `DailyRuntime` or a source.
Schema-based assembly reuses the host's existing checked profile and credential
connector, with its read-only session default. Each new session additionally
opens a REPEATABLE READ READ ONLY transaction. Registration and factory creation
perform no connection, DDL, directory creation, migration or worker startup.
The existing index roster session remains independently selected.

For a host with an already qualified local planner and current read facts, inject
an explicit `workbench_read_session(..., bindings=...)`. A
`WorkbenchReadBinding.plan(start, end)` callback must only read retained local
inputs; do not pass a provider acquisition method. An unbound planner returns
503 `tdx_live_plan_not_assembled`, even when jobs and strategy archives exist.
Absent capabilities never fall back to a different family or provider.

## Follow-up POST assembly dependencies

Reusable public components are `CanonicalKernel`, `PostgresLedger`, canonical
publication eligibility, `RelationalIndexCatalogReader`, and the existing
capability-specific query readers. The new read factories and registration can
be reused independently of any executor. `DailyJobs`, `DailyStrategy` and
`GoDailySource` describe the existing stock protocol; their constructors and
workers are not a replacement for ETF/index live-workbench bindings.

The reference live-workbench writer/planner remains outside this slice. A future
write assembly still needs explicit capability/package gates, the exact qualified
source/driver and endpoint, retained directory/version scope, calendar evidence,
a local planner, durable UUID idempotency and original-intent locking, publication
reconciliation for UNKNOWN outcomes, executor ownership and restart handling,
periodic scheduling, and separately admitted POST jobs/strategy routes. Neither
the archive nor a successful GET proves these dependencies exist. In particular,
do not import or construct the old `LiveWorkbench` to obtain read methods: its
constructor creates directories/tables and starts retention machinery.

## Offline verification boundary

`tests/test_tdx_workbench_reads.py` persists synthetic versions and publication
decisions through the real canonical kernel. It checks exact summaries, identity,
404 behavior, publication cutoffs, withdrawals/restores, missing binding/storage,
archived periodic facts, explicit local planner binding, read-only transactions
and the actual FastAPI host admission before a session opens. Network sockets,
psycopg connections, HTTP requests and subprocesses are forbidden in this suite;
factory tests additionally forbid thread startup and directory creation.
Relational SQL is checked through a synthetic reader/connection; this lane does
not execute it against a real database.

The restricted execution environment stalls both new and existing Starlette
TestClient tests while waiting for selector wakeups. Verification uses an
untracked temporary pytest launcher which caps each asyncio event loop's selector
waiting at 1 ms. Ordinary IPC selectors retain their original waiting semantics.
It changes no product code, socket permissions, dependencies or test assertions.
Ordinary test commands remain `uv run --offline --frozen pytest`
with the repository's deterministic marker selection.
Full-suite verification partitions the same collected deterministic modules into
four independent processes; no assets, assertions or selected cases are removed.

Final revalidated coverage is 13,157 passed, 57 skipped and four environment
failures out of 13,218 selected cases. The four failures are the existing
`test_tdx_bounds.py` process-supervision cases: this sandbox returns EPERM for
`PTRACE_TRACEME` before child execution. Ordinary pytest reproduces all four;
both that test file and `provider_lab/tdx_bounds.py` match the exact baseline.
Permissions and assertions were not changed. With polling restricted to asyncio,
all 652 selector-related regressions pass. The focused host/ETF/fund/GET suite
has 97 passing cases, including all 29 new GET tests.

Per-process XML, corrected-runner regressions, the OpenAPI additions, the full
lane patch and the exact shared-host patch are retained under ignored
`artifacts/tdx-workbench-read-compatibility/`.

Live browser acceptance, actual PostgreSQL grants/schema contents and upstream
business outcomes are unverified because this lane permits only offline
synthetic tests. Frontend matrices require locally installed web dependencies.
Calendar, board K-line and other weekly DTO changes belong to separate lanes.
