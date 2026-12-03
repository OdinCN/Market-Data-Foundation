CREATE OR REPLACE FUNCTION __PUBLIC__.days_at(
    start_day date,
    end_day date DEFAULT NULL,
    as_of timestamptz DEFAULT statement_timestamp()
) RETURNS TABLE (
    day date,
    is_open boolean,
    reason text,
    evidence_state text,
    publication_year integer,
    source text,
    available_at timestamptz
) LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    through_day date := COALESCE(end_day, start_day);
BEGIN
    IF start_day IS NULL OR as_of IS NULL OR start_day < DATE '1990-01-01'
       OR start_day > through_day OR through_day > DATE '2100-12-31' THEN
        RAISE EXCEPTION 'calendar_day_query_range' USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    WITH latest AS MATERIALIZED (
        SELECT DISTINCT ON (p.year) p.year, p.available_at, p.holidays, p.evidence
        FROM __SOURCE__.p0_trading_calendar p
        WHERE p.year BETWEEN extract(year FROM start_day)::integer
                         AND least(extract(year FROM through_day)::integer + 1, 2100)
          AND p.available_at <= as_of
        ORDER BY p.year, p.available_at DESC
    ), official AS MATERIALIZED (
        SELECT p.*, p.evidence->>'source' AS authority
        FROM latest p
        WHERE p.evidence->>'source' IN ('state_council_holiday_notice', 'sse_annual_notice')
    ), changes AS (
        SELECT s.key::date AS local_day, p.year, s.value::boolean AS opened, false AS spill
        FROM official p
        CROSS JOIN LATERAL jsonb_each(p.evidence->'supplement_days') s
        UNION ALL
        SELECT holiday.local_day, p.year, false, true
        FROM official p
        CROSS JOIN LATERAL unnest(p.holidays) holiday(local_day)
        WHERE extract(year FROM holiday.local_day) < p.year
    ), day_owner AS (
        SELECT DISTINCT ON (c.local_day) c.local_day, c.year, c.opened
        FROM changes c
        WHERE c.local_day BETWEEN start_day AND through_day
        ORDER BY c.local_day, c.year DESC, c.spill DESC
    ), dates AS (
        SELECT (start_day + n) AS local_day
        FROM generate_series(0, through_day-start_day) AS series(n)
    ), schedule AS (
        SELECT d.local_day, p.year, p.available_at, p.authority, p.evidence,
               CASE WHEN c.local_day IS NOT NULL THEN c.opened
                    WHEN p.year IS NOT NULL THEN
                        extract(isodow FROM d.local_day) <= 5
                        AND NOT (d.local_day = ANY(p.holidays))
               END AS opened
        FROM dates d
        LEFT JOIN day_owner c USING (local_day)
        LEFT JOIN official p ON p.year=coalesce(c.year, extract(year FROM d.local_day)::integer)
    )
    SELECT s.local_day, s.opened,
           CASE
               WHEN s.opened IS NULL THEN 'UNPUBLISHED_YEAR'
               WHEN s.evidence->'supplement_days' ? to_char(s.local_day, 'YYYY-MM-DD')
                   THEN 'EXCHANGE_SUPPLEMENT'
               WHEN s.opened THEN 'OPEN_SESSION'
               WHEN h.names IS NOT NULL THEN h.names
               WHEN extract(isodow FROM s.local_day) >= 6 THEN 'WEEKEND_WITHIN_PUBLISHED_YEAR'
               ELSE 'OFFICIAL_CLOSURE'
           END,
           CASE s.authority
               WHEN 'sse_annual_notice' THEN 'EXCHANGE_CONFIRMED'
               WHEN 'state_council_holiday_notice' THEN 'PREARRANGED'
               ELSE 'MISSING'
           END,
           s.year, s.authority, s.available_at
    FROM schedule s
    LEFT JOIN LATERAL (
        SELECT string_agg(h.name, '、' ORDER BY h.position) AS names
        FROM jsonb_each(s.evidence->'holiday_windows') WITH ORDINALITY AS h(name, bounds, position)
        WHERE to_char(s.local_day, 'YYYY-MM-DD') BETWEEN h.bounds->>0 AND h.bounds->>1
    ) h ON true
    ORDER BY s.local_day;
END
$$;

REVOKE ALL ON FUNCTION __PUBLIC__.days_at(date,date,timestamptz) FROM PUBLIC;

COMMENT ON FUNCTION __PUBLIC__.days_at(date,date,timestamptz) IS
'统一 A 股逐日官方安排。缺失状态用 NULL。历史成交核验见 R5 交易日历查询 API。';
