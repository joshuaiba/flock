-- 012: merges decided by a rule, and what the classifier is told about an award.
--
-- 1. org_merges.decision_source gains 'rule': a merge pipeline/resolve/rules.py
--    made without a model, because two rows carry the same legal name and
--    USAspending's recipient data ties them together. org_merges.evidence says
--    what tied them. Undo works as for any other merge.
--
-- 2. award_context: facts about an award that its own description leaves out.
--    "CPU HARDWARE" says nothing; that it was ordered under "PURCHASE SIP CUXS
--    SYSTEMS AND/OR SPARES" says it is counter-drone work. Filled by
--    pipeline/extract/context.py from USAspending's award search.
--
-- 3. classifications.body_hash: the hash of the award's own words, without the
--    recipient's name or the context around them. A verdict is out of date when
--    those words change. It used to go stale whenever the full text did, so a
--    merge that renamed a recipient, or any change to the text's layout, would
--    have sent every award back to the model.
--
-- Guarded so a partial manual apply can be re-run, like 004.

ALTER TABLE org_merges DROP CONSTRAINT IF EXISTS org_merges_decision_source_check;
ALTER TABLE org_merges ADD CONSTRAINT org_merges_decision_source_check
    CHECK (decision_source IN ('uei', 'rule', 'agent', 'review'));
ALTER TABLE org_merges ADD COLUMN IF NOT EXISTS evidence jsonb NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS award_context (
    award_id           bigint      PRIMARY KEY REFERENCES awards (id) ON DELETE CASCADE,
    parent_source_id   text,       -- USAspending id of the vehicle it was ordered under
    parent_description text,
    psc                text,       -- product or service code, in words: "UNMANNED AIRCRAFT"
    naics              text,       -- industry, in words
    fetched_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS award_context_parent_idx ON award_context (parent_source_id);

ALTER TABLE classifications ADD COLUMN IF NOT EXISTS body_hash text;

-- Verdicts that were up to date stay so: the text they were given (as the
-- classifier built it until now) still matches the award.
UPDATE classifications c SET body_hash = md5(t.body)
FROM (
    SELECT a.id,
           NULLIF(trim(COALESCE(a.raw_text, a.description)), '') AS body,
           concat_ws(E'\n',
               'Recipient: ' || o.canonical_name,
               CASE WHEN a.kind = 'vehicle' THEN 'Contract vehicle' END,
               NULLIF(trim(COALESCE(a.raw_text, a.description)), '')) AS text
    FROM awards a LEFT JOIN organizations o ON o.id = a.recipient_id
) t
WHERE c.entity_type = 'award' AND c.entity_id = t.id AND c.body_hash IS NULL
  AND c.text_hash = md5(t.text);

UPDATE classifications c SET body_hash = md5(trim(concat_ws(E'\n\n', p.title, p.description)))
FROM opportunities p
WHERE c.entity_type = 'opportunity' AND c.entity_id = p.id AND c.body_hash IS NULL
  AND c.text_hash = md5(concat_ws(E'\n\n', p.title, p.description));

-- A new table: keep the public API roles off it, as 007 to 009 do.
DO $$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('REVOKE ALL ON award_context FROM %I', role_name);
        END IF;
    END LOOP;
END
$$;
