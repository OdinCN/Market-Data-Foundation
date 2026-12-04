ALTER TABLE {s}.revisions ADD COLUMN policy_effective_date date;
ALTER TABLE {s}.revisions ADD COLUMN semantic_identity text;

UPDATE {s}.revisions
SET semantic_identity=provider_extra->>'semantic_identity'
WHERE jsonb_typeof(provider_extra->'semantic_identity')='string';

WITH candidate_dates AS (
    SELECT r.series_id,r.observation_date,r.revision,
        r.provider_extra->>'policy_effective_date' AS date_text
    FROM {s}.revisions r JOIN {s}.batches b USING (batch_id)
    WHERE b.origin='federal_reserve_board'
      AND r.series_id IN ('DFEDTARL','DFEDTARU')
), extracted AS (
    SELECT series_id,observation_date,revision,date_text,
        CASE WHEN date_text ~ '^[1-9][0-9]{3}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$'
        THEN make_date(substring(date_text,1,4)::integer,substring(date_text,6,2)::integer,1)
             + (substring(date_text,9,2)::integer - 1)
        END AS effective_date
    FROM candidate_dates
)
UPDATE {s}.revisions r
SET policy_effective_date=p.effective_date
FROM extracted p
WHERE (r.series_id,r.observation_date,r.revision)=(p.series_id,p.observation_date,p.revision)
  AND p.effective_date <= r.observation_date
  AND to_char(p.effective_date,'YYYY-MM-DD')=p.date_text;
