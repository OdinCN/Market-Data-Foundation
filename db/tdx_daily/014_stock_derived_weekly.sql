CREATE TABLE IF NOT EXISTS mdf_tdx_daily.stock_weekly_daily_changes (
    week_start date NOT NULL CHECK (extract(isodow FROM week_start)=1),
    source text NOT NULL,
    batch_id text NOT NULL,
    evidence_key text,
    available_at timestamptz,
    PRIMARY KEY (week_start,source,batch_id),
    FOREIGN KEY (source,batch_id)
        REFERENCES mdf_tdx_daily.p0_batch_publications (source,batch_id),
    CHECK (evidence_key IS NOT NULL OR available_at IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS stock_weekly_daily_changes_visible
    ON mdf_tdx_daily.stock_weekly_daily_changes (week_start,available_at)
    WHERE available_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS stock_weekly_daily_changes_pending
    ON mdf_tdx_daily.stock_weekly_daily_changes (week_start)
    WHERE available_at IS NULL;
CREATE INDEX IF NOT EXISTS stock_weekly_daily_changes_by_evidence
    ON mdf_tdx_daily.stock_weekly_daily_changes (evidence_key)
    WHERE available_at IS NULL;

-- Capture durable invalidations in the daily publication transaction. The
-- canonical publication view supplies the real COMMIT time for their readers.
CREATE OR REPLACE FUNCTION mdf_tdx_daily.flag_stock_weekly_daily_changes()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    INSERT INTO mdf_tdx_daily.stock_weekly_daily_changes
        (week_start,source,batch_id,evidence_key,available_at)
    SELECT DISTINCT d.day-(extract(isodow FROM d.day)::integer-1),
           NEW.source,NEW.batch_id,NEW.commit_evidence_key,
           CASE WHEN NEW.commit_evidence_key IS NULL THEN NEW.available_at END
    FROM mdf_tdx_daily.source_refresh_batches b
    CROSS JOIN LATERAL unnest(b.confirmed_days) AS d(day)
    WHERE (b.source,b.batch_id)=(NEW.source,NEW.batch_id)
      AND (b.new_count>0 OR b.changed_count>0)
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER stock_weekly_daily_changes
AFTER INSERT ON mdf_tdx_daily.p0_batch_publications
FOR EACH ROW EXECUTE FUNCTION mdf_tdx_daily.flag_stock_weekly_daily_changes();

-- Index the true daily commit clock as part of the existing seal transaction.
-- The projection itself never delays daily fact or publication transactions.
CREATE OR REPLACE FUNCTION mdf_tdx_daily.seal_stock_weekly_daily_changes()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    UPDATE mdf_tdx_daily.stock_weekly_daily_changes
    SET available_at=NEW.committed_at
    WHERE evidence_key=NEW.version_id AND available_at IS NULL;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER seal_stock_weekly_daily_changes
AFTER UPDATE OF committed_at ON mdf_tdx_daily.kline_commit_evidence
FOR EACH ROW WHEN (
    NEW.family='stock-p0-daily' AND OLD.committed_at IS NULL AND NEW.committed_at IS NOT NULL
) EXECUTE FUNCTION mdf_tdx_daily.seal_stock_weekly_daily_changes();

CREATE TABLE IF NOT EXISTS mdf_tdx_daily.stock_derived_weekly_generation (
    version text PRIMARY KEY,
    week_start date NOT NULL CHECK (extract(isodow FROM week_start)=1),
    source_cutoff timestamptz NOT NULL,
    context_key text NOT NULL,
    scope jsonb NOT NULL CHECK (jsonb_typeof(scope)='object'),
    UNIQUE (week_start,context_key,source_cutoff)
);

CREATE TABLE IF NOT EXISTS mdf_tdx_daily.stock_derived_weekly_bar (
    version text NOT NULL
        REFERENCES mdf_tdx_daily.stock_derived_weekly_generation (version),
    market smallint NOT NULL CHECK (market BETWEEN 0 AND 2),
    instrument text NOT NULL CHECK (instrument ~ '^[0-9]{6}$'),
    result jsonb NOT NULL CHECK (jsonb_typeof(result)='object'),
    PRIMARY KEY (version,market,instrument)
);

-- Older daily publications were never indexed by these triggers. Make the
-- first strictly observable tracking COMMIT the floor for a new projection.
INSERT INTO mdf_tdx_daily.kline_commit_evidence (family,version_id)
VALUES ('stock-derived-weekly','change-tracking-v1') ON CONFLICT DO NOTHING;
