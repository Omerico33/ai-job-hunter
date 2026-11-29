-- 001_initial.sql
-- Initial schema: companies, their aliases, and company exclusions.
--
-- This script is repeatable: every statement uses IF NOT EXISTS, so running it
-- against a database that already contains these objects is a no-op.
-- Note that IF NOT EXISTS does not alter an existing table whose definition
-- differs; structural changes will require a future migration script.

-- A company is identified by a numeric surrogate key.
-- normalized_name is intentionally NOT unique: different companies may share
-- a normalized name, and identity is resolved using additional evidence.
CREATE TABLE IF NOT EXISTS companies (
    company_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name            TEXT NOT NULL,
    normalized_name TEXT NOT NULL
);

-- Alternative names for a company. A normalized alias is unique per company,
-- but the same normalized alias may belong to several companies.
CREATE TABLE IF NOT EXISTS company_aliases (
    alias_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id       BIGINT NOT NULL REFERENCES companies (company_id),
    alias            TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    UNIQUE (company_id, normalized_alias)
);

-- At most one current exclusion per company (company_id is the primary key).
-- A NULL excluded_until represents an indefinite exclusion.
-- Eligibility is derived from the presence of a current, unexpired exclusion;
-- there is deliberately no status enum or is_excluded column.
CREATE TABLE IF NOT EXISTS company_exclusions (
    company_id               BIGINT PRIMARY KEY REFERENCES companies (company_id),
    excluded_at              DATE NOT NULL,
    excluded_until           DATE,
    reason                   TEXT,
    excluded_at_is_estimated BOOLEAN NOT NULL DEFAULT FALSE,
    CHECK (excluded_until IS NULL OR excluded_at <= excluded_until)
);

-- Non-unique lookup indexes for name-based company resolution.
CREATE INDEX IF NOT EXISTS companies_normalized_name_idx
    ON companies (normalized_name);

CREATE INDEX IF NOT EXISTS company_aliases_normalized_alias_idx
    ON company_aliases (normalized_alias);
