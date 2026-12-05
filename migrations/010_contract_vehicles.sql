-- Contract vehicles and their ceilings.
--
-- The big numbers in defense contracting are ceilings on vehicles: an IDIQ, a
-- BOA or a BPA that fixes terms and a maximum, under which delivery orders are
-- then placed. USAspending files a vehicle as an "IDV" with no obligation of
-- its own; the dollars are on its orders. Until now the pipeline fetched only
-- the orders, so Anduril's ten-year, $20B enterprise contract appeared as a
-- handful of unrelated orders, the largest a few hundred million.
--
-- A vehicle is stored in `awards` with kind = 'vehicle', so the classifier,
-- its taggings and organization merges handle it like any other award. Its
-- `amount` stays NULL (nothing is obligated on the vehicle itself); what it
-- carries is:
--   ceiling   the most that may be ordered under it (USAspending's
--             base_and_all_options)
--   ordered   what its orders have obligated so far
--   orders    how many orders there are
--   ends_at   the last day of its ordering period
--   shared    true when it is one of several awards of the same vehicle, so
--             its ceiling is the program's, not this awardee's alone
-- All but ends_at come from USAspending's award-detail pages, one request per
-- vehicle, fetched by pipeline.sources.usaspending.vehicles for the vehicles
-- the classifier kept.
--
-- Vehicles are kept out of every dollar and award count: the autonomy_awards
-- view (and so every signal view built from it) and the API's own award
-- queries read kind = 'award' only. A ceiling is a promise, not money paid.

ALTER TABLE awards
    ADD COLUMN kind text NOT NULL DEFAULT 'award' CHECK (kind IN ('award', 'vehicle')),
    ADD COLUMN ceiling numeric(18, 2),
    ADD COLUMN ordered numeric(18, 2),
    ADD COLUMN orders integer,
    ADD COLUMN ends_at date,
    ADD COLUMN shared boolean,
    ADD COLUMN detail_fetched_at timestamptz;

CREATE INDEX awards_vehicle_idx ON awards (ceiling DESC NULLS LAST) WHERE kind = 'vehicle';

-- The same view as 007, with vehicles left out. (Same columns in the same
-- order, so it can be replaced in place and the signal views keep working.)
CREATE OR REPLACE VIEW autonomy_awards WITH (security_invoker = true) AS
SELECT a.id, a.recipient_id, a.agency_id, a.amount, a.description, a.url, a.opportunity_id,
       a.source, a.source_id, a.fetched_at, a.first_seen_at,
       COALESCE(a.signed_at, a.fetched_at::date) AS day,
       ARRAY(
           SELECT g.slug FROM taggings t JOIN tags g ON g.id = t.tag_id
           WHERE t.entity_type = 'award' AND t.entity_id = a.id AND g.slug <> 'autonomy'
           ORDER BY g.slug
       ) AS tags,
       CASE
           WHEN a.description ~* '\yphase\s*(ii|2)\y' THEN 'phase_2'
           WHEN a.description ~* '\yphase\s*(i|1)\y' THEN 'phase_1'
           WHEN a.description ~* '\y(production|full[- ]rate|lrip|low[- ]rate initial|procure)'
               THEN 'production'
       END AS stage
FROM awards a
WHERE a.kind = 'award'
  AND EXISTS (
    SELECT 1 FROM taggings t JOIN tags g ON g.id = t.tag_id
    WHERE t.entity_type = 'award' AND t.entity_id = a.id AND g.slug = 'autonomy'
);
