-- One calendar for all of gold, for consumers that relate metrics to a shared date table. See docs/gold.md#calendar.
-- It runs without gaps from 1 January of the first year any metric has a day to the end of the present year, with the
-- labels and sort keys the metric views repeat. Coverage differs between sources and stays with the metrics.
--
-- The first day is that of gold.anki_created_day and gold.vault_dated_day, the longest of the covered days; the
-- earliest card creation is read directly, which is much cheaper than through the former.
CREATE OR REPLACE VIEW gold.calendar AS
WITH data AS (
    SELECT LEAST((SELECT min(day) FROM gold.anki_day),
                 (SELECT silver.anki_day(min(k.created_at), min(o.rollover_hour))
                  FROM silver.card_current k CROSS JOIN silver.anki_collection_current o
                  WHERE k.card_key > 0 AND k.created_at IS NOT NULL),
                 (SELECT min(day) FROM gold.vault_dated_day)) AS first_day,
           GREATEST((SELECT max(day) FROM gold.anki_day), (SELECT max(day) FROM gold.vault_dated_day)) AS last_day
), bounds AS (
    SELECT date_trunc('year', first_day::timestamp)::date AS first_day,
           (date_trunc('year', GREATEST(current_date, last_day)::timestamp) + interval '1 year - 1 day')::date AS last_day
    FROM data
)
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.is_weekend, d.week_label,
       d.week_sort, d.month_label, d.month_sort, d.quarter_label, d.quarter_sort, d.year_label, d.year_sort
FROM bounds b
JOIN silver.dim_date d ON d.date_day BETWEEN b.first_day AND b.last_day;
COMMENT ON VIEW gold.calendar IS 'One row per day, without gaps, from the first year of any metric to the end of this year.';

SELECT gold.grant_readers();
