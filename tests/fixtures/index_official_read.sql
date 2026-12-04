-- Synthetic PostgreSQL fixture for the provisioned canonical index read contract.
-- Table definitions and read-only resolvers are taken from the existing projection.
-- No publisher, trigger, migration/backfill, provider access or K-line storage.
-- Tests replace __SCHEMA__ with a validated disposable namespace.

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_relational_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision integer NOT NULL,
    ready_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_snapshot (
    version_identity text PRIMARY KEY,
    definition_identity text NOT NULL,
    definition_revision text NOT NULL,
    content_sha256 text NOT NULL,
    frozen_at timestamptz NOT NULL,
    projected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    run_identity text NOT NULL,
    run_kind text,
    run_trigger text,
    source_identity text,
    received_at timestamptz,
    artifact_ref text,
    document_schema text,
    has_official_series boolean NOT NULL,
    header jsonb NOT NULL,
    official_header jsonb,
    complete boolean NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_publication (
    identity text PRIMARY KEY,
    occurrence text NOT NULL UNIQUE,
    version_identity text NOT NULL REFERENCES __SCHEMA__.index_snapshot,
    decision_at timestamptz NOT NULL,
    usable_at timestamptz NOT NULL,
    effective_at timestamptz,
    decision text NOT NULL CHECK (decision IN ('publish','restore','withdraw','supersede'))
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_directory_row (
    version_identity text NOT NULL REFERENCES __SCHEMA__.index_snapshot,
    row_ordinal integer NOT NULL,
    security_id text NOT NULL,
    instrument text,
    name text,
    security_type text,
    quote_channel text,
    quote_market integer,
    quote_category integer,
    sdk text,
    origin text,
    source_identity text,
    received_at timestamptz,
    obtained_at timestamptz,
    raw_sha256 text,
    row_locator text,
    record jsonb NOT NULL,
    quote_market_name text,
    market integer,
    category_hints text[] NOT NULL DEFAULT '{}',
    identity_status text,
    index_category text,
    index_category_status text,
    PRIMARY KEY(version_identity,row_ordinal),
    UNIQUE(version_identity,security_id)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_primary (
    version_identity text NOT NULL REFERENCES __SCHEMA__.index_snapshot,
    member_ordinal integer NOT NULL,
    official_id text NOT NULL,
    official_code text NOT NULL,
    official_name text NOT NULL,
    series text,
    index_category text,
    return_type text,
    currency text,
    market_scope text,
    base_date date,
    base_point text,
    publish_date date,
    operator text,
    source_url text,
    source_observed_at timestamptz,
    identity_policy text,
    record jsonb NOT NULL,
    full_name text,
    short_name text,
    official_page_url text,
    methodology_url text,
    PRIMARY KEY(version_identity,official_id),
    UNIQUE(version_identity,member_ordinal)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_code_identity (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    code text NOT NULL,
    code_kind text NOT NULL CHECK(code_kind IN ('primary','alias')),
    PRIMARY KEY(version_identity,code,official_id,code_kind),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_membership (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    series text NOT NULL,
    PRIMARY KEY(version_identity,official_id,series),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_organization (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    organization_role text NOT NULL,
    organization_ordinal integer NOT NULL,
    organization_name text NOT NULL,
    PRIMARY KEY(version_identity,official_id,organization_role,organization_ordinal),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_source_record (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    source_kind text NOT NULL,
    source_ordinal integer NOT NULL,
    source_official_id text,
    series text,
    source_code text,
    source_name text,
    source_category text,
    catalog_owner text,
    source_url text,
    raw_sha256 text,
    row_locator text,
    received_at timestamptz,
    source_observed_at timestamptz,
    record jsonb NOT NULL,
    PRIMARY KEY(version_identity,official_id,source_kind,source_ordinal),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_name (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    source_kind text NOT NULL,
    source_ordinal integer NOT NULL,
    name_kind text NOT NULL,
    name text NOT NULL,
    PRIMARY KEY(version_identity,official_id,source_kind,source_ordinal,name_kind),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_related_code (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    relation_kind text NOT NULL,
    relation_ordinal integer NOT NULL,
    code text NOT NULL,
    return_type text,
    name text,
    record jsonb NOT NULL,
    PRIMARY KEY(version_identity,official_id,relation_kind,relation_ordinal),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_auxiliary_code (
    version_identity text NOT NULL REFERENCES __SCHEMA__.index_snapshot,
    auxiliary_kind text NOT NULL,
    auxiliary_ordinal integer NOT NULL,
    series text,
    code text NOT NULL,
    primary_code text,
    return_type text,
    name text,
    source_url text,
    received_at timestamptz,
    source_observed_at timestamptz,
    record jsonb NOT NULL,
    PRIMARY KEY(version_identity,auxiliary_kind,auxiliary_ordinal)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_route (
    version_identity text NOT NULL,
    official_id text NOT NULL,
    security_id text NOT NULL,
    route_ordinal integer NOT NULL,
    quote_channel text,
    quote_market integer,
    quote_category integer,
    instrument text,
    name text,
    daily_available boolean,
    PRIMARY KEY(version_identity,official_id,security_id),
    FOREIGN KEY(version_identity,official_id) REFERENCES __SCHEMA__.index_primary,
    FOREIGN KEY(version_identity,security_id) REFERENCES __SCHEMA__.index_directory_row(version_identity,security_id)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_route_period (
    version_identity text NOT NULL,
    security_id text NOT NULL,
    period text NOT NULL,
    PRIMARY KEY(version_identity,security_id,period),
    FOREIGN KEY(version_identity,security_id) REFERENCES __SCHEMA__.index_directory_row(version_identity,security_id)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_quote_observation (
    version_identity text NOT NULL,
    security_id text NOT NULL,
    observation_kind text NOT NULL,
    observation_ordinal integer NOT NULL,
    period text,
    source_observed_at timestamptz,
    received_at timestamptz,
    response_sha256 text,
    wire_sha256 text,
    units text,
    record jsonb NOT NULL,
    PRIMARY KEY(version_identity,security_id,observation_kind,observation_ordinal),
    FOREIGN KEY(version_identity,security_id) REFERENCES __SCHEMA__.index_directory_row(version_identity,security_id)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_route_evidence (
    version_identity text NOT NULL,
    security_id text NOT NULL,
    evidence_kind text NOT NULL,
    evidence_ordinal integer NOT NULL,
    source_url text,
    raw_sha256 text,
    row_locator text,
    received_at timestamptz,
    source_observed_at timestamptz,
    record jsonb NOT NULL,
    official_id text,
    publisher text,
    code text,
    name text,
    source_category text,
    PRIMARY KEY(version_identity,security_id,evidence_kind,evidence_ordinal),
    FOREIGN KEY(version_identity,security_id) REFERENCES __SCHEMA__.index_directory_row(version_identity,security_id)
);

CREATE SEQUENCE IF NOT EXISTS __SCHEMA__.index_event_key_seq;

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_coverage_event (
    version_identity text NOT NULL REFERENCES __SCHEMA__.index_snapshot,
    event_ordinal integer NOT NULL,
    event_id text NOT NULL,
    directory_version_identity text NOT NULL,
    official_id text NOT NULL,
    period text NOT NULL,
    status text NOT NULL,
    reason text,
    received_at timestamptz,
    checked_at timestamptz,
    security_id text,
    quote_channel text,
    quote_market integer,
    quote_category integer,
    instrument text,
    evidence_ref text,
    record jsonb NOT NULL,
    event_summary jsonb,
    event_key bigint DEFAULT nextval('__SCHEMA__.index_event_key_seq'::regclass),
    PRIMARY KEY(version_identity,event_ordinal),
    UNIQUE(version_identity,event_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS index_coverage_event_key
    ON __SCHEMA__.index_coverage_event(event_key);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_event_evidence (
    event_key bigint NOT NULL REFERENCES __SCHEMA__.index_coverage_event(event_key),
    evidence_kind text NOT NULL,
    evidence_ordinal integer NOT NULL,
    artifact_ref text,
    sha256 text,
    received_at timestamptz,
    status text,
    record jsonb,
    PRIMARY KEY(event_key,evidence_kind,evidence_ordinal)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_applicability_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    resolver_sha256 text NOT NULL,
    ready_sha256 text,
    prepared_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ready_at timestamptz
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.index_event_applicability (
    target_version_identity text NOT NULL REFERENCES __SCHEMA__.index_snapshot,
    event_version_identity text NOT NULL,
    event_id text NOT NULL,
    compatible boolean NOT NULL,
    resolver_sha256 text NOT NULL,
    PRIMARY KEY(target_version_identity,event_version_identity,event_id),
    FOREIGN KEY(event_version_identity,event_id)
      REFERENCES __SCHEMA__.index_coverage_event(version_identity,event_id)
);

CREATE OR REPLACE VIEW __SCHEMA__.index_coverage_evidence AS
    SELECT e.version_identity,e.event_id,c.evidence_kind,c.evidence_ordinal,
           c.artifact_ref,c.sha256,c.received_at,c.status,
           CASE WHEN c.evidence_kind='identity_revocations' THEN c.record
                ELSE e.record->c.evidence_kind->(c.evidence_ordinal-1) END AS record
    FROM __SCHEMA__.index_event_evidence c JOIN __SCHEMA__.index_coverage_event e USING(event_key);

CREATE OR REPLACE FUNCTION __SCHEMA__.index_eligible_snapshots(cutoff timestamptz)
RETURNS TABLE(version_identity text,available_at timestamptz)
LANGUAGE sql STABLE SET search_path=pg_catalog AS $body$
    WITH decisions AS (
        SELECT DISTINCT ON (p.version_identity) p.*
        FROM __SCHEMA__.index_publication p
        WHERE p.decision_at <= cutoff AND p.usable_at <= cutoff
          AND (p.effective_at IS NULL OR p.effective_at <= cutoff)
        ORDER BY p.version_identity,p.decision_at DESC,p.identity DESC
    )
    SELECT s.version_identity,
           (SELECT min(p.usable_at) FROM __SCHEMA__.index_publication p
            WHERE p.version_identity=s.version_identity AND p.usable_at<=cutoff
              AND p.decision='publish')
    FROM __SCHEMA__.index_snapshot s JOIN decisions p USING(version_identity)
    WHERE s.complete AND p.decision IN ('publish','restore')
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_resolver_fingerprint()
RETURNS text LANGUAGE sql STABLE SET search_path=pg_catalog AS $body$
    SELECT CASE WHEN count(*)=11 THEN encode(sha256(convert_to(
        string_agg(pg_get_functiondef(p.oid),E'\n' ORDER BY p.proname),'UTF8')),'hex') END
    FROM pg_proc p WHERE p.pronamespace=(
        SELECT relnamespace FROM pg_class WHERE oid='__SCHEMA__.index_snapshot'::regclass)
      AND p.proname IN (
        'index_member_names','index_member_clean','index_bounded_names',
        'index_recognized_names','index_official_compatible','index_route_key',
        'index_bounded_route','index_url_decode','index_source_address',
        'index_same_official','index_event_compatible')
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_assert_applicability(target_vid text)
RETURNS void LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $body$
DECLARE resolver text; ready text;
BEGIN
    SELECT resolver_sha256,ready_sha256 INTO resolver,ready
    FROM __SCHEMA__.index_applicability_state WHERE singleton;
    IF resolver IS NULL OR ready IS DISTINCT FROM resolver
       OR resolver IS DISTINCT FROM __SCHEMA__.index_resolver_fingerprint() THEN
        RAISE EXCEPTION 'index_applicability_not_ready';
    END IF;
    IF EXISTS (
        WITH first_publication AS (
            SELECT version_identity,min(usable_at) AS available_at
            FROM __SCHEMA__.index_publication WHERE decision='publish' GROUP BY version_identity
        )
        SELECT FROM __SCHEMA__.index_coverage_event e
        JOIN __SCHEMA__.index_snapshot target ON target.version_identity=target_vid
          AND target.definition_revision='r3'
        JOIN __SCHEMA__.index_primary p ON p.version_identity=target_vid AND p.official_id=e.official_id
        JOIN first_publication source_pub ON source_pub.version_identity=e.directory_version_identity
        JOIN first_publication target_pub ON target_pub.version_identity=target_vid
          AND source_pub.available_at<=target_pub.available_at
        LEFT JOIN __SCHEMA__.index_event_applicability a
          ON a.target_version_identity=target_vid AND a.event_version_identity=e.version_identity
         AND a.event_id=e.event_id AND a.resolver_sha256=resolver
        WHERE a.event_id IS NULL
    ) THEN RAISE EXCEPTION 'index_applicability_projection_missing'; END IF;
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_member_names(m jsonb)
RETURNS text[] LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT coalesce(array_agg(DISTINCT n ORDER BY n),'{}'::text[])
 FROM (SELECT r->>k AS n FROM
   (SELECT m AS r UNION ALL SELECT value FROM
      jsonb_array_elements(coalesce(m->'evidence_records','[]'))) records
   CROSS JOIN unnest(ARRAY['official_name','name','full_name','short_name']) k
 ) names WHERE n IS NOT NULL AND n<>''
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_member_clean(m jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT m IS NOT NULL
   AND coalesce(m->'evidence_conflicts','null') IN ('null','{}','[]')
   AND coalesce(m->'alias_conflicts','null') IN ('null','{}','[]')
   AND NOT EXISTS(SELECT FROM jsonb_array_elements(coalesce(m->'source_conflicts','[]')) c
                  WHERE c->>'field' IS DISTINCT FROM 'category')
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_bounded_names(oid text)
RETURNS text[] LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT CASE oid
 WHEN 'series:csi:930950' THEN ARRAY['偏股基金']
 WHEN 'series:csi:931425' THEN ARRAY['安徽债']
 WHEN 'series:csi:931430' THEN ARRAY['1-5年安徽债']
 WHEN 'series:csi:931435' THEN ARRAY['1-3年安徽债']
 WHEN 'series:csi:H30440' THEN ARRAY['1000材料']
 WHEN 'series:csi:H30442' THEN ARRAY['1000可选']
 WHEN 'series:csi:H30443' THEN ARRAY['1000消费']
 WHEN 'series:csi:H30444' THEN ARRAY['1000医药']
 WHEN 'series:csi:H30446' THEN ARRAY['1000信息']
 WHEN 'series:csi:H30448' THEN ARRAY['1000公用']
 WHEN 'series:sse:000112' THEN ARRAY['上证380通信服务指数','380通信']
 WHEN 'index:joint:932604' THEN ARRAY['中证国证富时中国A股绿色收入指数','A股绿色收入']
 WHEN 'series:csi:932604' THEN ARRAY['中证国证富时中国A股绿色收入指数','A股绿色收入']
 WHEN 'series:cni:932604' THEN ARRAY['中证国证富时中国A股绿色收入指数','A股绿色收入']
 ELSE NULL END
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_recognized_names(m jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT coalesce(m->>'official_name'=ANY(__SCHEMA__.index_bounded_names(m->>'official_id'))
  AND __SCHEMA__.index_member_names(m)<@__SCHEMA__.index_bounded_names(m->>'official_id'),false)
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_official_compatible(a jsonb,b jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $body$
DECLARE k text; bounded boolean;
BEGIN
 IF NOT __SCHEMA__.index_member_clean(a) OR NOT __SCHEMA__.index_member_clean(b)
   OR jsonb_array_length(coalesce(a->'evidence_records','[]'))=0
   OR jsonb_array_length(coalesce(b->'evidence_records','[]'))=0 THEN RETURN false; END IF;
 bounded := __SCHEMA__.index_bounded_names(a->>'official_id') IS NOT NULL;
 IF bounded AND (NOT __SCHEMA__.index_recognized_names(a)
                 OR NOT __SCHEMA__.index_recognized_names(b)) THEN RETURN false; END IF;
 FOREACH k IN ARRAY ARRAY['official_id','series','official_code','aliases',
    'source_official_ids','series_memberships','identity_policy','joint_developers',
    'return_type','currency','market_scope','base_date','base_point','publish_date'] LOOP
  IF coalesce(a->k,'null')<>coalesce(b->k,'null') THEN RETURN false; END IF;
 END LOOP;
 IF NOT (__SCHEMA__.index_member_names(a)&&__SCHEMA__.index_member_names(b)) THEN RETURN false; END IF;
 IF bounded AND coalesce(a->'operator','null')<>coalesce(b->'operator','null') THEN RETURN false; END IF;
 IF coalesce(a->'full_name','null')<>coalesce(b->'full_name','null') AND NOT bounded THEN RETURN false; END IF;
 RETURN true;
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_route_key(r jsonb)
RETURNS jsonb LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT jsonb_build_array(r->>'security_id',CASE WHEN r ? 'quote_channel' THEN r->>'quote_channel' ELSE 'standard' END,
          coalesce(r->'quote_market',r->'market'),r->'quote_category',r->>'instrument')
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_bounded_route(m jsonb,r jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $body$
DECLARE oid text; expected_name text; expected_channel text; expected_market integer;
BEGIN
 oid:=m->>'official_id';
 IF NOT __SCHEMA__.index_member_clean(m) OR NOT __SCHEMA__.index_recognized_names(m)
    OR jsonb_array_length(coalesce(m->'aliases','[]'))<>0 THEN RETURN false; END IF;
 expected_name:=CASE oid
 WHEN 'series:csi:930950' THEN '中证偏股型基金'
 WHEN 'series:csi:931425' THEN '安黴债'
 WHEN 'series:csi:931430' THEN '1-5年安黴债'
 WHEN 'series:csi:931435' THEN '1-3年安黴债'
 WHEN 'series:csi:H30440' THEN '中证1000材料指数'
 WHEN 'series:csi:H30442' THEN '中证1000可选指数'
 WHEN 'series:csi:H30443' THEN '中证1000消费指数'
 WHEN 'series:csi:H30444' THEN '中证1000医药指数'
 WHEN 'series:csi:H30446' THEN '中证1000信息指数'
 WHEN 'series:csi:H30448' THEN '中证1000公用指数'
 WHEN 'series:sse:000112' THEN '380电信'
 WHEN 'index:joint:932604' THEN 'A股绿色收入' ELSE NULL END;
 IF expected_name IS NULL THEN RETURN false; END IF;
 IF oid='index:joint:932604' AND (m->>'identity_policy' IS DISTINCT FROM
   'mdf.index.identity.product-control.20261125.r1' OR m->'source_official_ids' IS DISTINCT FROM
   '["series:csi:932604","series:cni:932604"]'::jsonb) THEN RETURN false; END IF;
 IF m->>'official_code' IS DISTINCT FROM split_part(oid,':',3) THEN RETURN false; END IF;
 expected_channel:=CASE WHEN oid='series:sse:000112' THEN 'standard' ELSE 'exhq' END;
 expected_market:=CASE WHEN oid='series:sse:000112' THEN 1 ELSE 62 END;
 RETURN coalesce(r->>'security_type'='index' AND r->>'name'=expected_name
   AND r->>'quote_channel'=expected_channel
   AND (CASE WHEN r ? 'quote_market' THEN r->>'quote_market' ELSE r->>'market' END)::integer=expected_market
   AND coalesce(r->'quote_category','null')=CASE WHEN expected_channel='standard'
       THEN 'null'::jsonb ELSE '5'::jsonb END
   AND r->>'instrument'=m->>'official_code',false);
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_url_decode(v text)
RETURNS text LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $body$
DECLARE out bytea:=''::bytea; i integer:=1; c text;
BEGIN
 WHILE i<=length(v) LOOP
  c:=substr(v,i,1);
  IF c='%' AND substr(v,i+1,2)~'^[0-9a-fA-F]{2}$' THEN
   out:=out||decode(substr(v,i+1,2),'hex'); i:=i+3;
  ELSE out:=out||convert_to(CASE WHEN c='+' THEN ' ' ELSE c END,'UTF8'); i:=i+1; END IF;
 END LOOP;
 RETURN convert_from(out,'UTF8');
EXCEPTION WHEN character_not_in_repertoire OR untranslatable_character THEN RETURN NULL;
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_source_address(v text)
RETURNS jsonb LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 WITH address AS (SELECT regexp_match(v,'^https://([^/?#]+)([^?#]*)(?:\?([^#]*))?(?:#.*)?$') a),
 pairs AS (SELECT __SCHEMA__.index_url_decode(split_part(p,'=',1)) k,
                  __SCHEMA__.index_url_decode(substr(p,strpos(p,'=')+1)) v
           FROM address CROSS JOIN LATERAL unnest(string_to_array(a[3],'&')) p
           WHERE strpos(p,'=')>0 AND substr(p,strpos(p,'=')+1)<>''),
 query AS (SELECT coalesce(jsonb_agg(jsonb_build_array(k,v) ORDER BY k,v),'[]') q
           FROM pairs WHERE k NOT IN ('page','pageNum','pageSize','rows'))
 SELECT CASE WHEN a IS NOT NULL AND a[1] NOT LIKE '%@%'
             THEN jsonb_build_array(a[1],a[2],q) ELSE NULL END FROM address CROSS JOIN query
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_same_official(a jsonb,b jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $body$
#variable_conflict use_column
DECLARE k text;
BEGIN
 IF a IS NULL OR b IS NULL THEN RETURN false; END IF;
 FOREACH k IN ARRAY ARRAY['official_id','product_identity','source_official_ids',
   'series_memberships','joint_developers','series','official_code','aliases','return_type',
   'currency','market_scope','base_date','base_point','publish_date','full_name'] LOOP
  IF coalesce(a->k,'null')<>coalesce(b->k,'null') THEN RETURN false; END IF;
 END LOOP;
 IF jsonb_array_length(coalesce(a->'evidence_records','[]'))=0
  OR jsonb_array_length(coalesce(b->'evidence_records','[]'))=0
  OR coalesce(a->'alias_conflicts','[]')<>'[]' OR coalesce(b->'alias_conflicts','[]')<>'[]'
  OR NOT (__SCHEMA__.index_member_names(a)&&__SCHEMA__.index_member_names(b)) THEN RETURN false; END IF;
 IF EXISTS(SELECT FROM (SELECT a m UNION ALL SELECT b) members,
    LATERAL jsonb_object_keys(coalesce(m->'evidence_conflicts','{}')) k
    WHERE k NOT IN ('category','index_category','source_category','category_channel'))
  OR EXISTS(SELECT FROM (SELECT a m UNION ALL SELECT b) members,
    LATERAL jsonb_array_elements(coalesce(m->'source_conflicts','[]')) c
    WHERE c->>'field' IS NULL OR c->>'field' NOT IN
       ('category','index_category','source_category','category_channel')) THEN RETURN false; END IF;
 RETURN EXISTS(
  SELECT FROM jsonb_array_elements(a->'evidence_records') old_record,
    jsonb_array_elements(b->'evidence_records') new_record,
    LATERAL jsonb_array_elements(coalesce(old_record->'evidence','[]')) op,
    LATERAL jsonb_array_elements(coalesce(new_record->'evidence','[]')) np
  WHERE op->>'sha256'~'^[a-f0-9]{64}$' AND np->>'sha256'~'^[a-f0-9]{64}$'
   AND coalesce(op->>'locator','')<>'' AND coalesce(np->>'locator','')<>''
   AND __SCHEMA__.index_source_address(op->>'source_url') IS NOT NULL
   AND __SCHEMA__.index_source_address(op->>'source_url')=__SCHEMA__.index_source_address(np->>'source_url')
   AND NOT EXISTS(SELECT FROM unnest(ARRAY['series','code','aliases','return_type',
     'currency','market_scope','base_date','base_point','publish_date','full_name']) k
     WHERE coalesce(old_record->k,'null')<>coalesce(new_record->k,'null'))
   AND __SCHEMA__.index_member_names(old_record)&&__SCHEMA__.index_member_names(new_record)
   AND ((op->>'sha256'=np->>'sha256' AND op->>'locator'=np->>'locator')
    OR (old_record->>'series'=b->>'series' AND
      (old_record->>'code'=b->>'official_code' OR b->'aliases' ? (old_record->>'code'))))
 );
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_event_compatible(e jsonb,target_vid text)
RETURNS boolean LANGUAGE plpgsql STABLE AS $body$
DECLARE original jsonb; current_m jsonb; old_row jsonb; new_row jsonb;
 route jsonb; source_vid text; oid text; sid text; owners text[]; codes text[];
 official_ok boolean; route_ok boolean; frozen boolean;
BEGIN
 source_vid:=e->>'snapshot_id'; oid:=e->>'official_id';
 IF source_vid=target_vid THEN RETURN true; END IF;
 SELECT record INTO original FROM __SCHEMA__.index_primary WHERE version_identity=source_vid AND official_id=oid;
 SELECT record INTO current_m FROM __SCHEMA__.index_primary WHERE version_identity=target_vid AND official_id=oid;
 IF original IS NULL OR current_m IS NULL THEN RETURN false; END IF;
 route:=nullif(e->'route','null'); sid:=route->>'security_id';
 SELECT record INTO new_row FROM __SCHEMA__.index_directory_row WHERE version_identity=target_vid AND security_id=sid;
 SELECT record INTO old_row FROM __SCHEMA__.index_directory_row WHERE version_identity=source_vid AND security_id=sid;
 official_ok:=__SCHEMA__.index_official_compatible(original,current_m);
 IF __SCHEMA__.index_bounded_names(oid) IS NOT NULL AND
   (NOT official_ok OR (route IS NOT NULL AND
       (NOT __SCHEMA__.index_bounded_route(current_m,route) OR
        (new_row IS NOT NULL AND (NOT __SCHEMA__.index_bounded_route(current_m,new_row)
          OR coalesce(new_row->>'current_directory_identity_status','')<>''))))) THEN RETURN false; END IF;
 SELECT array_agg(official_id ORDER BY official_id) INTO owners FROM __SCHEMA__.index_route
 WHERE version_identity=target_vid AND security_id=sid;
 SELECT array_agg(owner.official_id ORDER BY owner.official_id) INTO codes FROM (
  SELECT DISTINCT c.official_id FROM __SCHEMA__.index_code_identity c
   WHERE c.version_identity=target_vid AND c.code=route->>'instrument') owner;

 -- Exact controlled successor preserves every untouched member and route.
 SELECT s.official_header->'identity_resolution'=jsonb_build_object(
   'policy','mdf.index.identity.product-control.20261125.r1',
   'source_snapshot_id',source_vid,'source_content_digest',o.content_sha256)
 INTO frozen FROM __SCHEMA__.index_snapshot s CROSS JOIN __SCHEMA__.index_snapshot o
 WHERE s.version_identity=target_vid AND o.version_identity=source_vid;
 IF coalesce(frozen,false) AND original=current_m
  AND NOT EXISTS(SELECT FROM __SCHEMA__.index_route old_route
    FULL JOIN __SCHEMA__.index_route new_route
     ON new_route.version_identity=target_vid AND old_route.security_id=new_route.security_id
    WHERE old_route.version_identity=source_vid AND old_route.official_id=oid
      AND (new_route.official_id IS DISTINCT FROM oid OR NOT EXISTS(
        SELECT FROM __SCHEMA__.index_directory_row x JOIN __SCHEMA__.index_directory_row y
        ON y.security_id=x.security_id AND y.version_identity=target_vid
        WHERE x.version_identity=source_vid AND x.security_id=old_route.security_id AND x.record=y.record)))
  AND NOT EXISTS(SELECT FROM (SELECT original->>'official_code' c UNION ALL
      SELECT jsonb_array_elements_text(original->'aliases')) keys
     WHERE (SELECT array_agg(owner.official_id ORDER BY owner.official_id) FROM (
       SELECT DISTINCT c.official_id FROM __SCHEMA__.index_code_identity c
        WHERE c.version_identity=source_vid AND c.code=keys.c) owner)
       IS DISTINCT FROM
       (SELECT array_agg(owner.official_id ORDER BY owner.official_id) FROM (
        SELECT DISTINCT c.official_id FROM __SCHEMA__.index_code_identity c
         WHERE c.version_identity=target_vid AND c.code=keys.c) owner))

 THEN RETURN true; END IF;
 -- Ordinary refresh: original source proofs and immutable identity facts.
 IF __SCHEMA__.index_same_official(original,current_m) THEN
  IF e->>'status' NOT IN ('bars','no_bars') THEN RETURN true; END IF;
  route_ok:=route IS NOT NULL AND (route->>'instrument'=current_m->>'official_code'
    OR current_m->'aliases' ? (route->>'instrument'))
    AND (owners IS NULL OR owners=ARRAY[oid]) AND codes=ARRAY[oid];
  IF route_ok AND (new_row IS NULL OR
    (__SCHEMA__.index_route_key(new_row)=__SCHEMA__.index_route_key(route)
      AND coalesce(new_row->>'current_directory_identity_status','')=''
      AND new_row->>'security_type' IN ('index','index_candidate')
      AND ((old_row IS NOT NULL AND __SCHEMA__.index_route_key(old_row)=__SCHEMA__.index_route_key(new_row)
            AND old_row->>'security_type'=new_row->>'security_type' AND old_row->>'name'=new_row->>'name')
       OR new_row->>'name'=route->>'name'
       OR (new_row->>'name'=ANY(__SCHEMA__.index_member_names(current_m))
            AND route->>'name'=ANY(__SCHEMA__.index_member_names(original)))))) THEN RETURN true; END IF;
 END IF;
 IF jsonb_array_length(coalesce(e->'identity_revocations','[]'))>0 THEN RETURN official_ok; END IF;
 IF e->>'status'<>'bars' OR NOT official_ok OR route IS NULL
   OR NOT (route->>'instrument'=current_m->>'official_code' OR current_m->'aliases' ? (route->>'instrument'))
   OR (owners IS NOT NULL AND owners<>ARRAY[oid]) THEN RETURN false; END IF;
 IF new_row IS NOT NULL AND (new_row->>'security_type' IS DISTINCT FROM 'index'
   OR __SCHEMA__.index_route_key(new_row)<>__SCHEMA__.index_route_key(route)
   OR coalesce(new_row->>'current_directory_identity_status','')<>''
   OR (new_row->>'name' IS DISTINCT FROM route->>'name' AND NOT
        (new_row->>'name'=ANY(__SCHEMA__.index_member_names(current_m))
         AND route->>'name'=ANY(__SCHEMA__.index_member_names(original))))) THEN RETURN false; END IF;
 IF owners=ARRAY[oid] AND new_row IS NOT NULL THEN RETURN true; END IF;
 RETURN coalesce(codes=ARRAY[oid] AND EXISTS(
   SELECT FROM jsonb_array_elements(original->'evidence_records') a,
    jsonb_array_elements(current_m->'evidence_records') b
   WHERE a->>'raw_sha256' IS NOT NULL AND a->>'row_locator' IS NOT NULL AND a->>'source_url' IS NOT NULL
    AND jsonb_build_array(a->'series',a->'code',a->'source_url',a->'raw_sha256',a->'row_locator')=
        jsonb_build_array(b->'series',b->'code',b->'source_url',b->'raw_sha256',b->'row_locator')),false);
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_available_text(v timestamptz)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT to_char(v AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS')||
  CASE WHEN extract(microseconds FROM v AT TIME ZONE 'UTC')::bigint % 1000000=0
       THEN '' ELSE '.'||to_char(v AT TIME ZONE 'UTC','US') END||'+00:00'
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_effective_event_ids(
 target_vid text,cutoff timestamptz,coverage_upper text DEFAULT NULL)
RETURNS TABLE(version_identity text,event_id text,directory_version_identity text,
 official_id text,period text,status text,security_id text,checked_at timestamptz,
 available_at timestamptz,quote_channel text,quote_market integer,
 quote_category integer,instrument text)
LANGUAGE plpgsql STABLE AS $body$
#variable_conflict use_column
DECLARE upper_at timestamptz; target_at timestamptz;
BEGIN
 IF target_vid IS NOT NULL THEN PERFORM __SCHEMA__.index_assert_applicability(target_vid); END IF;
 IF EXISTS(SELECT FROM __SCHEMA__.index_coverage_event WHERE event_summary IS NULL) THEN
  RAISE EXCEPTION 'index_event_summary_not_ready'; END IF;
 IF coverage_upper='none' THEN RETURN; END IF;
 SELECT e.available_at INTO target_at FROM __SCHEMA__.index_eligible_snapshots(cutoff) e
 JOIN __SCHEMA__.index_snapshot s USING(version_identity)
 WHERE s.version_identity=target_vid AND s.definition_identity='mdf.market.tdx.index.roster';
 IF coverage_upper IS NOT NULL THEN
  SELECT e.available_at INTO upper_at FROM __SCHEMA__.index_eligible_snapshots(cutoff) e
  JOIN __SCHEMA__.index_snapshot s USING(version_identity)
  WHERE s.version_identity=coverage_upper AND s.definition_identity='mdf.market.tdx.index.kline-coverage';
  IF upper_at IS NULL THEN RAISE EXCEPTION 'index_coverage_snapshot_unavailable'; END IF;
 END IF;
 IF target_at IS NULL THEN RETURN; END IF;
 RETURN QUERY WITH eligible AS MATERIALIZED (
  SELECT e.* FROM __SCHEMA__.index_eligible_snapshots(cutoff) e
 ), candidates AS MATERIALIZED (
  SELECT DISTINCT ON (c.event_id) c.version_identity,c.event_id,c.directory_version_identity,
   c.official_id,c.period,c.status,c.security_id,c.checked_at,c.quote_channel,
   c.quote_market,c.quote_category,c.instrument,e.available_at
  FROM __SCHEMA__.index_coverage_event c JOIN eligible e USING(version_identity)
  JOIN __SCHEMA__.index_event_applicability a
   ON a.target_version_identity=target_vid AND a.event_version_identity=c.version_identity
    AND a.event_id=c.event_id AND a.compatible
  JOIN eligible source ON source.version_identity=c.directory_version_identity
  JOIN __SCHEMA__.index_snapshot s ON s.version_identity=c.directory_version_identity
  WHERE s.definition_identity='mdf.market.tdx.index.roster' AND s.definition_revision='r3'
   AND source.available_at<=target_at
   AND (coverage_upper IS NULL OR (e.available_at,c.version_identity)<=(upper_at,coverage_upper))
  ORDER BY c.event_id,e.available_at,c.version_identity
 ), revokers AS MATERIALIZED (
  SELECT DISTINCT ON (v.record,c.period) v.record rev,c.period,c.checked_at,c.available_at,c.event_id
  FROM candidates c JOIN __SCHEMA__.index_coverage_evidence v
   ON v.version_identity=c.version_identity AND v.event_id=c.event_id
    AND v.evidence_kind='identity_revocations'
  ORDER BY v.record,c.period,c.checked_at DESC,c.available_at DESC,c.event_id DESC
 ), effective AS MATERIALIZED (
  SELECT c.* FROM candidates c LEFT JOIN revokers r ON r.period=c.period
   AND r.rev=jsonb_build_array(c.directory_version_identity,c.official_id,
      c.quote_channel,c.quote_market,c.quote_category,c.instrument)
   AND (r.checked_at,r.available_at,r.event_id)>=(c.checked_at,c.available_at,c.event_id)
  WHERE c.status<>'bars' OR r.rev IS NULL
 )
 SELECT c.version_identity,c.event_id,c.directory_version_identity,c.official_id,
        c.period,c.status,c.security_id,c.checked_at,c.available_at,c.quote_channel,
        c.quote_market,c.quote_category,c.instrument FROM effective c;
END $body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_applicable_events(
 target_vid text,cutoff timestamptz,coverage_upper text DEFAULT NULL)
RETURNS TABLE(version_identity text,event_id text,directory_version_identity text,
 official_id text,period text,status text,security_id text,checked_at timestamptz,
 available_at timestamptz,event jsonb)
LANGUAGE sql STABLE AS $body$
 SELECT c.version_identity,c.event_id,c.directory_version_identity,c.official_id,
  c.period,c.status,c.security_id,c.checked_at,c.available_at,
  e.event_summary||jsonb_build_object('available_at',__SCHEMA__.index_available_text(c.available_at))
 FROM __SCHEMA__.index_effective_event_ids(target_vid,cutoff,coverage_upper) c
 JOIN __SCHEMA__.index_coverage_event e ON e.version_identity=c.version_identity AND e.event_id=c.event_id
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_route_brief(r jsonb)
RETURNS jsonb LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $body$
 SELECT CASE WHEN r IS NULL OR r='null' THEN NULL ELSE jsonb_build_object(
  'security_id',r->'security_id','quote_channel',r->'quote_channel',
  'quote_market',r->'quote_market','quote_category',r->'quote_category',
  'instrument',r->'instrument','name',r->'name') END
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_native_states(
 target_vid text,cutoff timestamptz,coverage_upper text DEFAULT NULL,official_ids text[] DEFAULT NULL)
RETURNS TABLE(official_id text,period text,status text,native_available boolean,native_source text,
 event_version_identity text,event_id text,source_snapshot_id text,checked_at timestamptz,
 available_at timestamptz,positive_version_identity text,positive_event_id text,
 retained_security_id text,retained_observation_ordinal integer,withdrawn boolean)
LANGUAGE sql STABLE AS $body$
 WITH events AS MATERIALIZED (
  SELECT * FROM __SCHEMA__.index_effective_event_ids(target_vid,cutoff,coverage_upper)
 ), blocked AS MATERIALIZED (
  SELECT DISTINCT e.period,v.record->>1 AS official_id,
   CASE WHEN v.record->>2='standard' THEN 'index:'||(v.record->>3)||':'||(v.record->>5)
    ELSE 'tdx-ex:'||(v.record->>3)||':'||(v.record->>4)||':'||(v.record->>5) END security_id
  FROM events e JOIN __SCHEMA__.index_coverage_evidence v ON v.version_identity=e.version_identity
   AND v.event_id=e.event_id AND v.evidence_kind='identity_revocations'
 ), latest AS MATERIALIZED (
  SELECT DISTINCT ON (official_id,period) * FROM events
  ORDER BY official_id,period,checked_at DESC,available_at DESC,event_id DESC
 ), positives AS MATERIALIZED (
  SELECT DISTINCT ON (official_id,period) * FROM events WHERE status='bars'
  ORDER BY official_id,period,checked_at DESC,available_at DESC,event_id DESC
 ), retained AS MATERIALIZED (
  SELECT DISTINCT ON (r.official_id,o.period) r.official_id,o.period,
   o.security_id,o.observation_ordinal
  FROM __SCHEMA__.index_route r JOIN __SCHEMA__.index_quote_observation o
   ON o.version_identity=r.version_identity AND o.security_id=r.security_id
  LEFT JOIN blocked b ON b.security_id=r.security_id AND b.period=o.period
  WHERE r.version_identity=target_vid AND o.observation_kind='quote_observations'
   AND jsonb_array_length(coalesce(o.record->'rows','[]'))>0 AND b.security_id IS NULL
  ORDER BY r.official_id,o.period,r.route_ordinal,o.observation_ordinal
 ), withdrawn AS (SELECT DISTINCT official_id,period FROM blocked)
 SELECT p.official_id,periods.period,coalesce(l.status,'not_sampled'),
  pos.event_id IS NOT NULL OR r.security_id IS NOT NULL,
  CASE WHEN pos.event_id IS NOT NULL THEN 'controlled_probe' WHEN r.security_id IS NOT NULL THEN 'retained_wire' ELSE NULL END,
  l.version_identity,l.event_id,l.directory_version_identity,l.checked_at,l.available_at,
  pos.version_identity,pos.event_id,r.security_id,r.observation_ordinal,w.official_id IS NOT NULL
 FROM __SCHEMA__.index_primary p CROSS JOIN unnest(ARRAY['1d','1w']) periods(period)
 LEFT JOIN latest l ON l.official_id=p.official_id AND l.period=periods.period
 LEFT JOIN positives pos ON pos.official_id=p.official_id AND pos.period=periods.period
 LEFT JOIN retained r ON r.official_id=p.official_id AND r.period=periods.period
 LEFT JOIN withdrawn w ON w.official_id=p.official_id AND w.period=periods.period
 WHERE p.version_identity=target_vid AND (official_ids IS NULL OR p.official_id=ANY(official_ids))
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_resolved_coverage_page(
 target_vid text,cutoff timestamptz,coverage_upper text DEFAULT NULL,official_ids text[] DEFAULT NULL)
RETURNS TABLE(official_id text,period text,status text,native_available boolean,native jsonb)
LANGUAGE sql STABLE AS $body$
 SELECT n.official_id,n.period,n.status,n.native_available,
  jsonb_build_object(
   'status',n.status,'native_available',n.native_available,'native_source',n.native_source,
   'native_evidence_ref',CASE WHEN pos.event_id IS NOT NULL THEN to_jsonb(pos.evidence_ref)
     WHEN retained.security_id IS NOT NULL THEN retained.record-ARRAY(SELECT k FROM jsonb_object_keys(retained.record) k
       WHERE k NOT IN ('wire_sha256','response_sha256')) ELSE NULL END,
   'received_at',last.event_summary->'received_at','available_at',__SCHEMA__.index_available_text(n.available_at),
   'evidence_ref',last.event_summary->'evidence_ref','evidence_root',last.event_summary->'evidence_root',
   'reason',last.event_summary->'reason','event_id',n.event_id,
   'checked_at',last.event_summary->'checked_at','snapshot_id',n.source_snapshot_id,'attempts',NULL,
   'attempted_route',__SCHEMA__.index_route_brief(last.event_summary->'route'),
   'route',__SCHEMA__.index_route_brief(CASE WHEN pos.event_id IS NOT NULL THEN pos.event_summary->'route'
    WHEN retained.security_id IS NOT NULL THEN jsonb_build_object('security_id',r.security_id,'quote_channel',r.quote_channel,
      'quote_market',r.quote_market,'quote_category',r.quote_category,'instrument',r.instrument,'name',r.name)
    WHEN n.withdrawn THEN NULL ELSE last.event_summary->'route' END)
  )
 FROM __SCHEMA__.index_native_states(target_vid,cutoff,coverage_upper,official_ids) n
 LEFT JOIN __SCHEMA__.index_coverage_event last ON last.version_identity=n.event_version_identity AND last.event_id=n.event_id
 LEFT JOIN __SCHEMA__.index_coverage_event pos ON pos.version_identity=n.positive_version_identity AND pos.event_id=n.positive_event_id
 LEFT JOIN __SCHEMA__.index_quote_observation retained ON retained.version_identity=target_vid
  AND retained.security_id=n.retained_security_id AND retained.observation_kind='quote_observations'
  AND retained.observation_ordinal=n.retained_observation_ordinal
 LEFT JOIN __SCHEMA__.index_route r ON r.version_identity=target_vid AND r.official_id=n.official_id AND r.security_id=n.retained_security_id
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_resolved_coverage(
 target_vid text,cutoff timestamptz DEFAULT statement_timestamp(),coverage_upper text DEFAULT NULL)
RETURNS TABLE(official_id text,period text,status text,native_available boolean,native jsonb)
LANGUAGE sql STABLE AS $body$
 SELECT * FROM __SCHEMA__.index_resolved_coverage_page(target_vid,cutoff,coverage_upper,NULL)
$body$;

CREATE OR REPLACE FUNCTION __SCHEMA__.index_resolved_routes(
 target_vid text,cutoff timestamptz DEFAULT statement_timestamp(),coverage_upper text DEFAULT NULL)
RETURNS TABLE(official_id text,security_id text,quote_channel text,quote_market integer,
 quote_category integer,instrument text,name text,tested_periods text[])
LANGUAGE sql STABLE AS $body$
 WITH events AS MATERIALIZED (
  SELECT * FROM __SCHEMA__.index_effective_event_ids(target_vid,cutoff,coverage_upper)
 ), blocked AS MATERIALIZED (
  SELECT DISTINCT e.period,
   CASE WHEN v.record->>2='standard' THEN 'index:'||(v.record->>3)||':'||(v.record->>5)
        ELSE 'tdx-ex:'||(v.record->>3)||':'||(v.record->>4)||':'||(v.record->>5) END security_id
  FROM events e JOIN __SCHEMA__.index_coverage_evidence v ON v.version_identity=e.version_identity
   AND v.event_id=e.event_id AND v.evidence_kind='identity_revocations'
 ), blocked_routes AS (SELECT DISTINCT security_id FROM blocked),
 good AS MATERIALIZED (SELECT DISTINCT official_id,security_id FROM events WHERE status='bars'),
 remaining AS MATERIALIZED (
  SELECT DISTINCT o.security_id FROM __SCHEMA__.index_quote_observation o
  LEFT JOIN blocked b ON b.security_id=o.security_id AND b.period=o.period
  WHERE o.version_identity=target_vid AND o.observation_kind='quote_observations' AND b.security_id IS NULL
 ), incoming AS MATERIALIZED (
  SELECT DISTINCT ON (e.official_id,e.security_id)
   e.official_id,e.security_id,
   CASE WHEN d.security_id IS NOT NULL THEN d.quote_channel ELSE e.quote_channel END quote_channel,
   CASE WHEN d.security_id IS NOT NULL THEN d.quote_market ELSE e.quote_market END quote_market,
   CASE WHEN d.security_id IS NOT NULL THEN d.quote_category ELSE e.quote_category END quote_category,
   coalesce(d.instrument,e.instrument) instrument,
   CASE WHEN d.security_id IS NOT NULL THEN d.name ELSE ev.event_summary#>>'{route,name}' END name
  FROM events e LEFT JOIN __SCHEMA__.index_directory_row d
   ON d.version_identity=target_vid AND d.security_id=e.security_id
  LEFT JOIN __SCHEMA__.index_coverage_event ev ON ev.version_identity=e.version_identity AND ev.event_id=e.event_id
  WHERE e.status='bars' AND NOT EXISTS(SELECT FROM __SCHEMA__.index_route r
    WHERE r.version_identity=target_vid AND r.official_id=e.official_id AND r.security_id=e.security_id)
  ORDER BY e.official_id,e.security_id,e.checked_at,e.available_at,e.event_id
 ), routes AS MATERIALIZED (
  SELECT r.official_id,r.security_id,r.quote_channel,r.quote_market,r.quote_category,r.instrument,r.name
  FROM __SCHEMA__.index_route r
  LEFT JOIN blocked_routes b ON b.security_id=r.security_id
  LEFT JOIN good g ON g.official_id=r.official_id AND g.security_id=r.security_id
  LEFT JOIN remaining o ON o.security_id=r.security_id
  WHERE r.version_identity=target_vid AND (b.security_id IS NULL OR g.security_id IS NOT NULL OR o.security_id IS NOT NULL)
  UNION ALL SELECT * FROM incoming
 ), periods AS MATERIALIZED (
  SELECT p.security_id,p.period FROM __SCHEMA__.index_route_period p
   LEFT JOIN blocked b ON b.security_id=p.security_id AND b.period=p.period
   WHERE p.version_identity=target_vid AND b.security_id IS NULL
  UNION SELECT e.security_id,e.period FROM events e WHERE e.status='bars'
 ), period_groups AS (SELECT security_id,array_agg(period ORDER BY period) periods FROM periods GROUP BY security_id)
 SELECT r.*,coalesce(p.periods,'{}'::text[]) FROM routes r LEFT JOIN period_groups p USING(security_id)
$body$;
