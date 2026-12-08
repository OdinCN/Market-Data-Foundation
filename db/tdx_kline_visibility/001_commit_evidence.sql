CREATE TABLE IF NOT EXISTS __SCHEMA__.kline_commit_evidence (
    family text NOT NULL,
    version_id text NOT NULL,
    committed_at timestamptz,
    independently_observed_at timestamptz,
    PRIMARY KEY (family, version_id),
    CHECK ((committed_at IS NULL) = (independently_observed_at IS NULL)),
    CHECK (committed_at <= independently_observed_at)
);

-- New strict versions supply NULL for legacy_available_at. A transaction still
-- in progress, missing evidence, or disabled/expired PG commit data cannot
-- make a strict version visible. For verified recent transactions, use PG
-- metadata only until their independently observed COMMIT has been sealed.
CREATE OR REPLACE FUNCTION __SCHEMA__.kline_visible_at(
    p_family text, p_version text, legacy_available_at timestamptz
) RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT COALESCE(
        (SELECT COALESCE(e.committed_at,
                 CASE WHEN current_setting('track_commit_timestamp') = 'on'
                      THEN pg_xact_commit_timestamp(e.xmin) END)
           FROM __SCHEMA__.kline_commit_evidence e
          WHERE (e.family,e.version_id)=(p_family,p_version)),
        legacy_available_at
    )
$$;
