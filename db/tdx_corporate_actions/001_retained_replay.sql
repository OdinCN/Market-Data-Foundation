CREATE TABLE IF NOT EXISTS __SCHEMA__.tdx_corporate_action_snapshots (
    version_id text PRIMARY KEY,
    security_id text NOT NULL,
    source_code text NOT NULL,
    raw_sha256 text NOT NULL,
    raw_payload text NOT NULL,
    sdk_version text NOT NULL,
    sdk_commit text NOT NULL,
    ledger_sha256 text NOT NULL,
    observed_from text NOT NULL,
    observed_through text NOT NULL,
    logical_registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (security_id = 'stock:' || source_code),
    CHECK (raw_sha256 = encode(sha256(convert_to(raw_payload, 'UTF8')), 'hex'))
);
