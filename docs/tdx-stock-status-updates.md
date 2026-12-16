# Local stock status publication

The product entry is `PgStore.publish_stock_status`. It takes a classified
exchange notice batch, not a URL, network client, roster replacement or
implicit live configuration. Use a private, trusted directory per database,
calendar and stream, with one controlling publisher. Keep the immutable
parent and input manifest for retries.

```python
from market_data_foundation.storage.tdx_stock_status_ingest import bind_stock_status

receipt = store.publish_stock_status(
    directory=stream_dir,
    raw=parent_bytes,
    expected_sha256=parent_digest,
    batch_id=source_batch_id,
    changes=events,
    sources=originals,
    sessions=ordered_session_dates,
)
with bind_stock_status(receipt["path"].read_bytes(), expected_sha256=receipt["sha256"]):
    # Existing weekly read or refresh calls in this context use the new
    # history. For old as_of values they select the corresponding prefix.
    result = read_weekly()
```

Use the nonempty add/correct/withdraw event format of
`historical.tdx_stock_status_updates.apply_status_batch`. Corrections and
withdrawals must reference the active event. Supply original bytes keyed by
the declared evidence paths, and the complete ordered trading dates for the
audited horizon. Paths are labels, never opened. Verified source blobs are
retained by digest. The new history also retains the parent and source
metadata. Received time, effective day, evidence publication and weekly
commit are distinct. The database transaction clock at acceptance is the
evidence version time and source cutoff; it is **not** a weekly commit time.

Only existing, provably comparable default weekly projections are repaired.
The same-roster selection compares actual trading sessions and native
activity for changed instruments. A changed raw endpoint is not a rebuild
list. Unproven origins, missing affected generations or blocked eligibility
comparisons require investigation, not forced publication. Unpublished weeks
are **not** backfilled. Scheduled changes, cross-roster migration, source
classification and deployment are not handled by this entry.

Each affected week commits independently through the existing builder. If
interrupted, use the same arguments, including the original parent, in the
same directory. The pending journal freezes the cutoff and planned version
IDs. A committed but unanswered version is rechecked and sealed under its
original ID; an absent one is resumed. A different batch cannot advance a
pending stream. The journal is not a database visibility lock or rollback:
a week can already have committed while another is pending. The returned
`weeks` receipts include their own commit times. Advance to the returned
file and digest together only on completion, and only for the current head;
an older batch replay can return a historical receipt. Context binding does
not change global file settings, scheduler configuration or another service.

In the private stream, each original and history file is staged and verified
before a no-replace link publishes its content ID. The filesystem must support
hard links within that directory. Retry an interrupted write with the original
arguments. Existing conflicting files, including partial files left by an
older writer, are preserved and rejected. Replaying a completed batch checks
its retained history and original bytes (including extras) back to the start
of this local stream. Missing or damaged evidence is not repaired by replay.
