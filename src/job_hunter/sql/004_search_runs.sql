-- 004_search_runs.sql
-- Search runs, per-job processing progress, verified matches, and the record
-- of jobs that were presented to the user.
--
-- Nothing here describes the eligibility of a company. Whether an employer is
-- excluded is derived from company_exclusions by every run and never stored.
--
-- A run does not copy the dataset: it stores counters, and each job has at most
-- one progress row, which exists only once the job has been attempted.
--
-- This script is repeatable, but it is normally applied exactly once by
-- job_hunter.migrations, which verifies the resulting schema.

CREATE TABLE IF NOT EXISTS search_runs (
    run_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mode               TEXT NOT NULL CHECK (mode IN ('CSV', 'WEB')),
    source             TEXT NOT NULL,
    policy_fingerprint TEXT NOT NULL,
    max_matches        INTEGER NOT NULL,
    max_seconds        INTEGER NOT NULL,

    started_at         TIMESTAMPTZ NOT NULL,
    -- All three are NULL while the run is active. For LEASE_EXPIRED, finished_at
    -- is when a later run closed this one, not the unknown time of the crash.
    finished_at        TIMESTAMPTZ,
    outcome            TEXT
        CHECK (outcome IN ('COMPLETED', 'INTERRUPTED', 'FAILED', 'REFUSED')),
    termination_reason TEXT CHECK (termination_reason IN (
        'MATCH_LIMIT', 'TIME_LIMIT', 'BUDGET_EXHAUSTED', 'NO_ELIGIBLE_WORK',
        'ALL_DEFERRED', 'INTERRUPTED', 'LEASE_EXPIRED', 'CRITICAL_FAILURE',
        'ALREADY_RUNNING'
    )),

    -- Coverage when the run selected its first candidates:
    -- active = filtered + settled + waiting + due.
    active_jobs        INTEGER NOT NULL DEFAULT 0,
    filtered_jobs      INTEGER NOT NULL DEFAULT 0,  -- by the pre-screening
    settled_jobs       INTEGER NOT NULL DEFAULT 0,  -- current result, or presented
    waiting_jobs       INTEGER NOT NULL DEFAULT 0,  -- next attempt lies in the future
    due_jobs           INTEGER NOT NULL DEFAULT 0,

    -- Work of this run. An attempt without a result was interrupted.
    attempted_jobs     INTEGER NOT NULL DEFAULT 0,
    processed_jobs     INTEGER NOT NULL DEFAULT 0,
    non_match_jobs     INTEGER NOT NULL DEFAULT 0,
    failed_jobs        INTEGER NOT NULL DEFAULT 0,
    deferred_jobs      INTEGER NOT NULL DEFAULT 0,
    verified_jobs      INTEGER NOT NULL DEFAULT 0,
    -- Verified, but deferred because the employer is unresolved (in deferred_jobs).
    unresolved_match_jobs INTEGER NOT NULL DEFAULT 0,
    skipped_jobs       INTEGER NOT NULL DEFAULT 0,  -- selected, no longer eligible

    -- What counts towards max_matches: all jobs that could be recommended when
    -- last counted, including undelivered ones found by earlier runs.
    recommendable_jobs INTEGER NOT NULL DEFAULT 0,

    CONSTRAINT search_runs_finish CHECK (
        (finished_at IS NULL) = (outcome IS NULL)
        AND (finished_at IS NULL) = (termination_reason IS NULL)
    ),
    CONSTRAINT search_runs_limits CHECK (max_matches > 0 AND max_seconds > 0),
    CONSTRAINT search_runs_coverage CHECK (
        active_jobs = filtered_jobs + settled_jobs + waiting_jobs + due_jobs
    ),
    CONSTRAINT search_runs_results CHECK (
        processed_jobs + non_match_jobs + failed_jobs + deferred_jobs + verified_jobs
            <= attempted_jobs
        AND unresolved_match_jobs <= deferred_jobs
    )
);

-- The lock that prevents overlapping runs: a single row. run_id is the owner
-- and serves as the fencing token; every write of a run first locks this row
-- and checks that the run still owns it. An expired lease may be taken over.
CREATE TABLE IF NOT EXISTS search_lock (
    lock_name        TEXT PRIMARY KEY CHECK (lock_name = 'search'),
    run_id           BIGINT REFERENCES search_runs (run_id),
    lease_expires_at TIMESTAMPTZ,
    CONSTRAINT search_lock_owner CHECK ((run_id IS NULL) = (lease_expires_at IS NULL))
);

-- The latest attempt to process each job. A result is valid only for the
-- content and the policy it was made for; if either differs from the present
-- one, the job is due again. No row means that it was never attempted.
CREATE TABLE IF NOT EXISTS job_progress (
    job_id             BIGINT PRIMARY KEY REFERENCES jobs (job_id),
    state              TEXT NOT NULL CHECK (state IN (
        'IN_PROGRESS', 'PROCESSED', 'NON_MATCH', 'RETRYABLE_FAILURE', 'DEFERRED',
        'VERIFIED_MATCH'
    )),
    content_hash       TEXT NOT NULL,
    policy_fingerprint TEXT NOT NULL,
    reason_code        TEXT,
    -- Consecutive attempts that failed or could not resolve the employer of a
    -- verified match, for the present content and policy.
    failure_count      INTEGER NOT NULL DEFAULT 0,
    next_attempt_at    TIMESTAMPTZ,
    attempted_at       TIMESTAMPTZ NOT NULL,
    last_run_id        BIGINT NOT NULL REFERENCES search_runs (run_id),
    CONSTRAINT job_progress_next_attempt CHECK (
        (next_attempt_at IS NOT NULL) = (state IN ('RETRYABLE_FAILURE', 'DEFERRED'))
    ),
    CONSTRAINT job_progress_failure_count CHECK (failure_count >= 0)
);

CREATE INDEX IF NOT EXISTS job_progress_last_run_id_idx ON job_progress (last_run_id);

-- One row per successful official verification: evidence, not a promise that
-- the job can be recommended (its employer may be unresolved) or that it was
-- shown to the user (see presented_jobs).
CREATE TABLE IF NOT EXISTS verified_matches (
    match_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id             BIGINT NOT NULL REFERENCES jobs (job_id),
    run_id             BIGINT NOT NULL REFERENCES search_runs (run_id),
    content_hash       TEXT NOT NULL,
    policy_fingerprint TEXT NOT NULL,
    verification_kind  TEXT NOT NULL
        CHECK (verification_kind IN ('EMPLOYER_WEBSITE', 'ATS')),
    verification_url   TEXT NOT NULL,
    verified_at        TIMESTAMPTZ NOT NULL,
    UNIQUE (match_id, job_id)  -- referenced by presented_jobs
);

CREATE INDEX IF NOT EXISTS verified_matches_job_id_idx ON verified_matches (job_id);
CREATE INDEX IF NOT EXISTS verified_matches_run_id_idx ON verified_matches (run_id);

-- Jobs actually delivered to the user. The primary key guarantees that a job
-- is recorded at most once, whatever happens to its content or the policy.
-- Written by the future report publication; nothing writes it yet.
CREATE TABLE IF NOT EXISTS presented_jobs (
    job_id       BIGINT PRIMARY KEY,
    match_id     BIGINT NOT NULL,
    presented_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (match_id, job_id) REFERENCES verified_matches (match_id, job_id)
);
