ALTER TABLE mdf_ppi_timeseries_dev_r1.revisions
    ADD COLUMN IF NOT EXISTS provider_preliminary boolean GENERATED ALWAYS AS (CASE WHEN pg_catalog.jsonb_path_exists(footnotes, 'strict $[*] ? (@.code.type() == "string" && @.code like_regex "^P$" flag "i")', '{}'::jsonb, TRUE) THEN TRUE END) STORED,
    ADD COLUMN IF NOT EXISTS provider_revised boolean GENERATED ALWAYS AS (CASE WHEN pg_catalog.jsonb_path_exists(footnotes, 'strict $[*] ? (@.code.type() == "string" && @.code like_regex "^R$" flag "i")', '{}'::jsonb, TRUE) THEN TRUE END) STORED;

ALTER TABLE mdf_employment_timeseries_dev_r1.revisions
    ADD COLUMN IF NOT EXISTS bls_net_1m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,1}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,1}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS bls_net_3m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,3}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,3}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS bls_net_6m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,6}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,6}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS bls_net_12m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,12}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,12}')::numeric END) STORED;

ALTER TABLE mdf_jolts_timeseries_dev_r1.revisions
    ADD COLUMN IF NOT EXISTS bls_net_1m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,1}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,1}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS bls_net_3m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,3}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,3}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS bls_net_6m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,6}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,6}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS bls_net_12m numeric GENERATED ALWAYS AS (CASE WHEN (provider_extra #>> '{net_changes,12}') ~ '^[+-]?[0-9]{1,40}([.][0-9]{1,30})?$' THEN (provider_extra #>> '{net_changes,12}')::numeric END) STORED,
    ADD COLUMN IF NOT EXISTS provider_preliminary boolean GENERATED ALWAYS AS (CASE WHEN pg_catalog.jsonb_path_exists(footnotes, 'strict $[*] ? (@.code.type() == "string" && @.code like_regex "^P$" flag "i")', '{}'::jsonb, TRUE) THEN TRUE END) STORED,
    ADD COLUMN IF NOT EXISTS provider_revised boolean GENERATED ALWAYS AS (CASE WHEN pg_catalog.jsonb_path_exists(footnotes, 'strict $[*] ? (@.code.type() == "string" && @.code like_regex "^R$" flag "i")', '{}'::jsonb, TRUE) THEN TRUE END) STORED;
