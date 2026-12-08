-- The lineage role can read this stock proof without EXECUTE on the shared
-- evidence helper or SELECT on the underlying evidence table.
CREATE OR REPLACE FUNCTION __SCHEMA__.stock_weekly_commit_at(target_publication text)
RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT __SCHEMA__.kline_visible_at('stock-weekly',c.occurrence,NULL)
    FROM __SCHEMA__.stock_weekly_publication p
    JOIN __SCHEMA__.publications c ON c.identity=p.publication_id
                                  AND c.version_identity=p.version_identity
    JOIN __SCHEMA__.kline_commit_evidence e ON e.family='stock-weekly'
                                           AND e.version_id=c.occurrence
    WHERE p.publication_id=target_publication
      AND (e.committed_at IS NOT NULL OR e.xmin=c.xmin)
      AND c.payload::jsonb#>'{value,stock_weekly_commit_required}'='true'::jsonb
$$;

CREATE OR REPLACE VIEW __SCHEMA__.stock_weekly_visible_publication AS
SELECT p.family,p.version_identity,p.publication_id,p.decision_at,p.usable_at,
       p.usable_at AS logical_usable_at,false AS commit_required
FROM __SCHEMA__.weekly_publication p
LEFT JOIN __SCHEMA__.publications c ON c.identity=p.publication_id
WHERE p.family='stock'
  AND c.payload::jsonb#>'{value,stock_weekly_commit_required}' IS NULL
  AND NOT EXISTS (
      SELECT FROM __SCHEMA__.stock_weekly_publication strict
      WHERE strict.publication_id=p.publication_id
  )
UNION ALL
SELECT p.family,p.version_identity,p.publication_id,c.decision_at,
       greatest(original.usable_at,proof.committed_at,
                (c.payload::jsonb#>>'{value,request,value,effective_at,value}')::timestamptz),
       original.usable_at,true
FROM __SCHEMA__.stock_weekly_publication p
JOIN __SCHEMA__.publications c ON c.identity=p.publication_id
                              AND c.version_identity=p.version_identity
JOIN __SCHEMA__.kline_commit_evidence e ON e.family='stock-weekly'
                                       AND e.version_id=c.occurrence
CROSS JOIN LATERAL (
    SELECT (c.payload::jsonb#>>'{value,usable_at,value}')::timestamptz AS usable_at
) original
CROSS JOIN LATERAL (
    SELECT __SCHEMA__.stock_weekly_commit_at(p.publication_id) AS committed_at
) proof
WHERE c.payload::jsonb#>'{value,stock_weekly_commit_required}'='true'::jsonb
  -- The evidence row's xmin changes upon sealing. The unsealed registration
  -- is admitted only from the same transaction as the canonical occurrence.
  AND (e.committed_at IS NOT NULL OR e.xmin=c.xmin)
  AND original.usable_at>=c.decision_at
  AND proof.committed_at BETWEEN c.decision_at AND statement_timestamp();

CREATE OR REPLACE FUNCTION __SCHEMA__.stock_weekly_facts_at(
    cutoff timestamptz, target_market smallint, target_instrument text,
    start_day date, end_day date, pinned text, page_offset integer, page_limit integer
) RETURNS TABLE(
    version_identity text, snapshot_available_at timestamptz, first_available_at timestamptz,
    ordinal bigint, market smallint, instrument text, trading_day date, week_start date,
    week_end date, source_native_day date, received_at timestamptz, is_final boolean,
    open bigint, high bigint, low bigint, close bigint, volume bigint, amount bigint,
    raw_sha256 text, content_digest text, received_at_raw text
)
LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $$
BEGIN
    IF cutoff IS NULL OR target_market NOT BETWEEN 0 AND 2
        OR target_instrument !~ '^[0-9]{6}$' OR start_day > end_day
        OR page_offset IS NULL OR page_offset < 0
        OR page_limit IS NULL OR page_limit NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'tdx_weekly_facts_parameters' USING ERRCODE='22023';
    END IF;
    RETURN QUERY
    WITH eligible AS (
        SELECT p.family,p.version_identity,p.usable_at,p.commit_required,
               p.decision_at,p.publication_id
        FROM __SCHEMA__.stock_weekly_visible_publication p
        WHERE p.usable_at<=cutoff AND (pinned IS NULL OR p.version_identity=pinned)
          -- The strict projection proves the initial publish. Later canonical
          -- decisions change eligibility without changing the original rows,
          -- version identity, or first-availability provenance.
          AND (NOT p.commit_required OR (
              SELECT d.payload::jsonb#>>'{value,request,value,decision,value}'
              FROM __SCHEMA__.publications d
              WHERE d.version_identity=p.version_identity
                AND d.decision_at<=cutoff
                AND (d.payload::jsonb#>>'{value,usable_at,value}')::timestamptz<=cutoff
                AND (
                    d.payload::jsonb#>>'{value,request,value,effective_at,value}' IS NULL
                    OR (d.payload::jsonb#>>'{value,request,value,effective_at,value}')::timestamptz<=cutoff
                )
              ORDER BY d.decision_at DESC,d.identity DESC LIMIT 1
          ) IN ('publish','restore'))
    ), baseline AS (
        -- Keep a fixed release intact and preserve the legacy snapshot choice.
        SELECT *
        FROM eligible e
        WHERE pinned IS NOT NULL OR NOT e.commit_required
        ORDER BY e.usable_at DESC,e.version_identity COLLATE "C" DESC,
                 e.decision_at,e.publication_id
        LIMIT 1
    ), selected AS (
        SELECT * FROM baseline
        UNION ALL
        -- Strict releases add only the stock weeks they actually contain.
        SELECT * FROM eligible WHERE pinned IS NULL AND commit_required
    ), matching AS (
        SELECT b.*,s.usable_at,r.content_digest,s.commit_required,
               row_number() OVER (
                   PARTITION BY b.market,b.instrument,b.week_start
                   ORDER BY s.usable_at DESC,s.version_identity COLLATE "C" DESC,
                            s.decision_at,s.publication_id,b.trading_day DESC,b.ordinal
               ) AS week_rank
        FROM selected s
        JOIN __SCHEMA__.weekly_release r USING (family,version_identity)
        JOIN __SCHEMA__.weekly_bar b USING (family,version_identity)
        WHERE b.family='stock' AND (target_market IS NULL OR b.market=target_market)
          AND (target_instrument IS NULL OR b.instrument=target_instrument)
          AND (start_day IS NULL OR b.week_start>=date_trunc('week',start_day::timestamp)::date)
          AND (end_day IS NULL OR b.week_start<=date_trunc('week',end_day::timestamp)::date)
    ), page AS MATERIALIZED (
        SELECT *
        FROM matching b
        WHERE pinned IS NOT NULL OR b.week_rank=1
        ORDER BY b.trading_day DESC,b.market,b.instrument COLLATE "C",b.ordinal
        LIMIT page_limit OFFSET page_offset
    )
    SELECT b.version_identity,b.usable_at,coalesce(first.usable_at,b.usable_at),
           b.ordinal,b.market,b.instrument,b.trading_day,b.week_start,b.week_end,
           b.source_native_day,b.received_at,b.is_final,b.open,b.high,b.low,b.close,
           b.volume,b.amount,b.extra->>'raw_sha256',b.content_digest,b.extra->>'received_at'
    FROM page b
    LEFT JOIN LATERAL (
        SELECT p.usable_at
        FROM __SCHEMA__.weekly_bar earlier
        JOIN __SCHEMA__.stock_weekly_visible_publication p USING (family,version_identity)
        WHERE earlier.family='stock' AND earlier.market=b.market
          AND earlier.instrument=b.instrument AND earlier.trading_day=b.trading_day
          AND earlier.extra::jsonb=b.extra::jsonb
          AND (earlier.open,earlier.high,earlier.low,earlier.close,earlier.volume,earlier.amount)
              =(b.open,b.high,b.low,b.close,b.volume,b.amount)
          AND p.usable_at<b.usable_at
          AND CASE WHEN b.commit_required THEN
                  (earlier.week_start,earlier.week_end,earlier.source_native_day,
                   earlier.received_at,earlier.is_final)
                  IS NOT DISTINCT FROM
                  (b.week_start,b.week_end,b.source_native_day,b.received_at,b.is_final)
              ELSE NOT p.commit_required END
        ORDER BY p.usable_at,p.version_identity COLLATE "C",p.decision_at,p.publication_id
        LIMIT 1
    ) first ON true
    ORDER BY b.trading_day DESC,b.market,b.instrument COLLATE "C",b.ordinal;
END
$$;

REVOKE ALL ON FUNCTION __SCHEMA__.stock_weekly_facts_at(
    timestamptz,smallint,text,date,date,text,integer,integer
) FROM PUBLIC;
