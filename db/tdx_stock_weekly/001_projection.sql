-- The retained stock columns are compatible with the existing lineage reader.
CREATE TABLE IF NOT EXISTS __SCHEMA__.weekly_release (
    family text NOT NULL CHECK (family = 'stock'),
    version_identity text COLLATE "C" NOT NULL,
    content_digest text NOT NULL,
    provenance jsonb NOT NULL,
    row_count bigint NOT NULL,
    PRIMARY KEY (family,version_identity)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.weekly_bar (
    family text NOT NULL,
    version_identity text COLLATE "C" NOT NULL,
    ordinal bigint NOT NULL,
    market smallint NOT NULL CHECK (market BETWEEN 0 AND 2),
    instrument text COLLATE "C" NOT NULL,
    trading_day date NOT NULL,
    week_start date NOT NULL,
    week_end date NOT NULL,
    source_native_day date,
    received_at timestamptz,
    is_final boolean,
    open bigint NOT NULL,
    high bigint NOT NULL,
    low bigint NOT NULL,
    close bigint NOT NULL,
    volume bigint NOT NULL,
    amount bigint NOT NULL,
    categories text[] NOT NULL,
    extra json NOT NULL,
    PRIMARY KEY (family,version_identity,ordinal),
    FOREIGN KEY (family,version_identity)
        REFERENCES __SCHEMA__.weekly_release (family,version_identity)
);

CREATE INDEX IF NOT EXISTS stock_weekly_bar_version_symbol_week
ON __SCHEMA__.weekly_bar (version_identity,market,instrument,week_start) WHERE family='stock';
CREATE INDEX IF NOT EXISTS stock_weekly_bar_first_value
ON __SCHEMA__.weekly_bar (market,instrument,trading_day) WHERE family='stock';

CREATE TABLE IF NOT EXISTS __SCHEMA__.weekly_publication (
    family text NOT NULL CHECK (family = 'stock'),
    version_identity text COLLATE "C" NOT NULL,
    publication_id text COLLATE "C" NOT NULL,
    decision_at timestamptz NOT NULL,
    usable_at timestamptz NOT NULL,
    usable_iso text NOT NULL,
    PRIMARY KEY (family,publication_id),
    FOREIGN KEY (family,version_identity)
        REFERENCES __SCHEMA__.weekly_release (family,version_identity)
);

-- Legacy readers continue to see only legacy releases. The marker identifies
-- the canonical occurrence independently of the existence of evidence.
CREATE TABLE IF NOT EXISTS __SCHEMA__.stock_weekly_publication (
    family text NOT NULL CHECK (family = 'stock'),
    version_identity text COLLATE "C" NOT NULL,
    publication_id text COLLATE "C" NOT NULL REFERENCES __SCHEMA__.publications(identity),
    PRIMARY KEY (publication_id),
    FOREIGN KEY (family,version_identity)
        REFERENCES __SCHEMA__.weekly_release (family,version_identity)
);

CREATE OR REPLACE FUNCTION __SCHEMA__.stock_weekly_guard_legacy()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF NEW.family='stock' AND (
        EXISTS (
            SELECT FROM __SCHEMA__.publications c
            WHERE c.identity=NEW.publication_id
              AND c.payload::jsonb#>'{value,stock_weekly_commit_required}' IS NOT NULL
        ) OR EXISTS (
            SELECT FROM __SCHEMA__.stock_weekly_publication strict
            WHERE strict.publication_id=NEW.publication_id
        )
    ) THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE TRIGGER stock_weekly_guard_legacy
BEFORE INSERT OR UPDATE ON __SCHEMA__.weekly_publication
FOR EACH ROW WHEN (NEW.family='stock')
EXECUTE FUNCTION __SCHEMA__.stock_weekly_guard_legacy();

CREATE OR REPLACE FUNCTION __SCHEMA__.stock_weekly_project(p_id text)
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE
    version_id text;
    content_digest text;
    original bytea;
    document json;
    published_rows json;
BEGIN
    SELECT c.version_identity, bytes.digest, bytes.payload
      INTO STRICT version_id, content_digest, original
    FROM __SCHEMA__.publications c
    JOIN __SCHEMA__.records r ON r.kind='DatasetVersion' AND r.revision=''
                            AND r.identity=c.version_identity
    JOIN __SCHEMA__.contents bytes ON bytes.version_identity=r.identity
    WHERE c.identity=p_id
      AND c.payload::jsonb#>'{value,stock_weekly_commit_required}'='true'::jsonb
      AND c.payload::jsonb#>>'{value,request,value,decision,value}'='publish'
      AND r.payload::jsonb#>>'{value,definition,value,identity}'='mdf.market.tdx.stock.weekly.native'
      AND r.payload::jsonb#>>'{value,definition,value,revision}'='r1'
      AND r.payload::jsonb#>>'{value,content_digest}'=bytes.digest;
    IF encode(sha256(original),'hex') IS DISTINCT FROM content_digest THEN
        RAISE EXCEPTION 'stock_weekly_content_digest';
    END IF;
    document := convert_from(original,'UTF8')::json;
    published_rows := document->'rows';

    -- A provisioned ledger can already have a release projection trigger.
    INSERT INTO __SCHEMA__.weekly_release
        (family,version_identity,content_digest,provenance,row_count)
    VALUES ('stock',version_id,content_digest,
            jsonb_build_object('native_context',coalesce(document#>'{provenance,native_context}', '{}'::json)::jsonb),
            json_array_length(published_rows))
    ON CONFLICT DO NOTHING;
    IF FOUND THEN
        INSERT INTO __SCHEMA__.weekly_bar (
            family,version_identity,ordinal,market,instrument,trading_day,
            week_start,week_end,source_native_day,received_at,is_final,
            open,high,low,close,volume,amount,categories,extra
        )
        SELECT 'stock',version_id,item.ordinal,b.market,b.instrument,b.trading_day,
               date_trunc('week',b.trading_day::timestamp)::date,
               coalesce(b.week_end,b.trading_day),b.source_trading_day,b.received_at,
               coalesce(b.is_final,b.is_complete,false),
               b.open,b.high,b.low,b.close,b.volume,b.amount,ARRAY[]::text[],
               (item.value::jsonb - ARRAY['market','instrument','trading_day',
                    'open','high','low','close','volume','amount'])::json
        FROM json_array_elements(published_rows) WITH ORDINALITY AS item(value,ordinal)
        CROSS JOIN LATERAL json_to_record(item.value) AS b(
            market smallint,instrument text,trading_day date,week_end date,
            source_trading_day date,received_at timestamptz,is_final boolean,
            is_complete boolean,open bigint,high bigint,low bigint,close bigint,
            volume bigint,amount bigint
        );
    ELSIF NOT EXISTS (
        SELECT FROM __SCHEMA__.weekly_release r
        WHERE r.family='stock' AND r.version_identity=version_id
          AND r.content_digest=encode(sha256(original),'hex')
          AND r.row_count=json_array_length(published_rows)
    ) THEN
        RAISE EXCEPTION 'stock_weekly_release_conflict';
    END IF;

    INSERT INTO __SCHEMA__.stock_weekly_publication (family,version_identity,publication_id)
    VALUES ('stock',version_id,p_id);
END
$$;

REVOKE ALL ON FUNCTION __SCHEMA__.stock_weekly_project(text) FROM PUBLIC;
