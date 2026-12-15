-- Optional, alongside 015. Not a replay cache: a known gap can be attested only
-- in the generation transaction, never retrospectively by an inspector.
CREATE TABLE IF NOT EXISTS mdf_tdx_daily.stock_derived_weekly_basis (
    version text PRIMARY KEY REFERENCES mdf_tdx_daily.stock_derived_weekly_generation (version),
    publication_key text NOT NULL CHECK (publication_key ~ '^[a-f0-9]{64}$')
);
