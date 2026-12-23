"""Which jobs a search run may process, and in which order.

A ``CandidateSource`` names the jobs of a search mode that pass the
deterministic pre-screening *now*. ``select_candidates`` compares them with the
stored progress. Neither writes anything, so an expired or cancelled exclusion
takes effect by itself in the next selection.

A retained job is

* settled: it was presented, or has a result (PROCESSED, NON_MATCH, or
  VERIFIED_MATCH) for its present content and the present policy;
  A VERIFIED_MATCH is settled only while its employer is resolved;
* waiting: its next attempt lies in the future, with unchanged content and policy;
* due: everything else.

Due jobs are ordered by the time since when they have been waiting, then by ID:

* never attempted: when the job was first seen;
* failed or deferred: the time planned for the next attempt;
* outdated by new content, a new policy, or a change of the employer's identity:
  the time of the last attempt.

This time does not grow while a job waits, and an attempt moves the job behind all
jobs that were already waiting. So every due job is eventually reached, and
neither new jobs nor repeated failures can starve another one.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

import psycopg

from job_hunter import company_repository, job_repository, job_screening
from job_hunter import search_repository as repo
from job_hunter.company_matching import CompanyDirectory
from job_hunter.csv_import_service import DEFAULT_SOURCE, validate_source
from job_hunter.job_processing import EMPLOYER_UNRESOLVED, JobState
from job_hunter.role_screening import DEFAULT_ROLE_POLICY, RoleScreeningPolicy
from job_hunter.search_repository import CandidateRow, SearchMode

_WAITING_STATES = (JobState.RETRYABLE_FAILURE.value, JobState.DEFERRED.value)


@dataclass(frozen=True)
class CandidatePool:
    """The jobs a source offers, after the pre-screening."""

    active_jobs: int
    retained_job_ids: tuple[int, ...]


class CandidateSource(Protocol):
    """Supplies the jobs of one search mode."""

    @property
    def mode(self) -> SearchMode: ...

    @property
    def name(self) -> str: ...

    def load_pool(self, conn: psycopg.Connection, as_of: date) -> CandidatePool:
        """Return the jobs that may be processed on ``as_of``. Must not write."""

    def is_eligible(self, conn: psycopg.Connection, job_id: int, as_of: date) -> bool:
        """Check a single job again, immediately before it is used."""


class CsvCandidateSource:
    """The active dataset of a CSV source."""

    mode = SearchMode.CSV

    def __init__(
        self,
        source: str = DEFAULT_SOURCE,
        *,
        role_policy: RoleScreeningPolicy = DEFAULT_ROLE_POLICY,
    ) -> None:
        validate_source(source)
        self.name = source
        self._role_policy = role_policy

    def load_pool(self, conn: psycopg.Connection, as_of: date) -> CandidatePool:
        """Raises NoActiveDatasetError if nothing has been imported."""
        report = job_screening.screen_active_jobs(
            conn, self.name, as_of=as_of, role_policy=self._role_policy
        )
        return CandidatePool(
            report.examined_jobs,
            tuple(job.job_id for job in report.jobs if job.is_retained),
        )

    def is_eligible(self, conn: psycopg.Connection, job_id: int, as_of: date) -> bool:
        jobs = job_repository.get_active_screening_jobs(conn, self.name, job_id=job_id)
        report = job_screening.screen_jobs(
            jobs,
            CompanyDirectory(company_repository.list_normalized_names(conn)),
            {company.company_id for company, _exclusion
             in company_repository.list_company_exclusions(conn, active_on=as_of)},
            as_of=as_of,
            role_policy=self._role_policy,
        )
        return report.retained_jobs == 1


@dataclass(frozen=True)
class Selection:
    """The due jobs in processing order, and the coverage counts."""

    due_job_ids: tuple[int, ...]
    active_jobs: int
    filtered_jobs: int
    settled_jobs: int
    waiting_jobs: int


def _waiting_since(row: CandidateRow, policy_fingerprint: str) -> datetime | None:
    """Return since when a job has been due, or its future due time.

    None means that the job is settled.
    """
    if row.is_presented:
        return None
    if row.state is None or row.attempted_at is None:
        return row.first_seen_at
    if (row.progress_content_hash, row.progress_policy_fingerprint) != (
        row.content_hash, policy_fingerprint
    ):
        return row.attempted_at
    if row.state in _WAITING_STATES:
        if row.reason_code == EMPLOYER_UNRESOLVED and row.is_employer_resolved:
            return row.attempted_at  # the obstacle is gone; do not wait any longer
        return row.next_attempt_at
    if row.state == JobState.VERIFIED_MATCH.value and not row.is_employer_resolved:
        return row.attempted_at
    if row.state == JobState.IN_PROGRESS.value:
        # Claims of earlier runs are resolved before a selection, so this is
        # not expected. The job must not get lost in any case.
        return row.attempted_at
    return None


def order_candidates(
    rows: Iterable[CandidateRow], pool: CandidatePool, *, policy_fingerprint: str, now: datetime
) -> Selection:
    """Classify the retained jobs of a pool without a database."""
    due: list[tuple[datetime, int]] = []
    settled = waiting = 0
    for row in rows:
        since = _waiting_since(row, policy_fingerprint)
        if since is None:
            settled += 1
        elif row.state in _WAITING_STATES and since > now:
            waiting += 1
        else:
            due.append((since, row.job_id))
    return Selection(
        due_job_ids=tuple(job_id for _since, job_id in sorted(due)),
        active_jobs=pool.active_jobs,
        filtered_jobs=pool.active_jobs - len(pool.retained_job_ids),
        settled_jobs=settled,
        waiting_jobs=waiting,
    )


def select_candidates(
    conn: psycopg.Connection,
    source: CandidateSource,
    *,
    policy_fingerprint: str,
    as_of: date,
    now: datetime,
) -> Selection:
    """Select the due jobs of ``source`` from one snapshot of an idle connection."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        pool = source.load_pool(conn, as_of)
        rows = repo.get_candidate_rows(conn, pool.retained_job_ids)
    return order_candidates(rows, pool, policy_fingerprint=policy_fingerprint, now=now)
