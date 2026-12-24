-- Dollars are counted on the day they were obligated.
--
-- An award's `amount` is everything obligated on it so far, but the windows
-- dated all of it by the day the award was signed. Contracts grow by
-- modification: money added this month to a contract signed in 2019 was
-- counted in 2019, and a contract signed eleven months ago brought all it has
-- received since into the month it was signed. Every 30, 90 and 365-day
-- ranking was off by that much.
--
-- award_transactions holds each action on an award (the base award and every
-- modification) with its own date and dollars. It is filled by
-- pipeline.sources.usaspending.transactions, for the awards the classifier
-- kept. An action's amount is negative when it takes money back (a
-- deobligation).
--
-- award_obligations is the one place dollars get their day: one row per award
-- per day, whose amounts always add up to awards.amount.
--   * Each action's dollars fall on its action date.
--   * Whatever the actions do not explain falls on the day the award was
--     signed. For an award whose actions are not loaded that is all of it,
--     which is how every award was counted before; otherwise it is normally 0.
--   * An award always has a row for the day it was signed, even of $0. Other
--     days are there only when money moved.
--
-- What the signals mean now:
--   * Dollars in a window are net obligations made in it: additions less
--     deobligations. A company's can be negative.
--   * An award counts in a window when it was signed in it or money moved on
--     it in it; once, however many actions it had.
--   * "First award", new entrants and stages stay on the day an award was
--     signed: a modification is not a new award.
--   * Award windows end on the newest day in award_obligations, a modification
--     included. Solicitations no longer count: they are current and awards run
--     about 90 days behind, so a single solicitation posted today would have
--     emptied the 30 and 90-day award windows. Solicitation figures have
--     windows of their own (signal_opp_windows), ending on the newest
--     solicitation. Neither anchor is ever after today, as in 009.

CREATE TABLE award_transactions (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    award_id     bigint NOT NULL REFERENCES awards (id) ON DELETE CASCADE,
    action_date  date   NOT NULL,
    amount       numeric(18, 2) NOT NULL,  -- negative: money taken back
    modification text,                     -- '0' is usually the base award
    action_type  text,                     -- FPDS code, e.g. 'C': funding only action
    source       text   NOT NULL,
    source_id    text   NOT NULL,
    fetched_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id)
);
CREATE INDEX award_transactions_award_idx ON award_transactions (award_id, action_date);

-- When an award's actions were last fetched, and its amount at that moment. A
-- different amount since then means there are new actions to fetch.
ALTER TABLE awards
    ADD COLUMN transactions_fetched_at timestamptz,
    ADD COLUMN transactions_amount numeric(18, 2);

CREATE VIEW award_obligations WITH (security_invoker = true) AS
WITH signed AS (
    SELECT a.id AS award_id, COALESCE(a.signed_at, a.fetched_at::date) AS day,
           CASE WHEN a.amount IS NULL THEN 0 ELSE a.amount - COALESCE(t.amount, 0) END AS amount
    FROM awards a
    LEFT JOIN (
        SELECT award_id, sum(amount) AS amount FROM award_transactions GROUP BY award_id
    ) t ON t.award_id = a.id
    WHERE a.kind = 'award'
),
parts AS (
    SELECT award_id, day, amount, true AS signing FROM signed
    UNION ALL
    SELECT t.award_id, t.action_date, t.amount, false
    FROM award_transactions t JOIN awards a ON a.id = t.award_id AND a.kind = 'award'
)
SELECT award_id, day, sum(amount) AS amount
FROM parts
GROUP BY award_id, day
HAVING sum(amount) <> 0 OR bool_or(signing);

-- signal_meta: as_of is the day award windows end on, opps_as_of the day
-- solicitation windows end on. Each is the newest day of its own record not
-- after today; without one, opps_as_of is as_of and as_of is today. The setting
-- flock.signals_as_of pins both for one refresh. As in 009, signal_windows is
-- pointed away from it for a moment so that it can be created again.
CREATE OR REPLACE VIEW signal_windows WITH (security_invoker = true) AS
SELECT w AS window_days, NULL::date AS as_of, NULL::date AS cur_after, NULL::date AS prev_after
FROM unnest(ARRAY[7, 30, 90, 365]) AS w;

DROP MATERIALIZED VIEW signal_daily, signal_solicitations, signal_funding, signal_meta;

CREATE MATERIALIZED VIEW signal_meta AS
SELECT COALESCE(
           NULLIF(current_setting('flock.signals_as_of', true), '')::date,
           (SELECT max(m.day) FROM award_obligations m
            JOIN autonomy_awards a ON a.id = m.award_id WHERE m.day <= current_date),
           current_date
       ) AS as_of,
       COALESCE(
           NULLIF(current_setting('flock.signals_as_of', true), '')::date,
           (SELECT max(day) FROM autonomy_opportunities WHERE day <= current_date),
           (SELECT max(m.day) FROM award_obligations m
            JOIN autonomy_awards a ON a.id = m.award_id WHERE m.day <= current_date),
           current_date
       ) AS opps_as_of,
       now() AS refreshed_at,
       (SELECT count(*) FROM autonomy_awards) AS awards,
       (SELECT count(*) FROM autonomy_opportunities) AS opportunities,
       (SELECT min(day) FROM autonomy_awards) AS first_award_day,
       EXISTS (SELECT 1 FROM awards WHERE source = 'seed') AS sample;

CREATE OR REPLACE VIEW signal_windows WITH (security_invoker = true) AS
SELECT w AS window_days, m.as_of, m.as_of - w AS cur_after, m.as_of - 2 * w AS prev_after
FROM signal_meta m, unnest(ARRAY[7, 30, 90, 365]) AS w;

-- The same windows for solicitations, ending on opps_as_of.
CREATE VIEW signal_opp_windows WITH (security_invoker = true) AS
SELECT w AS window_days, m.opps_as_of AS as_of, m.opps_as_of - w AS cur_after,
       m.opps_as_of - 2 * w AS prev_after
FROM signal_meta m, unnest(ARRAY[7, 30, 90, 365]) AS w;

-- award_obligations for the awards in signal_awards, with what the signals
-- group by. Every windowed dollar is read from here.
CREATE MATERIALIZED VIEW signal_obligations AS
SELECT m.award_id, m.day, m.amount, a.recipient_id, a.agency_id, a.tags
FROM award_obligations m JOIN signal_awards a ON a.id = m.award_id;
CREATE UNIQUE INDEX signal_obligations_key_idx ON signal_obligations (award_id, day);
CREATE INDEX signal_obligations_day_idx ON signal_obligations (day);

-- Signals 1 and 2 (columns as described in 008), read from signal_obligations,
-- with an award counted once per window. A company that won nothing new in the
-- window but was paid more on an older award is in it.
CREATE MATERIALIZED VIEW signal_funding AS
WITH facts AS (
    SELECT m.award_id, m.recipient_id, m.agency_id, m.amount, m.day, s.slice
    FROM signal_obligations m
    CROSS JOIN LATERAL (SELECT '' UNION ALL SELECT unnest(m.tags)) AS s (slice)
),
subjects AS (
    SELECT 'company' AS subject_type, recipient_id AS org_id, slice, award_id, amount, day
    FROM facts WHERE recipient_id IS NOT NULL
    UNION ALL
    SELECT 'agency', agency_id, slice, award_id, amount, day
    FROM facts WHERE agency_id IS NOT NULL
    UNION ALL
    SELECT 'total', NULL, slice, award_id, amount, day FROM facts
),
agg AS (
    SELECT w.window_days, s.subject_type, s.org_id, s.slice,
           COALESCE(sum(s.amount) FILTER (WHERE s.day > w.cur_after), 0) AS amount,
           count(DISTINCT s.award_id) FILTER (WHERE s.day > w.cur_after) AS awards,
           COALESCE(sum(s.amount) FILTER (WHERE s.day <= w.cur_after), 0) AS prev_amount,
           count(DISTINCT s.award_id) FILTER (WHERE s.day <= w.cur_after) AS prev_awards
    FROM subjects s
    JOIN signal_windows w ON s.day > w.prev_after AND s.day <= w.as_of
    GROUP BY w.window_days, s.subject_type, s.org_id, s.slice
),
scored AS (
    SELECT agg.*,
           amount - prev_amount AS delta,
           CASE WHEN prev_amount >= 100000 THEN (amount - prev_amount) / prev_amount END AS pct,
           -- categories ('total' rows with a slice) rank against each other
           CASE WHEN subject_type = 'total' THEN (slice = '')::text ELSE slice END AS peers
    FROM agg
)
SELECT window_days, subject_type, org_id, slice, amount, awards, prev_amount, prev_awards,
       delta, pct,
       CASE WHEN awards > 0 THEN rank() OVER (
           PARTITION BY window_days, subject_type, peers ORDER BY amount DESC
       ) END AS rank,
       CASE WHEN prev_awards > 0 THEN rank() OVER (
           PARTITION BY window_days, subject_type, peers ORDER BY prev_amount DESC
       ) END AS prev_rank,
       CASE WHEN pct IS NOT NULL THEN rank() OVER (
           PARTITION BY window_days, subject_type, peers ORDER BY pct DESC NULLS LAST
       ) END AS pct_rank
FROM scored;
CREATE UNIQUE INDEX signal_funding_key_idx
    ON signal_funding (window_days, subject_type, COALESCE(org_id, 0), slice);

-- Daily series per slice, read from signal_obligations: dollars obligated that
-- day, awards signed or changed that day, solicitations posted that day.
CREATE MATERIALIZED VIEW signal_daily AS
WITH award_days AS (
    SELECT m.day, s.slice, sum(m.amount) AS amount, count(*) AS awards
    FROM signal_obligations m
    CROSS JOIN LATERAL (SELECT '' UNION ALL SELECT unnest(m.tags)) AS s (slice)
    GROUP BY m.day, s.slice
),
opp_days AS (
    SELECT o.day, s.slice, count(*) AS posted
    FROM signal_opportunities o
    CROSS JOIN LATERAL (SELECT '' UNION ALL SELECT unnest(o.tags)) AS s (slice)
    GROUP BY o.day, s.slice
)
SELECT COALESCE(a.day, o.day) AS day, COALESCE(a.slice, o.slice) AS slice,
       COALESCE(a.amount, 0) AS amount, COALESCE(a.awards, 0) AS awards,
       COALESCE(o.posted, 0) AS posted
FROM award_days a FULL OUTER JOIN opp_days o ON o.day = a.day AND o.slice = a.slice;
CREATE UNIQUE INDEX signal_daily_key_idx ON signal_daily (slice, day);

-- Signals 5 and 7, the demand side (columns as described in 008), over the
-- solicitations' own windows.
CREATE MATERIALIZED VIEW signal_solicitations AS
WITH facts AS (
    SELECT o.agency_id, o.day, o.closes_at::date AS closes, s.slice
    FROM signal_opportunities o
    CROSS JOIN LATERAL (SELECT '' UNION ALL SELECT unnest(o.tags)) AS s (slice)
),
subjects AS (
    SELECT 'agency' AS subject_type, agency_id AS org_id, slice, day, closes
    FROM facts WHERE agency_id IS NOT NULL
    UNION ALL
    SELECT 'total', NULL, slice, day, closes FROM facts
)
SELECT w.window_days, s.subject_type, s.org_id, s.slice,
       count(*) FILTER (WHERE s.day > w.cur_after AND s.day <= w.as_of) AS posted,
       count(*) FILTER (WHERE s.day > w.prev_after AND s.day <= w.cur_after) AS prev_posted,
       count(*) FILTER (
           WHERE s.day <= w.as_of AND (s.closes IS NULL OR s.closes >= w.as_of)
       ) AS open,
       count(*) FILTER (
           WHERE s.day <= w.cur_after AND (s.closes IS NULL OR s.closes >= w.cur_after)
       ) AS prev_open
FROM subjects s CROSS JOIN signal_opp_windows w
GROUP BY w.window_days, s.subject_type, s.org_id, s.slice;
CREATE UNIQUE INDEX signal_solicitations_key_idx
    ON signal_solicitations (window_days, subject_type, COALESCE(org_id, 0), slice);

-- Keep the public API roles off the new relations (see the note in 007).
DO $$
DECLARE
    role_name text;
    rel text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            FOREACH rel IN ARRAY ARRAY[
                'award_transactions', 'award_obligations', 'signal_windows', 'signal_meta',
                'signal_opp_windows', 'signal_obligations', 'signal_funding',
                'signal_solicitations', 'signal_daily'
            ] LOOP
                EXECUTE format('REVOKE ALL ON %I FROM %I', rel, role_name);
            END LOOP;
        END IF;
    END LOOP;
END
$$;
