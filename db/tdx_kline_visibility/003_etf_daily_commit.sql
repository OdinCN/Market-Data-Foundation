-- Explicit retained ETF projection binding. No historical rows are backfilled.
-- The caller holds publications against concurrent writes during installation.
CREATE TABLE IF NOT EXISTS __SCHEMA__.daily_publication_binding (
    family text PRIMARY KEY CHECK (family='etf'),
    activated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO __SCHEMA__.daily_publication_binding(family) VALUES ('etf')
ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION __SCHEMA__.etf_daily_track_commit()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE
    version_digest text;
    p json;
BEGIN
    SELECT r.payload::json#>>'{value,content_digest}' INTO version_digest
    FROM __SCHEMA__.records r
    WHERE r.kind='DatasetVersion' AND r.identity=NEW.version_identity AND r.revision=''
      AND r.payload::json#>>'{value,definition,value,identity}'='mdf.market.tdx.etf.daily.native'
      AND r.payload::json#>>'{value,definition,value,revision}'='r1';
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF current_setting('track_commit_timestamp')<>'on' THEN
        RAISE EXCEPTION 'daily_tracking_commit_clock_required';
    END IF;
    p := NEW.payload::json;
    INSERT INTO __SCHEMA__.daily_publication_change
        (family,publication_id,occurrence,version_id,content_digest,decision,
         decision_at,usable_at,effective_at)
    VALUES ('etf',NEW.identity,NEW.occurrence,NEW.version_identity,version_digest,
        p#>>'{value,request,value,decision,value}',NEW.decision_at,
        (p#>>'{value,usable_at,value}')::timestamptz,
        (p#>>'{value,request,value,effective_at,value}')::timestamptz);
    RETURN NEW;
END
$$;
CREATE OR REPLACE TRIGGER zz_etf_daily_commit_tracking
AFTER INSERT ON __SCHEMA__.publications
FOR EACH ROW EXECUTE FUNCTION __SCHEMA__.etf_daily_track_commit();

CREATE OR REPLACE FUNCTION __SCHEMA__.etf_daily_eligible(cutoff timestamptz, fixed text)
RETURNS TABLE(version_identity text, available_at timestamptz, available_iso text)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    WITH observed AS MATERIALIZED (
        SELECT d.*,c.publication_id,
            coalesce(c.committed_at,pg_xact_commit_timestamp(c.xmin)) AS committed_at
        FROM __SCHEMA__.etf_daily_decision d
        LEFT JOIN __SCHEMA__.daily_publication_change c
          ON c.family='etf' AND c.publication_id=d.identity
        WHERE fixed IS NULL OR d.version_identity=fixed
    ), decisions AS MATERIALIZED (
        SELECT d.*,
            CASE WHEN publication_id IS NULL THEN usable_at
                 ELSE greatest(usable_at,effective_at,committed_at) END AS visible_at
        FROM observed d
        WHERE (publication_id IS NOT NULL AND committed_at IS NOT NULL)
           OR (publication_id IS NULL AND decision_at < (
               SELECT activated_at FROM __SCHEMA__.daily_publication_binding WHERE family='etf'))
    ), last_decision AS (
        SELECT DISTINCT ON (d.version_identity) d.version_identity,d.decision
        FROM decisions d
        WHERE d.decision_at<=cutoff AND d.visible_at<=cutoff
          AND (d.effective_at IS NULL OR d.effective_at<=cutoff)
        ORDER BY d.version_identity,d.decision_at DESC,d.identity DESC
    ), first_publish AS (
        SELECT DISTINCT ON (d.version_identity) d.version_identity,d.visible_at,
            CASE WHEN d.publication_id IS NULL THEN d.usable_iso
                 ELSE to_char(d.visible_at AT TIME ZONE 'UTC',
                     'YYYY-MM-DD"T"HH24:MI:SS.US')||'+00:00' END AS visible_iso
        FROM decisions d WHERE d.decision='publish' AND d.visible_at<=cutoff
        ORDER BY d.version_identity,d.visible_at,d.decision_at,d.identity
    )
    SELECT d.version_identity,p.visible_at,p.visible_iso
    FROM last_decision d LEFT JOIN first_publish p USING(version_identity)
    WHERE d.decision IN ('publish','restore')
$$;
