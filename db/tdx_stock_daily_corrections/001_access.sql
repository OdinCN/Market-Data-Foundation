-- One row per changed field of an admitted native daily correction.
CREATE OR REPLACE FUNCTION mdf_stock.daily_corrections_at(
    cutoff timestamptz DEFAULT statement_timestamp(),
    target_market integer DEFAULT NULL,
    target_instrument text DEFAULT NULL,
    start_day date DEFAULT NULL,
    end_day date DEFAULT NULL,
    target_field text DEFAULT NULL,
    page_offset integer DEFAULT 0,
    page_limit integer DEFAULT 1000
) RETURNS TABLE(
    market smallint, instrument text, trading_day date, period text, basis text,
    field text, old_value bigint, new_value bigint, unit text,
    old_source text, old_batch_id text, old_digest text,
    old_received_at timestamptz, old_changed_at timestamptz, old_available_at timestamptz,
    new_source text, new_batch_id text, new_digest text,
    new_received_at timestamptz, new_changed_at timestamptz, new_available_at timestamptz,
    available_at timestamptz, reason text
)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF cutoff IS NULL
        OR target_market NOT BETWEEN 0 AND 2
        OR (target_instrument IS NOT NULL AND (
            target_market IS NULL OR target_instrument !~ '^[0-9]{6}$'
        ))
        OR start_day > end_day
        OR target_field NOT IN ('open','high','low','close','volume','amount')
        OR page_offset IS NULL OR page_offset < 0
        OR page_limit IS NULL OR page_limit NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'tdx_stock_daily_correction_parameters' USING ERRCODE='22023';
    END IF;

    RETURN QUERY
    SELECT c.market,c.instrument,c.trading_day,c.period,c.basis,
           v.name,v.before_value,v.after_value,v.native_unit,
           c.old_source,c.old_batch_id,c.old_digest,
           c.old_source_observed_at,c.old_value_changed_at,p.available_at,
           c.source,c.batch_id,c.new_digest,
           c.source_observed_at,c.changed_at,n.available_at,
           greatest(p.available_at,n.available_at),c.reason
    FROM mdf_tdx_daily.bars_daily_corrections c
    JOIN mdf_tdx_daily.p0_visible_batch_publications p
      ON (p.source,p.batch_id)=(c.old_source,c.old_batch_id)
    JOIN mdf_tdx_daily.p0_visible_batch_publications n
      ON (n.source,n.batch_id)=(c.source,c.batch_id)
    CROSS JOIN LATERAL (VALUES
        (1,'open',  c.old_values[1],c.new_values[1],'0.001 CNY'),
        (2,'high',  c.old_values[2],c.new_values[2],'0.001 CNY'),
        (3,'low',   c.old_values[3],c.new_values[3],'0.001 CNY'),
        (4,'close', c.old_values[4],c.new_values[4],'0.001 CNY'),
        (5,'volume',c.old_values[5],c.new_values[5],'hand'),
        (6,'amount',c.old_values[6],c.new_values[6],'0.001 CNY')
    ) v(ordinal,name,before_value,after_value,native_unit)
    WHERE p.available_at <= cutoff AND n.available_at <= cutoff
      AND (target_market IS NULL OR c.market = target_market)
      AND (target_instrument IS NULL OR c.instrument = target_instrument)
      AND (start_day IS NULL OR c.trading_day >= start_day)
      AND (end_day IS NULL OR c.trading_day <= end_day)
      AND (target_field IS NULL OR v.name = target_field)
      AND v.before_value IS DISTINCT FROM v.after_value
    ORDER BY greatest(p.available_at,n.available_at) DESC,c.trading_day DESC,
             c.market,c.instrument COLLATE "C",c.source COLLATE "C",
             c.batch_id COLLATE "C",v.ordinal
    LIMIT page_limit OFFSET page_offset;
END
$$;

REVOKE ALL ON FUNCTION mdf_stock.daily_corrections_at(
    timestamptz,integer,text,date,date,text,integer,integer
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mdf_stock.daily_corrections_at(
    timestamptz,integer,text,date,date,text,integer,integer
) TO odin_dba;
