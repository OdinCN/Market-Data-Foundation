-- Frozen public function contract; synthetic fixture namespace only.
-- Native ETF daily and weekly K-lines through the existing fund reader schema.
CREATE OR REPLACE FUNCTION mdf_fund_fixture.etf_daily_at(
    cutoff timestamptz DEFAULT statement_timestamp(),
    start_day date DEFAULT NULL,
    end_day date DEFAULT NULL,
    selected_market integer DEFAULT NULL,
    code text DEFAULT NULL,
    pinned text DEFAULT NULL
) RETURNS TABLE (
    version_identity text, available_at timestamptz, security_id text,
    market smallint, instrument text, trading_day date,
    open_native bigint, high_native bigint, low_native bigint, close_native bigint,
    volume_native bigint, amount_native bigint,
    native_price_unit text, native_volume_unit text, native_amount_unit text,
    source_event_time text, source text, sdk text, content_digest text
) LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH selected AS MATERIALIZED (
        SELECT DISTINCT ON (b.security_id,b.trading_day)
               b.version_identity,b.ordinal,d.available_at
        FROM mdf_fund_fixture.etf_daily_eligible(cutoff,pinned) d
        JOIN mdf_fund_fixture.etf_daily_bar b USING(version_identity)
        WHERE d.available_at IS NOT NULL
          AND (start_day IS NULL OR b.trading_day>=start_day)
          AND (end_day IS NULL OR b.trading_day<=end_day)
          AND (selected_market IS NULL OR b.market=selected_market)
          AND (code IS NULL OR b.instrument=code)
        ORDER BY b.security_id,b.trading_day,d.available_at DESC,
                 b.version_identity COLLATE "C" DESC,b.ordinal DESC
    )
    SELECT b.version_identity,s.available_at,b.security_id,b.market,b.instrument,b.trading_day,
           b.open,b.high,b.low,b.close,
           CASE WHEN b.volume_native IS NOT NULL OR b.extra::jsonb ? 'volume_native'
                THEN b.volume_native ELSE b.volume END,
           CASE WHEN b.amount_native IS NOT NULL OR b.extra::jsonb ? 'amount_native'
                THEN b.amount_native ELSE b.amount END,
           CASE WHEN v.sdk='go-v1.0.0' THEN '0.001 CNY' END,
           CASE WHEN v.sdk='go-v1.0.0' THEN 'lot' END,
           CASE WHEN v.sdk='go-v1.0.0' THEN '0.001 CNY' END,
           b.extra->>'source_event_time',v.source,v.sdk,v.content_digest
    FROM selected s
    JOIN mdf_fund_fixture.etf_daily_bar b USING(version_identity,ordinal)
    JOIN mdf_fund_fixture.etf_daily_version v USING(version_identity)
    ORDER BY b.trading_day DESC,b.market,b.instrument,b.ordinal
$$;

CREATE OR REPLACE FUNCTION mdf_fund_fixture.etf_weekly_at(
    cutoff timestamptz DEFAULT statement_timestamp(),
    start_day date DEFAULT NULL,
    end_day date DEFAULT NULL,
    selected_market integer DEFAULT NULL,
    code text DEFAULT NULL,
    pinned text DEFAULT NULL
) RETURNS TABLE (
    version_identity text, publication_id text, available_at timestamptz,
    first_available_at timestamptz, market smallint, instrument text, trading_day date,
    week_start date, week_end date, source_native_day date, received_at timestamptz, is_final boolean,
    open_native bigint, high_native bigint, low_native bigint, close_native bigint,
    volume_native bigint, amount_native bigint, native_price_unit text,
    native_volume_unit text, native_amount_unit text, content_digest text,
    received_at_raw text
) LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH selected AS MATERIALIZED (
        SELECT p.version_identity,p.publication_id,p.usable_at
        FROM mdf_fund_fixture.weekly_publication p
        WHERE p.family='etf' AND p.usable_at<=cutoff
          AND (pinned IS NULL OR p.version_identity=pinned)
        ORDER BY p.usable_at DESC,p.version_identity COLLATE "C" DESC,
                 p.decision_at,p.publication_id COLLATE "C"
        LIMIT 1
    )
    SELECT b.version_identity,p.publication_id,p.usable_at,
           COALESCE(prior.usable_at,p.usable_at),b.market,b.instrument,b.trading_day,
           b.week_start,b.week_end,b.source_native_day,b.received_at,b.is_final,
           b.open,b.high,b.low,b.close,b.volume,b.amount,
           '0.001 CNY','lot','0.001 CNY',v.content_digest,b.extra->>'received_at'
    FROM selected p
    JOIN mdf_fund_fixture.weekly_release v ON v.family='etf' AND v.version_identity=p.version_identity
    JOIN mdf_fund_fixture.weekly_bar b ON b.family=v.family AND b.version_identity=v.version_identity
    LEFT JOIN LATERAL (
        SELECT q.usable_at
        FROM mdf_fund_fixture.weekly_bar old
        JOIN mdf_fund_fixture.weekly_publication q USING(family,version_identity)
        WHERE old.family=b.family AND old.market=b.market AND old.instrument=b.instrument
          AND old.trading_day=b.trading_day AND q.usable_at<p.usable_at
          AND (old.open,old.high,old.low,old.close,old.volume,old.amount)
              =(b.open,b.high,b.low,b.close,b.volume,b.amount)
          AND old.extra::jsonb=b.extra::jsonb
        ORDER BY q.usable_at
        LIMIT 1
    ) prior ON true
    WHERE (start_day IS NULL OR b.week_start >= start_day-(extract(isodow FROM start_day)::integer-1))
      AND (end_day IS NULL OR b.week_start <= end_day-(extract(isodow FROM end_day)::integer-1))
      AND (selected_market IS NULL OR b.market=selected_market)
      AND (code IS NULL OR b.instrument=code)
    ORDER BY b.trading_day DESC,b.market,b.instrument,b.ordinal
$$;

REVOKE ALL ON FUNCTION mdf_fund_fixture.etf_daily_at(timestamptz,date,date,integer,text,text),
    mdf_fund_fixture.etf_weekly_at(timestamptz,date,date,integer,text,text) FROM PUBLIC;
