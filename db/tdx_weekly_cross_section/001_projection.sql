CREATE TABLE IF NOT EXISTS __SCHEMA__.market_weekly_derived_generation (
    version text COLLATE "C" PRIMARY KEY CHECK (version ~ '^[a-f0-9]{64}$'),
    family text NOT NULL CHECK (family IN ('sector','etf','index')),
    week_start date NOT NULL CHECK (extract(isodow FROM week_start)=1),
    source_cutoff timestamptz NOT NULL,
    scope jsonb NOT NULL
);

CREATE INDEX IF NOT EXISTS market_weekly_derived_scope
    ON __SCHEMA__.market_weekly_derived_generation
    (family, week_start, source_cutoff DESC, version);

CREATE TABLE IF NOT EXISTS __SCHEMA__.market_weekly_derived_member (
    version text COLLATE "C" NOT NULL
        REFERENCES __SCHEMA__.market_weekly_derived_generation(version),
    member_key text COLLATE "C" NOT NULL,
    fact jsonb NOT NULL,
    PRIMARY KEY (version, member_key)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.market_weekly_derived_invalidation (
    identity text COLLATE "C" PRIMARY KEY,
    family text NOT NULL CHECK (family IN ('sector','etf','index')),
    week_start date NOT NULL CHECK (extract(isodow FROM week_start)=1)
);

CREATE INDEX IF NOT EXISTS market_weekly_derived_invalidation_scope
    ON __SCHEMA__.market_weekly_derived_invalidation (family, week_start);

REVOKE ALL ON __SCHEMA__.market_weekly_derived_generation FROM PUBLIC;
REVOKE ALL ON __SCHEMA__.market_weekly_derived_member FROM PUBLIC;
REVOKE ALL ON __SCHEMA__.market_weekly_derived_invalidation FROM PUBLIC;
