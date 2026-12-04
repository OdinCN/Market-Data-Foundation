-- Isolated test fixture matching the provisioned native index read tables.
-- Additive. The canonical namespace and its directory projection stay intact.
CREATE TABLE IF NOT EXISTS __SCHEMA__.index_kline_release (
    release_id text PRIMARY KEY CHECK (release_id ~ '^[0-9a-f]{64}$'),
    official_id text NOT NULL,
    security_id text NOT NULL,
    period text NOT NULL CHECK (period IN ('1d','1w')),
    source_version text NOT NULL,
    source_run text,
    evidence_ref text NOT NULL CHECK (evidence_ref <> ''),
    evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    observed_at timestamptz,
    source_available_at timestamptz NOT NULL,
    identity_snapshot text,
    identity_verified_at timestamptz,
    available_at timestamptz NOT NULL CHECK (observed_at <= available_at AND source_available_at <= available_at),
    units text NOT NULL,
    UNIQUE (release_id,official_id,security_id,period)
);
CREATE TABLE IF NOT EXISTS __SCHEMA__.index_kline_bar (
    release_id text NOT NULL,
    official_id text NOT NULL,
    security_id text NOT NULL,
    period text NOT NULL,
    slot date NOT NULL,
    source_date date NOT NULL,
    week_end date,
    is_complete boolean,
    open numeric NOT NULL,
    high numeric NOT NULL,
    low numeric NOT NULL,
    close numeric NOT NULL,
    volume numeric,
    amount numeric,
    PRIMARY KEY (release_id,slot),
    FOREIGN KEY (release_id,official_id,security_id,period)
        REFERENCES __SCHEMA__.index_kline_release (release_id,official_id,security_id,period),
    CHECK (0 < low AND low <= least(open,close) AND greatest(open,close) <= high),
    CHECK (period = '1d' AND slot = source_date AND week_end IS NULL
        OR period = '1w' AND extract(isodow FROM slot) = 1
            AND source_date BETWEEN slot AND slot + 6
            AND (week_end BETWEEN source_date AND slot + 6 OR week_end IS NULL))
);
CREATE INDEX IF NOT EXISTS index_kline_bar_identity
    ON __SCHEMA__.index_kline_bar(period,official_id,security_id,slot DESC);
-- These are verified empty closed slots. Neither truncated pages nor failures
-- create rows here. Empty evidence does not erase a bar.
CREATE TABLE IF NOT EXISTS __SCHEMA__.index_kline_empty (
    release_id text NOT NULL REFERENCES __SCHEMA__.index_kline_release,
    slot date NOT NULL,
    PRIMARY KEY (release_id,slot)
);
CREATE INDEX IF NOT EXISTS index_kline_release_identity
    ON __SCHEMA__.index_kline_release(period,official_id,security_id,available_at);

-- Audited incremental projection of canonical decisions. An ingestion receipt
-- is committed with all rows for the decision, and is its restart checkpoint.
CREATE TABLE IF NOT EXISTS __SCHEMA__.index_kline_ingest (
    publication_id text PRIMARY KEY,
    source_version text NOT NULL,
    decision_at timestamptz NOT NULL,
    visible_at timestamptz NOT NULL,
    decision text NOT NULL CHECK (decision IN ('publish','restore','withdraw','supersede')),
    imported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    releases integer NOT NULL,
    skipped_rows integer NOT NULL
);
CREATE INDEX IF NOT EXISTS index_kline_ingest_visibility
    ON __SCHEMA__.index_kline_ingest(source_version,decision_at DESC,publication_id DESC)
    INCLUDE (decision,visible_at);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_kline_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision integer NOT NULL CHECK (revision = 1),
    seeded_at timestamptz NOT NULL
);
