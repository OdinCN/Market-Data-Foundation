-- Synthetic public SQL boundary, no production schema or business rows.
CREATE SCHEMA mdf_fund_fixture;
CREATE TABLE mdf_fund_fixture.member_evidence (
    version_identity text, market smallint, instrument text, source_url text,
    source_id text, raw_sha256 text, raw_exchange_type text,
    raw_exchange_subtype text, source_observed_at timestamptz, received_at timestamptz
);
INSERT INTO mdf_fund_fixture.member_evidence VALUES
    ('fund-a',1,'519990','https://fixture.invalid/funds','synthetic',repeat('a',64),
     'synthetic-etf',NULL,'2026-05-11 09:00Z','2026-05-11 09:00Z');
CREATE FUNCTION mdf_fund_fixture.release_at(cutoff timestamptz, fixed text)
RETURNS TABLE(version_identity text,available_at timestamptz)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    RETURN QUERY SELECT 'fund-a'::text,'2026-05-11 09:00Z'::timestamptz
    WHERE cutoff >= '2026-05-11 09:00Z' AND (fixed IS NULL OR fixed='fund-a')
    ;
    IF fixed IS NOT NULL AND NOT FOUND THEN
        RAISE EXCEPTION 'tdx_etf_version_unavailable';
    END IF;
END
$$;
CREATE FUNCTION mdf_fund_fixture.members_at(cutoff timestamptz, fixed text)
RETURNS TABLE(market smallint,instrument text,security_id text,name text,
    category text,fund_type text,access_scope text,management_style text[])
LANGUAGE sql STABLE AS $$
    SELECT 1::smallint,'519990'::text,'synthetic-quotation'::text,'样本ETF'::text,
           'ETF'::text,'ETF'::text,'listed'::text,ARRAY[]::text[]
    FROM mdf_fund_fixture.release_at(cutoff,fixed)
$$;
CREATE FUNCTION mdf_fund_fixture.classified_members_at(cutoff timestamptz, fixed text)
RETURNS TABLE(market smallint,instrument text,security_id text,name text,
    category text,fund_type text,access_scope text,management_style text[],
    tracking_target jsonb,subtype_available_at timestamptz,subtype_evidence jsonb,
    tracking_method text,classification_groups jsonb,tdx_groups text[])
LANGUAGE sql STABLE AS $$
    SELECT m.market,m.instrument,m.security_id,m.name,m.category,m.fund_type,
           m.access_scope,
           CASE WHEN cutoff >= '2026-05-11 10:00Z' THEN ARRAY['被动'] ELSE m.management_style END,
           CASE WHEN cutoff >= '2026-05-11 10:00Z' THEN
               '{"target_type":"指数","code":"009999","index_id":"series:sse:009999"}'::jsonb END,
           CASE WHEN cutoff >= '2026-05-11 10:00Z' THEN '2026-05-11 10:00Z'::timestamptz END,
           CASE WHEN cutoff >= '2026-05-11 10:00Z' THEN
               '[{"source_url":"https://fixture.invalid/disclosure"}]'::jsonb ELSE '[]'::jsonb END,
           CASE WHEN cutoff >= '2026-05-11 10:00Z' THEN 'direct'::text END,
           CASE WHEN cutoff >= '2026-05-11 10:00Z' THEN
               '[{"phase":"first_issue","value":"synthetic","label":"样本资产"}]'::jsonb ELSE '[]'::jsonb END,
           ARRAY['synthetic-reference']::text[]
    FROM mdf_fund_fixture.members_at(cutoff,fixed) m
$$;
CREATE TABLE mdf_fund_fixture.source_materials (
    version_identity text,provider text,kind text,label text,ordinal integer,
    capture_sha256 text,archive_sha256 text,file_sha256 text,section text,
    header_line integer,source_url text,raw_sha256 text,source_observed_at timestamptz
);
INSERT INTO mdf_fund_fixture.source_materials
    (version_identity,provider,kind,label,ordinal,source_url)
VALUES ('fund-a','tdx','groups','synthetic-reference',1,'https://fixture.invalid/source');
CREATE FUNCTION mdf_fund_fixture.turnaround_evidence_at(cutoff timestamptz,fixed text)
RETURNS TABLE(market smallint,instrument text,status text,source_kind text,source_url text,
    rule_url text,evidence_text text,observed_at timestamptz,available_at timestamptz,
    effective_from timestamptz)
LANGUAGE sql STABLE AS $$
    SELECT 1::smallint,'519990'::text,'yes'::text,'synthetic'::text,
        'https://fixture.invalid/source'::text,'https://fixture.invalid/rule'::text,
        '样本规则'::text,'2026-05-11 10:00Z'::timestamptz,'2026-05-11 10:00Z'::timestamptz,
        '2026-05-11 09:00Z'::timestamptz
    FROM mdf_fund_fixture.release_at(cutoff,fixed) WHERE cutoff >= '2026-05-11 10:00Z'
$$;
