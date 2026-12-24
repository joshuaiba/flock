-- Contracts that have been announced but are not on USAspending yet.
--
-- USAspending publishes Defense contracts about 90 days after signing. Until
-- then an award is known only from a DoD announcement, a SAM.gov award notice
-- or the press. Those sources state a headline value, usually a ceiling or the
-- face value with options, and rarely what was obligated.
--
-- So announced contracts have tables of their own and never enter `awards`:
-- every existing sum, count, flow and signal reads `awards`, so an announced
-- value cannot reach one. `value` must not be summed either: value_type says
-- what each figure is, and they are not the same kind of thing.
--
--   value_type  contract_value  the value of the contract as announced
--               ceiling         the most that may be ordered (IDIQ, "up to")
--               modification    the value of one change to an older contract
--               option          the value of an option exercised or on offer
--               obligated       the source says this sum was obligated
--               unstated        no value was given (SAM.gov notices only)
--
-- One row per announcement per source. Two links keep a contract from showing
-- twice, both recomputed on every run by pipeline.sources.announced.load:
--   duplicate_of   the same contract, told by a better source
--   superseded_by  the USAspending record of it, once there is one
-- Readers use the announced_current view, which leaves both out.

CREATE TABLE announced_awards (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    announced_on    date        NOT NULL,
    awarded_on      date,                  -- when the source states it
    value           numeric(18, 2) CHECK (value > 0),
    value_type      text        NOT NULL CHECK (value_type IN
        ('contract_value', 'ceiling', 'modification', 'option', 'obligated', 'unstated')),
    agency_name     text        NOT NULL,
    description     text        NOT NULL,
    contract_number text,                  -- as written
    contract_keys   text[]      NOT NULL DEFAULT '{}',  -- letters and digits only, every awardee's
    is_modification boolean     NOT NULL DEFAULT false,
    is_autonomy     boolean     NOT NULL DEFAULT false,
    evidence        text        NOT NULL,  -- short verbatim quote the facts were checked against
    title           text,
    url             text        NOT NULL,
    publisher       text        NOT NULL,
    extraction_model text,                 -- NULL when the source was structured
    award_id        bigint REFERENCES awards (id) ON DELETE SET NULL,  -- record of the same number
    superseded_by   bigint REFERENCES awards (id) ON DELETE SET NULL,
    duplicate_of    bigint REFERENCES announced_awards (id) ON DELETE SET NULL,
    article_key     text        NOT NULL,  -- announced_articles.source_id, or the notice
    source          text        NOT NULL,
    source_id       text        NOT NULL,
    fetched_at      timestamptz NOT NULL DEFAULT now(),
    first_seen_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id),
    CHECK ((value IS NULL) = (value_type = 'unstated'))
);
CREATE INDEX announced_awards_day_idx ON announced_awards (announced_on DESC);
CREATE INDEX announced_awards_keys_idx ON announced_awards USING gin (contract_keys);
CREATE INDEX announced_awards_article_idx ON announced_awards (source, article_key);
CREATE INDEX announced_awards_duplicate_idx ON announced_awards (duplicate_of);

-- Who won. A contract shared by several companies is one row above and several
-- here, so its value is never repeated per company. org_id is only ever an
-- organization we already hold: a name that matches none stays a name.
CREATE TABLE announced_award_companies (
    announced_id bigint NOT NULL REFERENCES announced_awards (id) ON DELETE CASCADE,
    position     integer NOT NULL,
    name         text    NOT NULL,
    org_id       bigint REFERENCES organizations (id) ON DELETE SET NULL,
    PRIMARY KEY (announced_id, position)
);
CREATE INDEX announced_award_companies_org_idx ON announced_award_companies (org_id);

-- Articles already read, including those that held no contract, so the nightly
-- run pays for each one once. Facts about the article only, never its text.
CREATE TABLE announced_articles (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    url          text        NOT NULL,
    title        text,
    published_on date,
    text_hash    text        NOT NULL,
    items        integer     NOT NULL,
    source       text        NOT NULL,
    source_id    text        NOT NULL,
    fetched_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id)
);

-- What a reader should see: one row per announced contract that USAspending
-- does not have yet. After 150 days the record has had time to arrive, so an
-- announcement still unmatched is dropped rather than called new.
-- company_org_ids lines up with companies (NULL: not one we hold) and org_ids
-- is the same without repeats or NULLs; both follow organization merges.
CREATE VIEW announced_current WITH (security_invoker = true) AS
SELECT a.id, a.announced_on, a.awarded_on, a.value, a.value_type, a.agency_name, a.description,
       a.contract_number, a.is_modification, a.is_autonomy, a.evidence, a.title, a.url,
       a.publisher, a.award_id, a.first_seen_at,
       c.companies, c.company_org_ids, c.org_ids, cardinality(c.companies) > 1 AS shared,
       ARRAY(SELECT d.url FROM announced_awards d WHERE d.duplicate_of = a.id
             ORDER BY d.announced_on, d.id) AS also_reported
FROM announced_awards a
CROSS JOIN LATERAL (
    SELECT array_agg(x.name ORDER BY x.position) AS companies,
           array_agg(COALESCE(o.merged_into, o.id) ORDER BY x.position) AS company_org_ids,
           COALESCE(array_agg(DISTINCT COALESCE(o.merged_into, o.id))
                    FILTER (WHERE o.id IS NOT NULL), '{}') AS org_ids
    FROM announced_award_companies x LEFT JOIN organizations o ON o.id = x.org_id
    WHERE x.announced_id = a.id
) c
WHERE a.duplicate_of IS NULL AND a.superseded_by IS NULL
  AND a.announced_on > current_date - 150;

-- Keep the tables off a public auto-generated API (see 007).
DO $$
DECLARE
    role_name text;
    rel text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            FOREACH rel IN ARRAY ARRAY['announced_awards', 'announced_award_companies',
                                       'announced_articles', 'announced_current'] LOOP
                EXECUTE format('REVOKE ALL ON %I FROM %I', rel, role_name);
            END LOOP;
        END IF;
    END LOOP;
END
$$;
