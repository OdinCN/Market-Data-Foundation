# ETF / index publication integration candidate

This candidate builds on the existing public readers. Ordinary host assembly
remains read only. It installs no services, enables no strategy, and makes no
provider requests.

## ETF directory

`SealedEtfDirectory(directory, expected_sha256=...)` replays an explicitly pinned
SSE/SZSE/TDX seal. It checks the input digest, proof digest, request identity,
original request count, three providers, normalized UTF-8 digest and existing
directory validation. The digest must come from the reviewed transaction. This
reuses the seal's original scope and observation clocks; it does not refresh or
expand its source or classification qualification.

Jobs pin the seal digest and source request in their adopted scope. Replay returns
zero new provider requests and separately retains `source_provider_requests` in
provenance. A new receipt for unchanged business content reuses the existing
version. A classification or member change follows the existing one-version
publication path.

`postgres_etf_writer(...)` is an explicit context manager for the isolated writer.
It acquires both the legacy namespace lock and the earlier witness lock before
touching a journal. The caller supplies the already provisioned ledger, journal,
calendar and source. Closing drains the worker before releasing ownership. A lost
ownership connection fences submissions and execution. An operation lock on the
actual ledger connection prevents overlap with a successor; a staged job whose
owner is lost stays under its original UUID for explicit recovery. The existing same-origin
operator POST and original UUID readback contracts are retained.

With explicit `journal_mode="postgres"`, the writer uses the pre-provisioned
`live_jobs`, `live_heads` and `live_strategies` in that same ledger namespace.
It never copies old UUIDs into a second file journal. Original terminal jobs are
immutable, unchanged content leaves the old head untouched, and a new publication
updates only the ETF head with its terminal receipt in one transaction. A crash
after canonical COMMIT resumes the staged original UUID and reconciles that
occurrence before finishing the existing PG journal row. Other families' rows and
old strategy payloads are preserved. The factory's periodic gate stays closed
even when an imported strategy has `enabled=true`.

For a ledger containing the earlier live-workbench immutable records, the caller
may pass `retained_contract=(source, definition, binding)`. Only the exact reviewed
legacy source/definition/binding shape already present in that ledger is accepted.
An arbitrary same-key definition is rejected before writes. The default path
retains strict identity conflicts. No old contract, publication or content is
rewritten.

## ETF and index daily lifecycle

`DailyPublicationTracker` is an optional `PostgresLedger(..., daily_tracker=...)`
hook. Its exact definition keys are:

| Family | Canonical daily definition |
| --- | --- |
| ETF | `mdf.market.tdx.etf.daily.native@r1` |
| Index | `mdf.market.tdx.index.daily.native@r1` |

Install its table explicitly with `storage.tdx_daily_publication_change.install` in
the isolated ledger before binding the hook. PostgreSQL commit timestamp tracking
must already be enabled. The hook never changes PostgreSQL configuration.

An event is written in the authoritative publication transaction. After COMMIT,
an independent transaction seals PostgreSQL's actual commit timestamp. A failure
before COMMIT rolls back both the decision and event; an uncertain COMMIT or seal
is reconciled using the original occurrence. Retrying an already registered
occurrence creates no event. An old unregistered occurrence is rejected rather
than assigned a new historical commit clock.

Existing writers publish corrections as new immutable daily versions. Each
publish, withdraw and restore receives its own event, including multiple decisions
on one version. Directory and weekly publications are excluded. `snapshot`
includes only events whose commit, usable and effective times have passed the
requested cutoff. Unknown commit evidence blocks a token. The token covers the
event identities and content digests, so same-version withdrawal/restoration
invalidates a downstream computation without changing its original bytes.

## Binding limits and the next weekly integration

The token reports `status=incremental_only, complete=false`. It is not proof that
all historical decisions were imported, that every writer is fenced, or that a
native reader projection has caught up. It does not enable a default weekly table
read. No formal runtime writer is bound by this change.

The deployed private ETF projection and index ingestion code are separate from
the public main tree. Before a runtime switch, the reviewed release must:

1. Preserve the existing ledger, original journal and historical contract graph;
   explicitly transfer ETF ownership from the shared live-workbench writer. The
   isolated namespace guard is not authorization to write a production namespace.
2. Bind the hook on every ETF/index daily canonical publication path, including
   correction, withdrawal, restoration and recovery. Seal or otherwise qualify
   the pre-hook historical baseline without backdating old events.
3. Couple the ETF native projection's publication trigger and index
   `index_kline_ingest.reconcile` checkpoint to the corresponding commit evidence.
   Index coverage/read-through paths that bypass these exact daily definitions
   need their own reviewed hooks or must remain outside the default weekly read.
4. Give the weekly builder a consistent daily snapshot, its exact change token,
   projection readiness, calendar cutoff and commit clock. Publish only if the
   token still matches after building; retain old derived versions for `as_of`.

Official catalog coverage is independent of daily publication. Exchange location,
code prefixes, provider catalog membership and an HTTP 200 do not establish an
index's compiler, full official coverage, or native K-line eligibility. Incomplete
BSE evidence must remain an explicit coverage gap while existing reads continue.

Deterministic tests use synthetic seals and memory fixtures. Private PostgreSQL
and retained real receipts are verified outside Git in the named transaction;
GitHub CI does not require a private LAN service or those runtime artifacts.
## Retained shared-host binding

`shared_etf_writer` delegates ETF list execution within the existing namespace
owner's worker. It verifies the caller's already-held PostgreSQL advisory lock,
namespace ownership, exact immutable contract and pre-existing PG journal. It
does not acquire the shared owner lock, start a second worker, copy old jobs, or
change scheduling and submission interfaces. Losing ownership fences ledger
access and the final publication check. Dedicated namespaces retain their
existing requirements; an arbitrary shared schema is still rejected.

`bind_retained_projection(..., enabled=True)` requires the installed ETF daily
projection trigger and PostgreSQL commit tracking. Installation holds the
canonical publications lock. It registers every subsequent ETF daily canonical
decision in that same transaction, including corrections, withdrawals and
restores. `DailyPublicationTracker` verifies the trigger's exact event and seals
the physical commit clock after COMMIT. Read eligibility uses the maximum of
commit, usable and effective times; missing commit evidence stays invisible.
Existing legacy decisions, bars, immutable objects and their historical times
are preserved without backfill. The binding is additive and the prior host can
still publish through its original interface while the database trigger records
new ETF events.

A host may explicitly choose `DailyPublicationTracker(families=("etf",))` to
leave index writers unchanged. This ETF binding says nothing about the separate
index `Store.publish` projection boundary or complete historical coverage.
Tokens remain incremental and default weekly materialization stays disabled.
