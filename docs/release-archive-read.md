# Read-only archive binding for the internal release

The normal release does not require a database. Without `archive-read.json` it
continues to serve the read-only shell and leaves unconfigured readers unbound.
An explicit bad binding refuses startup. The binding adds no write routes,
upstream connection, credential fallback, worker or scheduled job.

Place the following in the release's independent configuration root. Values
below are examples, not recognized production identities or real OIDs:

```json
{
  "version": 1,
  "database": "archive_test",
  "database_oid": 16408,
  "role": "archive_reader",
  "schema": "mdf_p3_canonical_kernel_r1_archive",
  "schema_oid": 16412,
  "schema_owner": "archive_preparer",
  "port": 56201,
  "jobs": "stock-jobs",
  "index_daily": "receipt/raw-batch.json",
  "official_series": null
}
```

Only the canonical state root's `pg-socket` directory is used. The service
must run as a non-root user. Its PostgreSQL login must not own the schema or
database, inherit other roles, have administrative privileges, create a schema,
use temporary objects, or write regular relations, columns or sequences. The
bound role must have schema usage and SELECT on the actual archive's
`live_jobs` table. Actual OIDs and owner are checked at startup and for each
new session. Database preparation is a separate operation and is never done
by this binding. An index historical-execution read additionally needs the
existing canonical publication tables; a job journal is not a publication.

Use the existing `retained-artifacts.json` and digest-bound manifest. Paths
in this profile are member names below the state root's `artifacts`; original
absolute references are never opened. Keep independent histories with the same
job ID in separate roots. The original stock job detail GET (including summary
and paged steps) expands the pinned header and checkpoint members without
creating a store or executor. Archived in-progress jobs cannot establish the
old executor's current liveness or grant a resume.

The existing live-workbench status for `index-daily` reports a checksum,
total receipt count and up to 100 verified receipt values and clocks.
A clock reconstructed during offline replay is not the original receipt time.
The existing `index-list` status can describe a pinned official-series file
when explicitly bound, or an independent historical workbench state if
`workbench_state` names `manifest`, `state` and `coverage` JSON members in one
directory. No driver, previous root or schema named inside that evidence is
used for a connection. Pass null for unbound index material. Actual job
records come from the pinned database, not the optional status metadata.
These bindings do not migrate jobs or authorize production installation.
