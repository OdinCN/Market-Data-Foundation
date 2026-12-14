-- Optional certificate storage, separate from 014. Only the existing schema owner
-- can use it. Never install on GET or drain; no row is a publication or a clock.
CREATE TABLE IF NOT EXISTS mdf_tdx_daily.stock_derived_weekly_proof (
    version text PRIMARY KEY REFERENCES mdf_tdx_daily.stock_derived_weekly_generation (version),
    origin text CHECK (origin ~ '^[a-f0-9]{64}$'),
    input_key text CHECK (input_key ~ '^[a-f0-9]{64}$'),
    checked_at timestamptz,
    CHECK ((input_key IS NULL) = (checked_at IS NULL)),
    CHECK (origin IS NOT NULL OR input_key IS NOT NULL)
);
