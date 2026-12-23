-- 003_jobs_and_csv_datasets.sql
-- Persistent jobs, their source-specific identities, and imported CSV datasets.
--
-- Jobs are permanent: nothing here cascades, and an import never deletes one.
-- Whether a job is currently offered by a CSV source is not stored on the job;
-- it is derived from active_csv_datasets -> csv_dataset_jobs.
--
-- Later features (evaluations, verification, recommendations, feedback, search
-- progress) reference jobs.job_id from their own tables. An evaluation records
-- the content_hash it was made for, so changed content is detected by comparing
-- hashes and no earlier record has to be erased.
--
-- This script is repeatable, but it is normally applied exactly once by
-- job_hunter.migrations, which verifies the resulting schema.

-- The latest known data of each job. Every text comes from an external source
-- and is untrusted. Only job_url is mandatory.
CREATE TABLE IF NOT EXISTS jobs (
    job_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    title              TEXT,
    -- The employer as written by the source. company_id is the resolved
    -- identity; it is set by a separate step, never by an import.
    company_name       TEXT,
    -- Set instead of company_name when one dataset names several incompatible
    -- employers for the same job. All of them are kept for later resolution.
    conflicting_company_names TEXT[],
    company_id         BIGINT REFERENCES companies (company_id),
    location           TEXT,
    experience_level   TEXT,
    work_type          TEXT,
    job_classification TEXT,
    -- A possibly truncated preview, not a verified complete description.
    description_preview TEXT,

    -- SHA-256 of the fields above except company_id (see job_csv.content_hash).
    content_hash       TEXT NOT NULL,
    content_changed_at TIMESTAMPTZ NOT NULL,

    -- Volatile data, not part of content_hash. applications_count is kept as
    -- the source wrote it, because its format is not specified.
    applications_count TEXT,
    job_url            TEXT NOT NULL,
    apply_url          TEXT,

    first_seen_at      TIMESTAMPTZ NOT NULL,
    last_seen_at       TIMESTAMPTZ NOT NULL,

    CONSTRAINT jobs_content_hash_format CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT jobs_seen_order CHECK (first_seen_at <= last_seen_at),
    CONSTRAINT jobs_company_name_conflict CHECK (
        conflicting_company_names IS NULL
        OR (company_name IS NULL AND cardinality(conflicting_company_names) >= 2)
    )
);

CREATE INDEX IF NOT EXISTS jobs_company_id_idx ON jobs (company_id);

-- How a source identifies a job, e.g. ('linkedin', '1234567890') or
-- ('url', 'https://example.com/jobs/1'). A job may have several identities, so
-- a WEB collector can later attach an ATS identity to a job found in a CSV.
CREATE TABLE IF NOT EXISTS job_identities (
    identity_source TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    job_id          BIGINT NOT NULL REFERENCES jobs (job_id),
    PRIMARY KEY (identity_source, external_id)
);

CREATE INDEX IF NOT EXISTS job_identities_job_id_idx ON job_identities (job_id);

-- One row per distinct file content. ingestion_version is the version of the
-- parsing and identity rules: the same file read by newer rules is a new
-- dataset. These rows are kept when a dataset stops being active.
CREATE TABLE IF NOT EXISTS csv_datasets (
    dataset_id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source                  TEXT NOT NULL,
    file_sha256             TEXT NOT NULL,
    ingestion_version       INTEGER NOT NULL,
    file_size_bytes         BIGINT NOT NULL,
    row_count               INTEGER NOT NULL,
    job_count               INTEGER NOT NULL,
    duplicate_row_count     INTEGER NOT NULL,
    -- Jobs whose duplicate rows disagree, and those that disagree on employer.
    conflicting_job_count   INTEGER NOT NULL,
    employer_conflict_count INTEGER NOT NULL,
    UNIQUE (source, file_sha256, ingestion_version),
    UNIQUE (dataset_id, source),  -- referenced by active_csv_datasets
    CONSTRAINT csv_datasets_sha256_format CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT csv_datasets_counts CHECK (
        job_count > 0
        AND duplicate_row_count >= 0
        AND row_count = job_count + duplicate_row_count
        AND employer_conflict_count >= 0
        AND employer_conflict_count <= conflicting_job_count
        AND conflicting_job_count <= job_count
    )
);

-- Which jobs the active dataset of each source contains. An import deletes the
-- rows of the dataset it replaces, which bounds the size of this table;
-- importing an older file again rebuilds its rows from the file. row_number is
-- the first data row (1-based, header excluded) describing the job.
CREATE TABLE IF NOT EXISTS csv_dataset_jobs (
    dataset_id BIGINT NOT NULL REFERENCES csv_datasets (dataset_id),
    job_id     BIGINT NOT NULL REFERENCES jobs (job_id),
    row_number INTEGER NOT NULL,
    PRIMARY KEY (dataset_id, job_id)
);

CREATE INDEX IF NOT EXISTS csv_dataset_jobs_job_id_idx ON csv_dataset_jobs (job_id);

-- One row per import that activated a dataset, including reactivations.
CREATE TABLE IF NOT EXISTS csv_imports (
    import_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id            BIGINT NOT NULL REFERENCES csv_datasets (dataset_id),
    previous_dataset_id   BIGINT REFERENCES csv_datasets (dataset_id),
    imported_at           TIMESTAMPTZ NOT NULL,
    new_job_count         INTEGER NOT NULL,
    changed_job_count     INTEGER NOT NULL,
    returning_job_count   INTEGER NOT NULL,
    deactivated_job_count INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS csv_imports_dataset_id_idx ON csv_imports (dataset_id);

-- The active dataset of each CSV source (at most one per source).
CREATE TABLE IF NOT EXISTS active_csv_datasets (
    source       TEXT PRIMARY KEY,
    dataset_id   BIGINT NOT NULL,
    activated_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (dataset_id, source) REFERENCES csv_datasets (dataset_id, source)
);
