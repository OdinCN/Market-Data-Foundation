CREATE OR REPLACE FUNCTION mdf_stock.weekly_at(
    cutoff timestamptz DEFAULT statement_timestamp(),
    target_market integer DEFAULT NULL,
    target_instrument text DEFAULT NULL,
    start_day date DEFAULT NULL,
    end_day date DEFAULT NULL,
    pinned text DEFAULT NULL,
    page_offset integer DEFAULT 0,
    page_limit integer DEFAULT 1000
) RETURNS TABLE(
    version_identity text, snapshot_available_at timestamptz, first_available_at timestamptz,
    ordinal bigint, market smallint, instrument text, trading_day date, week_start date,
    week_end date, source_trading_day date, received_at timestamptz, is_final boolean,
    open_native bigint, high_native bigint, low_native bigint, close_native bigint,
    native_price_unit text, volume_native bigint, native_volume_unit text,
    amount_native bigint, native_amount_unit text, raw_sha256 text, content_digest text,
    received_at_raw text
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT r.version_identity,r.snapshot_available_at,r.first_available_at,
           r.ordinal,r.market,r.instrument,r.trading_day,r.week_start,r.week_end,
           r.source_native_day,r.received_at,r.is_final,r.open,r.high,r.low,r.close,
           '0.001 CNY',r.volume,'lot',r.amount,'0.001 CNY',r.raw_sha256,r.content_digest,
           r.received_at_raw
    FROM __SCHEMA__.stock_weekly_facts_at(
        cutoff,target_market::smallint,target_instrument,start_day,end_day,
        pinned,page_offset,page_limit
    ) r
$$;

REVOKE ALL ON FUNCTION mdf_stock.weekly_at(
    timestamptz,integer,text,date,date,text,integer,integer
) FROM PUBLIC;
