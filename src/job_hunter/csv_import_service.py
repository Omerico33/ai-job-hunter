"""Transactional import of a parsed jobs CSV (see ``job_hunter.job_csv``).

* ``plan_import`` reports what an import would do. It runs in a READ ONLY
  transaction, so PostgreSQL itself rejects writes and sequence advances. This
  is the dry run.
* ``apply_import`` does the same comparison under a lock and writes the result.
  Jobs, membership, metadata, activation, and the removal of the previous
  membership are one transaction: after any failure the previously active
  dataset is still active and unchanged.

Rules:

* An import replaces the active dataset of its source. Jobs that are no longer
  listed are kept and merely stop being active; a job that returns is
  recognized by its identity and keeps its ID.
* Only the active dataset of each source has membership rows. The metadata and
  the import log of earlier datasets are kept.
* Importing the active file again changes nothing. Importing an older file
  again reactivates its stored dataset, rebuilds its membership from the file,
  and restores the job data it contains.
* A dataset without jobs is refused, by the dry run as well. Protection against
  unusually small datasets is planned with the automatic downloader.
* Jobs hold the data of the latest import that contained them. Their
  ``content_hash`` changes only with evaluation-relevant content.
* An import never sets ``company_id``. It clears it when the source names
  another employer than before, because the old resolution no longer applies.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import psycopg

from job_hunter import job_repository as repo
from job_hunter.company_utils import normalize_company_name
from job_hunter.job_csv import INGESTION_VERSION, VOLATILE_FIELDS, DatasetJob, JobDataset
from job_hunter.job_identity import JobIdentity
from job_hunter.job_repository import ExistingJob

DEFAULT_SOURCE = "linsrael"
_SOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class CsvImportError(Exception):
    """The import was refused; nothing was written."""


@dataclass(frozen=True)
class ImportSummary:
    """The effect of an import, planned or applied.

    ``new_jobs + changed_jobs + metadata_only_jobs + unchanged_jobs`` is the
    number of jobs in the dataset. The remaining counts overlap with these.

    Attributes:
        already_active: the file is the active dataset; nothing is done.
        reactivated: the dataset was imported before and becomes active again.
        changed_jobs: known jobs with a different content hash.
        metadata_only_jobs: known jobs where only a URL or the number of
            applications differs.
        returning_jobs: known jobs that the previously active dataset lacks.
        deactivated_jobs: jobs of the previously active dataset missing here.
        employer_changed_jobs: known jobs that now name another employer.
    """

    already_active: bool = False
    reactivated: bool = False
    new_jobs: int = 0
    changed_jobs: int = 0
    metadata_only_jobs: int = 0
    unchanged_jobs: int = 0
    returning_jobs: int = 0
    deactivated_jobs: int = 0
    employer_changed_jobs: int = 0


@dataclass
class _Changes:
    """The comparison of a dataset with the database."""

    summary: ImportSummary
    dataset_id: int | None = None
    previous_dataset_id: int | None = None
    new: list[DatasetJob] = field(default_factory=list)
    updates: list[dict[str, Any]] = field(default_factory=list)
    known_ids: dict[JobIdentity, int] = field(default_factory=dict)


def _employers(company_name: str | None, conflicting: Iterable[str] | None) -> frozenset[str]:
    names = [company_name] if company_name is not None else list(conflicting or ())
    return frozenset(map(normalize_company_name, names))


def _imported_values(job: DatasetJob) -> dict[str, Any]:
    names = job.conflicting_company_names
    return {
        **job.record.model_dump(),
        "conflicting_company_names": None if names is None else list(names),
        "content_hash": job.content_hash,
    }


def _compare(conn: psycopg.Connection, dataset: JobDataset, source: str) -> _Changes:
    active = repo.get_active_dataset(conn, source)
    if active is not None and (active.file_sha256, active.ingestion_version) == (
        dataset.file_sha256, INGESTION_VERSION
    ):
        return _Changes(ImportSummary(already_active=True, unchanged_jobs=len(dataset.jobs)))

    dataset_id = repo.find_dataset_id(conn, source, dataset.file_sha256, INGESTION_VERSION)
    previous_ids = (
        set() if active is None else repo.get_dataset_job_ids(conn, active.dataset_id)
    )
    existing = repo.find_jobs_by_identity(conn, [job.identity for job in dataset.jobs])
    changes = _Changes(
        ImportSummary(),
        dataset_id=dataset_id,
        previous_dataset_id=None if active is None else active.dataset_id,
    )
    changed = metadata_only = employer_changed = 0
    for job in dataset.jobs:
        stored: ExistingJob | None = existing.get(job.identity)
        if stored is None:
            changes.new.append(job)
            continue
        changes.known_ids[job.identity] = stored.job_id
        content_differs = stored.content_hash != job.content_hash
        if not content_differs and all(
            getattr(stored, name) == getattr(job.record, name) for name in VOLATILE_FIELDS
        ):
            continue
        changed += content_differs
        metadata_only += not content_differs
        before = _employers(stored.company_name, stored.conflicting_company_names)
        after = _employers(job.record.company_name, job.conflicting_company_names)
        employer_changed += bool(before) and bool(after) and before != after
        changes.updates.append({
            "job_id": stored.job_id,
            # A missing name does not contradict an earlier resolution. A name
            # that appears where none was stored might, so it is resolved anew.
            "clear_company_id": bool(after) and before != after,
            **_imported_values(job),
        })

    known = set(changes.known_ids.values())
    if len(known) != len(changes.known_ids):
        # Possible once a job can have several identities (not by an import).
        raise CsvImportError("Several jobs of the file are the same stored job.")
    changes.summary = ImportSummary(
        reactivated=dataset_id is not None,
        new_jobs=len(changes.new),
        changed_jobs=changed,
        metadata_only_jobs=metadata_only,
        unchanged_jobs=len(known) - len(changes.updates),
        returning_jobs=len(known - previous_ids),
        deactivated_jobs=len(previous_ids - known),
        employer_changed_jobs=employer_changed,
    )
    return changes


def validate_source(source: str) -> None:
    """Raise ValueError unless ``source`` is a valid CSV source name."""
    if not _SOURCE_NAME.fullmatch(source):
        raise ValueError("A source name consists of lower-case letters, digits, '-' and '_'.")


def _require_jobs(dataset: JobDataset) -> None:
    # parse_jobs_csv rejects such files too; this protects against any caller.
    if not dataset.jobs:
        raise CsvImportError("The dataset contains no jobs.")


def plan_import(
    conn: psycopg.Connection, dataset: JobDataset, source: str = DEFAULT_SOURCE
) -> ImportSummary:
    """Return what ``apply_import`` would do now, without writing anything.

    Raises:
        ValueError: invalid ``source``.
        CsvImportError: ``apply_import`` would refuse the dataset.
    """
    validate_source(source)
    _require_jobs(dataset)
    with conn.transaction():
        # Rejects INSERT/UPDATE/DELETE and nextval() until the block ends.
        conn.execute("SET TRANSACTION READ ONLY")
        return _compare(conn, dataset, source).summary


def apply_import(
    conn: psycopg.Connection,
    dataset: JobDataset,
    source: str = DEFAULT_SOURCE,
    *,
    imported_at: datetime | None = None,
) -> ImportSummary:
    """Import a dataset and make it the active one of ``source``, atomically.

    Inside a caller's open transaction this is a savepoint, and the final
    commit is the caller's decision. Concurrent imports run one after the
    other, each comparing with the committed result of the one before.

    Args:
        imported_at: the time of the import, for deterministic tests.
            Defaults to the current time.

    Raises:
        ValueError: invalid ``source``, or ``imported_at`` has no time zone.
        CsvImportError: the import was refused.
        Database errors propagate unchanged. In every case nothing is written,
        although PostgreSQL does not take back used identity values. The one
        exception is a connection lost during the commit: the import is then
        either complete or absent, and importing the file again is safe.
    """
    validate_source(source)
    if imported_at is not None and imported_at.tzinfo is None:
        raise ValueError("imported_at must be time zone aware.")
    _require_jobs(dataset)
    with conn.transaction():
        row = conn.execute("SELECT current_setting('transaction_isolation')").fetchone()
        if row is None or row[0] != "read committed":
            # Otherwise the snapshot could predate the lock and hide an import.
            raise CsvImportError("The import must run at READ COMMITTED isolation.")
        repo.lock_job_identities(conn)
        # Taken after the lock, so import times follow the order of imports.
        now = imported_at or datetime.now(timezone.utc)
        changes = _compare(conn, dataset, source)
        summary = changes.summary
        if summary.already_active:
            return summary

        repo.update_jobs(conn, changes.updates, now)
        repo.mark_jobs_seen(conn, list(changes.known_ids.values()), now)
        new_ids = repo.insert_jobs(
            conn, [(job.identity, _imported_values(job)) for job in changes.new], now
        )
        job_ids = changes.known_ids | dict(zip([job.identity for job in changes.new], new_ids))

        dataset_id = changes.dataset_id
        if dataset_id is None:
            dataset_id = repo.insert_dataset(
                conn,
                source,
                file_sha256=dataset.file_sha256,
                ingestion_version=INGESTION_VERSION,
                file_size_bytes=dataset.file_size_bytes,
                row_count=dataset.row_count,
                job_count=len(dataset.jobs),
                duplicate_row_count=dataset.duplicate_row_count,
                conflicting_job_count=len(dataset.conflicts),
                employer_conflict_count=dataset.employer_conflict_count,
            )
        # Not the active dataset, so it has no members yet, even if it is known.
        repo.insert_dataset_jobs(
            conn,
            dataset_id,
            [(job_ids[job.identity], job.row_number) for job in dataset.jobs],
        )
        repo.insert_csv_import(
            conn,
            dataset_id,
            previous_dataset_id=changes.previous_dataset_id,
            imported_at=now,
            new_job_count=summary.new_jobs,
            changed_job_count=summary.changed_jobs,
            returning_job_count=summary.returning_jobs,
            deactivated_job_count=summary.deactivated_jobs,
        )
        repo.activate_dataset(conn, source, dataset_id, now)
        repo.delete_inactive_dataset_jobs(conn, source)
    return summary
