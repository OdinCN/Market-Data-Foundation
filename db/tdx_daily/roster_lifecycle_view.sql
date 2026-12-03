-- The original date evidence stays in each published snapshot. Reading the
-- typed relation keeps the original publication clock and row identity.
CREATE OR REPLACE VIEW mdf_stock.roster_lifecycle WITH (security_invoker=true) AS
SELECT m.snapshot_id,
       m.market,
       m.instrument,
       m.name,
       (m.evidence->>'listing_date')::date AS listing_date,
       (m.evidence->>'delist_date')::date AS delist_date,
       (m.evidence->>'valid_through')::date AS lifecycle_valid_through,
       p.observed_at,
       p.available_at
FROM mdf_tdx_daily.p0_members AS m
JOIN mdf_tdx_daily.p0_universes AS p USING (snapshot_id);

COMMENT ON COLUMN mdf_stock.roster_lifecycle.listing_date
    IS 'Listing day in the selected exchange evidence. NULL when unverified.';
COMMENT ON COLUMN mdf_stock.roster_lifecycle.delist_date
    IS 'First excluded lifecycle day in the exchange evidence. NULL when unrecorded.';
COMMENT ON COLUMN mdf_stock.roster_lifecycle.lifecycle_valid_through
    IS 'Last day covered by the selected exchange evidence. Independent of the provider directory.';
REVOKE ALL ON mdf_stock.roster_lifecycle FROM PUBLIC;
GRANT USAGE ON SCHEMA mdf_stock TO odin_dba;
GRANT SELECT ON mdf_stock.roster_lifecycle TO odin_dba;
