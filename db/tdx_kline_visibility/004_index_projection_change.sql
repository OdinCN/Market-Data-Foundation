-- Explicit incremental binding. Existing releases keep their original clocks.
CREATE TABLE IF NOT EXISTS __SCHEMA__.index_projection_binding (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    activated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO __SCHEMA__.index_projection_binding DEFAULT VALUES ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_projection_change (
    event_id text PRIMARY KEY,
    publication_id text,
    source_version text NOT NULL,
    route text NOT NULL CHECK (route IN ('canonical','coverage','read_through')),
    decision text NOT NULL,
    declared_at timestamptz NOT NULL,
    transaction_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
    committed_at timestamptz,
    observed_at timestamptz,
    CHECK ((committed_at IS NULL) = (observed_at IS NULL)),
    CHECK (committed_at <= observed_at)
);

CREATE OR REPLACE FUNCTION __SCHEMA__.track_index_projection_change()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF current_setting('track_commit_timestamp') <> 'on' THEN
        RAISE EXCEPTION 'index_projection_commit_clock_required';
    END IF;
    IF TG_TABLE_NAME='index_kline_release' THEN
        IF NEW.period='1d' THEN
            INSERT INTO __SCHEMA__.index_projection_change
                (event_id,source_version,route,decision,declared_at)
            VALUES ('release:'||NEW.release_id,NEW.source_version,
                CASE WHEN NEW.source_version LIKE 'read-through:%' THEN 'read_through'
                     WHEN NEW.source_version LIKE 'tdx-index-kline-coverage-%'
                     THEN 'coverage' ELSE 'canonical' END,
                'publish',NEW.available_at);
        END IF;
    ELSE
        -- A withdraw/restore may contain zero releases. Its publication_id must
        -- still acquire the projection transaction's own physical COMMIT clock.
        INSERT INTO __SCHEMA__.index_projection_change
            (event_id,publication_id,source_version,route,decision,declared_at)
        VALUES ('publication:'||NEW.publication_id,NEW.publication_id,
                NEW.source_version,'canonical',NEW.decision,NEW.visible_at);
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER index_daily_release_change
AFTER INSERT ON __SCHEMA__.index_kline_release
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.track_index_projection_change();
CREATE OR REPLACE TRIGGER index_projection_decision_change
AFTER INSERT ON __SCHEMA__.index_kline_ingest
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.track_index_projection_change();

CREATE OR REPLACE FUNCTION __SCHEMA__.guard_index_projection_history()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'index_projection_history_immutable';
    END IF;
    IF EXISTS (SELECT FROM __SCHEMA__.index_kline_release
               WHERE release_id=NEW.release_id AND period='1w') THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT FROM __SCHEMA__.index_projection_change
        WHERE event_id='release:'||NEW.release_id
          AND transaction_id=pg_current_xact_id()
    ) THEN
        RAISE EXCEPTION 'index_projection_untracked_bar_insert';
    END IF;
    RETURN NEW;
END
$$;

-- Child rows may only be introduced with their new tracked parent. Inserting
-- into an old release cannot bypass the change token or rewrite a past cutoff.
CREATE OR REPLACE TRIGGER index_bar_history_guard
BEFORE INSERT OR UPDATE OR DELETE ON __SCHEMA__.index_kline_bar
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_empty_history_guard
BEFORE INSERT OR UPDATE OR DELETE ON __SCHEMA__.index_kline_empty
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_release_history_guard
BEFORE UPDATE OR DELETE ON __SCHEMA__.index_kline_release
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_decision_history_guard
BEFORE UPDATE OR DELETE ON __SCHEMA__.index_kline_ingest
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_release_truncate_guard
BEFORE TRUNCATE ON __SCHEMA__.index_kline_release
FOR EACH STATEMENT EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_bar_truncate_guard
BEFORE TRUNCATE ON __SCHEMA__.index_kline_bar
FOR EACH STATEMENT EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_empty_truncate_guard
BEFORE TRUNCATE ON __SCHEMA__.index_kline_empty
FOR EACH STATEMENT EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
CREATE OR REPLACE TRIGGER index_ingest_truncate_guard
BEFORE TRUNCATE ON __SCHEMA__.index_kline_ingest
FOR EACH STATEMENT EXECUTE FUNCTION __SCHEMA__.guard_index_projection_history();
