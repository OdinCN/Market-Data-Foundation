-- Synthetic backing relations for the inspected public ETF SQL contract.
CREATE SCHEMA mdf_fund_fixture;
CREATE SCHEMA mdf_calendar;
CREATE TABLE mdf_fund_fixture.etf_daily_version (
    version_identity text PRIMARY KEY,available_at timestamptz,source text,
    sdk text,content_digest text
);
CREATE TABLE mdf_fund_fixture.etf_daily_bar (
    version_identity text,ordinal int,security_id text,market smallint,instrument text,
    trading_day date,open bigint,high bigint,low bigint,close bigint,volume bigint,
    amount bigint,volume_native bigint,amount_native bigint,extra jsonb DEFAULT '{}'
);
CREATE FUNCTION mdf_fund_fixture.etf_daily_eligible(cutoff timestamptz,pinned text)
RETURNS TABLE(version_identity text,available_at timestamptz)
LANGUAGE sql STABLE AS $$
 SELECT version_identity,available_at FROM mdf_fund_fixture.etf_daily_version v
 WHERE v.available_at<=cutoff AND (pinned IS NULL OR v.version_identity=pinned)
$$;
CREATE TABLE mdf_fund_fixture.weekly_publication (
 family text,version_identity text,publication_id text,usable_at timestamptz,
 decision_at timestamptz
);
CREATE TABLE mdf_fund_fixture.weekly_release (
 family text,version_identity text,content_digest text
);
CREATE TABLE mdf_fund_fixture.weekly_bar (
 family text,version_identity text,ordinal int,market smallint,instrument text,
 trading_day date,week_start date,week_end date,source_native_day date,
 received_at timestamptz,is_final boolean,open bigint,high bigint,low bigint,
 close bigint,volume bigint,amount bigint,extra jsonb DEFAULT '{}'
);
CREATE TABLE mdf_fund_fixture.directory_release (version_identity text,available_at timestamptz);
CREATE TABLE mdf_fund_fixture.directory_member (
 version_identity text,market smallint,instrument text,name text,category text,fund_type text
);
CREATE FUNCTION mdf_fund_fixture.release_at(cutoff timestamptz,pinned text)
RETURNS TABLE(version_identity text,available_at timestamptz) LANGUAGE plpgsql STABLE AS $$
BEGIN
 RETURN QUERY SELECT r.* FROM mdf_fund_fixture.directory_release r
 WHERE r.available_at<=cutoff AND (pinned IS NULL OR r.version_identity=pinned)
 ORDER BY r.available_at DESC,r.version_identity DESC LIMIT 1;
 IF pinned IS NOT NULL AND NOT FOUND THEN
  RAISE EXCEPTION 'tdx_etf_version_unavailable';
 END IF;
END $$;
CREATE FUNCTION mdf_fund_fixture.members_at(cutoff timestamptz,pinned text)
RETURNS TABLE(market smallint,instrument text,name text,category text,fund_type text)
LANGUAGE sql STABLE AS $$
 SELECT m.market,m.instrument,m.name,m.category,m.fund_type
 FROM mdf_fund_fixture.release_at(cutoff,pinned) r
 JOIN mdf_fund_fixture.directory_member m USING(version_identity)
$$;
CREATE TABLE mdf_calendar.fixture_day (
 day date,is_open boolean,available_at timestamptz,reason text
);
CREATE FUNCTION mdf_calendar.days_at(first_day date,last_day date,cutoff timestamptz)
RETURNS TABLE(day date,is_open boolean,available_at timestamptz,reason text)
LANGUAGE sql STABLE AS $$
 SELECT d::date,c.is_open,c.available_at,coalesce(c.reason,'UNPUBLISHED_YEAR')
 FROM generate_series(first_day,last_day,interval '1 day') d
 LEFT JOIN LATERAL (SELECT c.* FROM mdf_calendar.fixture_day c
 WHERE c.day=d::date AND c.available_at<=cutoff
 ORDER BY available_at DESC LIMIT 1) c ON true
$$;
