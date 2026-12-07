ALTER TABLE mdf_tdx_daily.p0_batch_publications
    ADD COLUMN IF NOT EXISTS commit_evidence_key text;

-- Only unmarked batches have a legacy fallback. For a new publication, the
-- shared function returns its physical COMMIT clock whether the reliable PG
-- metadata is still in use or already sealed. A NULL clock cannot pass a cutoff.
CREATE OR REPLACE VIEW mdf_tdx_daily.p0_visible_batch_publications AS
SELECT p.source, p.batch_id,
       CASE WHEN p.commit_evidence_key IS NULL THEN p.available_at
            ELSE mdf_tdx_daily.kline_visible_at(
                'stock-p0-daily', p.commit_evidence_key, NULL
            ) END AS available_at
FROM mdf_tdx_daily.p0_batch_publications p;
