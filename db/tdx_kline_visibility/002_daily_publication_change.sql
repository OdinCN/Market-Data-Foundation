-- Explicit installation only. One event per authoritative daily publication,
-- including withdrawals/restores; directories and weekly releases are excluded.
CREATE TABLE IF NOT EXISTS __SCHEMA__.daily_publication_change (
    family text NOT NULL CHECK (family IN ('etf', 'index')),
    publication_id text PRIMARY KEY,
    occurrence text NOT NULL UNIQUE,
    version_id text NOT NULL,
    content_digest text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('publish', 'withdraw', 'restore')),
    decision_at timestamptz NOT NULL,
    usable_at timestamptz NOT NULL,
    effective_at timestamptz,
    committed_at timestamptz,
    independently_observed_at timestamptz,
    CHECK ((committed_at IS NULL) = (independently_observed_at IS NULL)),
    CHECK (decision_at <= committed_at),
    CHECK (committed_at <= independently_observed_at)
);
