-- 002_exclusion_history.sql
-- Append-only history of company exclusion changes.
--
-- company_exclusions keeps its role as the current (or most recent) exclusion
-- record of each company. Every application-level change to that record also
-- appends one row here, in the same transaction.
--
-- Snapshot representation: the previous and resulting exclusion states are
-- stored as typed, nullable column groups (previous_* / resulting_*) rather
-- than JSONB. This keeps DATE/BOOLEAN types and CHECK constraints enforceable
-- and history directly queryable; the cost is that a future column added to
-- company_exclusions needs a matching pair of history columns.
--
-- A snapshot is present exactly when its *_excluded_at column is NOT NULL
-- (excluded_at is mandatory in company_exclusions). Inside a present
-- snapshot, a NULL *_excluded_until still means an indefinite exclusion.
--
-- This script is repeatable (IF NOT EXISTS / OR REPLACE / NOT EXISTS), but it
-- is normally applied exactly once by job_hunter.migrations, which records it
-- in schema_migrations and verifies the resulting schema.

CREATE TABLE IF NOT EXISTS company_exclusion_history (
    event_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id  BIGINT NOT NULL REFERENCES companies (company_id),

    -- CREATE / REEXCLUDE / EDIT / CANCEL are application operations.
    -- BACKFILL is a snapshot of an exclusion that existed before this table.
    operation   TEXT NOT NULL
        CHECK (operation IN ('CREATE', 'REEXCLUDE', 'EDIT', 'CANCEL', 'BACKFILL')),
    source      TEXT NOT NULL
        CHECK (source IN ('LEGACY_IMPORT', 'MANUAL', 'APPLY_FEEDBACK', 'UNKNOWN')),

    -- When this history row was written (wall-clock time of the insert). For
    -- BACKFILL rows this is the migration time, not the unknown original time.
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),

    previous_excluded_at               DATE,
    previous_excluded_until            DATE,
    previous_excluded_at_is_estimated  BOOLEAN,
    previous_reason                    TEXT,

    resulting_excluded_at              DATE,
    resulting_excluded_until           DATE,
    resulting_excluded_at_is_estimated BOOLEAN,
    resulting_reason                   TEXT,

    -- Optional explanation of the operation itself (not the exclusion reason).
    event_reason TEXT,

    -- Snapshot well-formedness.
    CONSTRAINT company_exclusion_history_previous_shape CHECK (
        (previous_excluded_at IS NULL) = (previous_excluded_at_is_estimated IS NULL)
        AND (previous_excluded_at IS NOT NULL
             OR (previous_excluded_until IS NULL AND previous_reason IS NULL))
        AND (previous_excluded_until IS NULL
             OR previous_excluded_at <= previous_excluded_until)
    ),
    CONSTRAINT company_exclusion_history_resulting_shape CHECK (
        (resulting_excluded_at IS NULL) = (resulting_excluded_at_is_estimated IS NULL)
        AND (resulting_excluded_at IS NOT NULL
             OR (resulting_excluded_until IS NULL AND resulting_reason IS NULL))
        AND (resulting_excluded_until IS NULL
             OR resulting_excluded_at <= resulting_excluded_until)
    ),
    -- Which snapshots each operation carries.
    CONSTRAINT company_exclusion_history_operation_shape CHECK (
        (operation IN ('CREATE', 'BACKFILL')
            AND previous_excluded_at IS NULL
            AND resulting_excluded_at IS NOT NULL)
        OR (operation IN ('REEXCLUDE', 'EDIT', 'CANCEL')
            AND previous_excluded_at IS NOT NULL
            AND resulting_excluded_at IS NOT NULL)
    ),
    -- An unknown origin is only ever recorded for backfilled snapshots.
    CONSTRAINT company_exclusion_history_unknown_source CHECK (
        (operation = 'BACKFILL') = (source = 'UNKNOWN')
    )
);

-- Per-company history in insertion order.
CREATE INDEX IF NOT EXISTS company_exclusion_history_company_event_idx
    ON company_exclusion_history (company_id, event_id);

-- Append-only enforcement: reject UPDATE, DELETE and TRUNCATE.
CREATE OR REPLACE FUNCTION company_exclusion_history_reject_change()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'company_exclusion_history is append-only (% rejected)', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS company_exclusion_history_no_update_delete
    ON company_exclusion_history;
CREATE TRIGGER company_exclusion_history_no_update_delete
    BEFORE UPDATE OR DELETE ON company_exclusion_history
    FOR EACH ROW EXECUTE FUNCTION company_exclusion_history_reject_change();

DROP TRIGGER IF EXISTS company_exclusion_history_no_truncate
    ON company_exclusion_history;
CREATE TRIGGER company_exclusion_history_no_truncate
    BEFORE TRUNCATE ON company_exclusion_history
    FOR EACH STATEMENT EXECUTE FUNCTION company_exclusion_history_reject_change();

-- Backfill: one BACKFILL snapshot for every existing exclusion that has no
-- history yet. The original source and time are unknown and are not invented;
-- a rerun inserts nothing because every exclusion then has history.
INSERT INTO company_exclusion_history (
    company_id, operation, source,
    resulting_excluded_at, resulting_excluded_until,
    resulting_excluded_at_is_estimated, resulting_reason,
    event_reason
)
SELECT
    e.company_id, 'BACKFILL', 'UNKNOWN',
    e.excluded_at, e.excluded_until,
    e.excluded_at_is_estimated, e.reason,
    'Exclusion existed before history tracking; original operation, source and time are unknown.'
FROM company_exclusions AS e
WHERE NOT EXISTS (
    SELECT 1 FROM company_exclusion_history AS h WHERE h.company_id = e.company_id
)
ORDER BY e.company_id;
