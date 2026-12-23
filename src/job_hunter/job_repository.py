"""Repository primitives for jobs, job identities, and CSV datasets.

As in ``job_hunter.company_repository``, every function works on the caller's
connection and transaction and never commits. Functions that take many rows
send them in batches, not one statement per row.

The write functions do not enforce the import rules; application code imports
datasets through ``job_hunter.csv_import_service``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import class_row

from job_hunter.job_identity import JobIdentity

BATCH_SIZE = 5000


@dataclass(frozen=True)
class StoredJob:
    """A row of ``jobs``."""

    job_id: int
    title: str | None
    company_name: str | None
    conflicting_company_names: list[str] | None
    company_id: int | None
    location: str | None
    experience_level: str | None
    work_type: str | None
    job_classification: str | None
    description_preview: str | None
    content_hash: str
    content_changed_at: datetime
    applications_count: str | None
    job_url: str
    apply_url: str | None
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True)
class ExistingJob:
    """What an import compares with the incoming data of a known job."""

    job_id: int
    content_hash: str
    company_name: str | None
    conflicting_company_names: list[str] | None
    applications_count: str | None
    job_url: str
    apply_url: str | None


@dataclass(frozen=True)
class ScreeningJob:
    """What the deterministic pre-screening needs to know about a job."""

    job_id: int
    title: str | None
    company_name: str | None = None
    conflicting_company_names: list[str] | None = None
    company_id: int | None = None


@dataclass(frozen=True)
class CsvDataset:
    """The identifying part of a row of ``csv_datasets``."""

    dataset_id: int
    file_sha256: str
    ingestion_version: int


# The columns an import writes, with their types: one definition for the
# INSERT, the UPDATE, and the JSON record sets that carry the values.
_IMPORTED_COLUMNS = {
    "title": "text",
    "company_name": "text",
    "conflicting_company_names": "text[]",
    "location": "text",
    "experience_level": "text",
    "work_type": "text",
    "job_classification": "text",
    "description_preview": "text",
    "content_hash": "text",
    "applications_count": "text",
    "job_url": "text",
    "apply_url": "text",
}
_NAMES = ", ".join(_IMPORTED_COLUMNS)
_TYPED_NAMES = ", ".join(f"{name} {type_}" for name, type_ in _IMPORTED_COLUMNS.items())

_INSERT_JOBS = f"""
INSERT INTO jobs (job_id, {_NAMES}, content_changed_at, first_seen_at, last_seen_at)
OVERRIDING SYSTEM VALUE
SELECT job_id, {_NAMES}, %(seen_at)s, %(seen_at)s, %(seen_at)s
FROM json_to_recordset(%(rows)s::json) AS r (job_id bigint, {_TYPED_NAMES})
"""

# company_id is cleared only on request and otherwise not mentioned, so a
# concurrent company resolution is never overwritten with an older value.
_UPDATE_JOBS = f"""
UPDATE jobs AS j
SET {", ".join(f"{name} = r.{name}" for name in _IMPORTED_COLUMNS)},
    content_changed_at = CASE WHEN j.content_hash = r.content_hash
                              THEN j.content_changed_at
                              ELSE GREATEST(j.content_changed_at, %(seen_at)s) END,
    company_id = CASE WHEN r.clear_company_id THEN NULL ELSE j.company_id END
FROM json_to_recordset(%(rows)s::json)
    AS r (job_id bigint, clear_company_id boolean, {_TYPED_NAMES})
WHERE j.job_id = r.job_id
"""


def _batches(rows: Sequence[Any]) -> Iterator[Sequence[Any]]:
    for start in range(0, len(rows), BATCH_SIZE):
        yield rows[start:start + BATCH_SIZE]


# --- jobs --------------------------------------------------------------------


def lock_job_identities(conn: psycopg.Connection) -> None:
    """Block other writers of job identities until the transaction ends.

    Readers are not blocked. Holding this lock, a job that was not found cannot
    be added by anyone else, and imports run one after the other.
    """
    conn.execute("LOCK TABLE job_identities IN SHARE ROW EXCLUSIVE MODE")


def find_jobs_by_identity(
    conn: psycopg.Connection, identities: Sequence[JobIdentity]
) -> dict[JobIdentity, ExistingJob]:
    """Return the known jobs among ``identities``."""
    found = {}
    for batch in _batches(identities):
        rows = conn.execute(
            "SELECT i.identity_source, i.external_id, j.job_id, j.content_hash, "
            "       j.company_name, j.conflicting_company_names, "
            "       j.applications_count, j.job_url, j.apply_url "
            "FROM unnest(%s::text[], %s::text[]) AS wanted (identity_source, external_id) "
            "JOIN job_identities AS i USING (identity_source, external_id) "
            "JOIN jobs AS j ON j.job_id = i.job_id",
            ([i.source for i in batch], [i.external_id for i in batch]),
        ).fetchall()
        for source, external_id, *values in rows:
            found[JobIdentity(source, external_id)] = ExistingJob(*values)
    return found


def reserve_job_ids(conn: psycopg.Connection, count: int) -> list[int]:
    """Take ``count`` new job IDs from the identity sequence of ``jobs``."""
    rows = conn.execute(
        "SELECT nextval(pg_get_serial_sequence('jobs', 'job_id')) FROM generate_series(1, %s)",
        (count,),
    ).fetchall()
    return [row[0] for row in rows]


def insert_jobs(
    conn: psycopg.Connection,
    jobs: Sequence[tuple[JobIdentity, Mapping[str, Any]]],
    seen_at: datetime,
) -> list[int]:
    """Insert jobs with their first identity; return their IDs in the same order.

    Each mapping has the keys of ``_IMPORTED_COLUMNS``.
    """
    job_ids = reserve_job_ids(conn, len(jobs))
    for batch in _batches(list(zip(job_ids, jobs))):
        rows = json.dumps([{"job_id": job_id, **values} for job_id, (_i, values) in batch])
        conn.execute(_INSERT_JOBS, {"rows": rows, "seen_at": seen_at})
        conn.execute(
            "INSERT INTO job_identities (identity_source, external_id, job_id) "
            "SELECT * FROM unnest(%s::text[], %s::text[], %s::bigint[])",
            (
                [identity.source for _id, (identity, _v) in batch],
                [identity.external_id for _id, (identity, _v) in batch],
                [job_id for job_id, _job in batch],
            ),
        )
    return job_ids


def update_jobs(
    conn: psycopg.Connection, rows: Sequence[Mapping[str, Any]], seen_at: datetime
) -> None:
    """Replace the imported data of existing jobs.

    Each mapping has the keys of ``_IMPORTED_COLUMNS`` plus ``job_id`` and
    ``clear_company_id``. ``content_changed_at`` moves only if the hash changes.
    """
    for batch in _batches(rows):
        conn.execute(_UPDATE_JOBS, {"rows": json.dumps(list(batch)), "seen_at": seen_at})


def mark_jobs_seen(conn: psycopg.Connection, job_ids: Sequence[int], seen_at: datetime) -> None:
    """Advance ``last_seen_at``; it never moves backwards."""
    conn.execute(
        "UPDATE jobs SET last_seen_at = %s WHERE job_id = ANY(%s) AND last_seen_at < %s",
        (seen_at, list(job_ids), seen_at),
    )


def get_job(conn: psycopg.Connection, job_id: int) -> StoredJob | None:
    """Return a job, or None if it does not exist."""
    with conn.cursor(row_factory=class_row(StoredJob)) as cursor:
        return cursor.execute(
            f"SELECT job_id, {_NAMES}, company_id, content_changed_at, "
            "first_seen_at, last_seen_at FROM jobs WHERE job_id = %s",
            (job_id,),
        ).fetchone()


def find_job_id(conn: psycopg.Connection, identity: JobIdentity) -> int | None:
    """Return the ID of the job with this identity, or None."""
    row = conn.execute(
        "SELECT job_id FROM job_identities WHERE identity_source = %s AND external_id = %s",
        (identity.source, identity.external_id),
    ).fetchone()
    return None if row is None else row[0]


# --- CSV datasets ------------------------------------------------------------


def find_dataset_id(
    conn: psycopg.Connection, source: str, file_sha256: str, ingestion_version: int
) -> int | None:
    """Return the stored dataset with this content, active or not."""
    row = conn.execute(
        "SELECT dataset_id FROM csv_datasets "
        "WHERE source = %s AND file_sha256 = %s AND ingestion_version = %s",
        (source, file_sha256, ingestion_version),
    ).fetchone()
    return None if row is None else row[0]


def insert_dataset(
    conn: psycopg.Connection,
    source: str,
    *,
    file_sha256: str,
    ingestion_version: int,
    file_size_bytes: int,
    row_count: int,
    job_count: int,
    duplicate_row_count: int,
    conflicting_job_count: int,
    employer_conflict_count: int,
) -> int:
    """Insert dataset metadata and return its ID."""
    row = conn.execute(
        "INSERT INTO csv_datasets (source, file_sha256, ingestion_version, file_size_bytes, "
        " row_count, job_count, duplicate_row_count, conflicting_job_count, "
        " employer_conflict_count) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING dataset_id",
        (source, file_sha256, ingestion_version, file_size_bytes, row_count, job_count,
         duplicate_row_count, conflicting_job_count, employer_conflict_count),
    ).fetchone()
    assert row is not None
    return row[0]


def insert_dataset_jobs(
    conn: psycopg.Connection, dataset_id: int, members: Sequence[tuple[int, int]]
) -> None:
    """Record the members of a dataset as ``(job_id, row_number)`` pairs."""
    conn.execute(
        "INSERT INTO csv_dataset_jobs (dataset_id, job_id, row_number) "
        "SELECT %s, * FROM unnest(%s::bigint[], %s::integer[])",
        (dataset_id, [job_id for job_id, _row in members], [row for _job_id, row in members]),
    )


def delete_inactive_dataset_jobs(conn: psycopg.Connection, source: str) -> None:
    """Delete the membership of every dataset of ``source`` except the active one.

    Only ``csv_dataset_jobs`` rows are deleted, never jobs or dataset metadata.
    A source without an active dataset is left alone.
    """
    conn.execute(
        "DELETE FROM csv_dataset_jobs AS m "
        "USING csv_datasets AS d, active_csv_datasets AS a "
        "WHERE d.dataset_id = m.dataset_id AND a.source = d.source "
        "AND d.source = %s AND d.dataset_id <> a.dataset_id",
        (source,),
    )


def get_dataset_job_ids(conn: psycopg.Connection, dataset_id: int) -> set[int]:
    """Return the IDs of the jobs in a dataset (none unless it is active)."""
    rows = conn.execute(
        "SELECT job_id FROM csv_dataset_jobs WHERE dataset_id = %s", (dataset_id,)
    ).fetchall()
    return {row[0] for row in rows}


def get_active_dataset(conn: psycopg.Connection, source: str) -> CsvDataset | None:
    """Return the active dataset of a CSV source, or None before its first import."""
    with conn.cursor(row_factory=class_row(CsvDataset)) as cursor:
        return cursor.execute(
            "SELECT d.dataset_id, d.file_sha256, d.ingestion_version "
            "FROM active_csv_datasets AS a JOIN csv_datasets AS d USING (dataset_id) "
            "WHERE a.source = %s",
            (source,),
        ).fetchone()


def get_active_job_ids(conn: psycopg.Connection, source: str) -> set[int]:
    """Return the jobs currently offered by a CSV source."""
    active = get_active_dataset(conn, source)
    return set() if active is None else get_dataset_job_ids(conn, active.dataset_id)


def get_active_screening_jobs(
    conn: psycopg.Connection, source: str, *, job_id: int | None = None
) -> list[ScreeningJob]:
    """Return the jobs of the active dataset of ``source`` by ID, with one query.

    With ``job_id``, return only that job, or nothing if it is not active.
    """
    only_job = "" if job_id is None else "AND j.job_id = %(job_id)s "
    with conn.cursor(row_factory=class_row(ScreeningJob)) as cursor:
        return cursor.execute(
            "SELECT j.job_id, j.title, j.company_name, j.conflicting_company_names, "
            "       j.company_id "
            "FROM active_csv_datasets AS a "
            "JOIN csv_dataset_jobs AS m ON m.dataset_id = a.dataset_id "
            "JOIN jobs AS j ON j.job_id = m.job_id "
            f"WHERE a.source = %(source)s {only_job}ORDER BY j.job_id",
            {"source": source, "job_id": job_id},
        ).fetchall()


def activate_dataset(
    conn: psycopg.Connection, source: str, dataset_id: int, activated_at: datetime
) -> None:
    """Make a dataset the active one of its source."""
    conn.execute(
        "INSERT INTO active_csv_datasets (source, dataset_id, activated_at) "
        "VALUES (%s, %s, %s) "
        "ON CONFLICT (source) DO UPDATE "
        "SET dataset_id = EXCLUDED.dataset_id, activated_at = EXCLUDED.activated_at",
        (source, dataset_id, activated_at),
    )


def insert_csv_import(
    conn: psycopg.Connection,
    dataset_id: int,
    *,
    previous_dataset_id: int | None,
    imported_at: datetime,
    new_job_count: int,
    changed_job_count: int,
    returning_job_count: int,
    deactivated_job_count: int,
) -> int:
    """Log an import and return its ID."""
    row = conn.execute(
        "INSERT INTO csv_imports (dataset_id, previous_dataset_id, imported_at, "
        " new_job_count, changed_job_count, returning_job_count, deactivated_job_count) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING import_id",
        (dataset_id, previous_dataset_id, imported_at, new_job_count, changed_job_count,
         returning_job_count, deactivated_job_count),
    ).fetchone()
    assert row is not None
    return row[0]
