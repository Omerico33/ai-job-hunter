"""Deterministic pre-screening of the jobs offered by a CSV source.

``screen_jobs`` applies the rules to data in memory. ``screen_active_jobs``
loads that data in one READ ONLY transaction and applies them. Nothing is
stored: a job filtered today is examined afresh by the next run, so an expired
or cancelled exclusion stops having an effect by itself.

A job is filtered only if

* its employer, explicitly resolved or matched by a unique exact name, has an
  exclusion that is active on ``as_of``; or
* its title is clearly out of scope (see ``job_hunter.role_screening``).

Every other job is retained, whatever data it lacks. An employer that is
unknown, missing, ambiguous, or contradictory never causes a rejection, even if
one of the possible companies is excluded.

Retained does not mean recommendable. A job must not be recommended until
``ScreenedJob.employer.is_confirmed`` is true and the company's eligibility has
been checked again.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date

import psycopg

from job_hunter import company_repository, job_repository
from job_hunter.clock import operational_today
from job_hunter.company_matching import (
    CompanyDirectory,
    EmployerMatch,
    EmployerMatchKind,
    match_employer,
)
from job_hunter.csv_import_service import DEFAULT_SOURCE, validate_source
from job_hunter.job_repository import ScreeningJob
from job_hunter.role_screening import DEFAULT_ROLE_POLICY, RoleRejection, RoleScreeningPolicy


class NoActiveDatasetError(LookupError):
    """The CSV source has no active dataset."""


@dataclass(frozen=True)
class ScreenedJob:
    """The result for one job. Both filter conditions are always evaluated.

    Attributes:
        employer_excluded: the employer has an active exclusion.
        possibly_excluded: the employer is unresolved, and at least one company
            it could be has an active exclusion. Informative only.
        role_rejection: why the role is out of scope, or None.
    """

    job_id: int
    employer: EmployerMatch
    employer_excluded: bool
    possibly_excluded: bool
    role_rejection: RoleRejection | None

    @property
    def is_retained(self) -> bool:
        return not self.employer_excluded and self.role_rejection is None


@dataclass(frozen=True)
class ScreeningReport:
    """The results of one run, in the order of the jobs, and their totals.

    ``excluded_employer_jobs`` and ``out_of_scope_jobs`` each count every job
    meeting that condition; jobs meeting both are in both, and in
    ``overlapping_jobs``. Therefore::

        filtered = excluded_employer + out_of_scope - overlapping
        examined = filtered + retained
    """

    as_of: date
    jobs: tuple[ScreenedJob, ...]

    @property
    def examined_jobs(self) -> int:
        return len(self.jobs)

    @property
    def excluded_employer_jobs(self) -> int:
        return sum(job.employer_excluded for job in self.jobs)

    @property
    def out_of_scope_jobs(self) -> int:
        return sum(job.role_rejection is not None for job in self.jobs)

    @property
    def overlapping_jobs(self) -> int:
        return sum(job.employer_excluded and job.role_rejection is not None for job in self.jobs)

    @property
    def retained_jobs(self) -> int:
        return sum(job.is_retained for job in self.jobs)

    @property
    def filtered_jobs(self) -> int:
        return self.examined_jobs - self.retained_jobs

    @property
    def possibly_excluded_retained_jobs(self) -> int:
        return sum(job.possibly_excluded and job.is_retained for job in self.jobs)

    def role_rejection_counts(self) -> Counter[RoleRejection]:
        return Counter(job.role_rejection for job in self.jobs if job.role_rejection is not None)

    def employer_counts(self, *, retained_only: bool = False) -> Counter[EmployerMatchKind]:
        return Counter(
            job.employer.kind for job in self.jobs if job.is_retained or not retained_only
        )

    def unresolved_employer_jobs(self, *, retained_only: bool = False) -> int:
        return sum(
            job.employer.is_unresolved and (job.is_retained or not retained_only)
            for job in self.jobs
        )


def screen_jobs(
    jobs: Iterable[ScreeningJob],
    directory: CompanyDirectory,
    excluded_company_ids: Collection[int],
    *,
    as_of: date,
    role_policy: RoleScreeningPolicy = DEFAULT_ROLE_POLICY,
) -> ScreeningReport:
    """Screen jobs without a database.

    Args:
        excluded_company_ids: the companies whose exclusion is active on ``as_of``.
    """
    excluded = frozenset(excluded_company_ids)
    results = []
    for job in jobs:
        employer = match_employer(
            directory,
            company_id=job.company_id,
            company_name=job.company_name,
            conflicting_company_names=job.conflicting_company_names,
        )
        results.append(ScreenedJob(
            job_id=job.job_id,
            employer=employer,
            employer_excluded=employer.company_id in excluded,
            possibly_excluded=(
                employer.is_unresolved and not excluded.isdisjoint(employer.candidate_ids)
            ),
            role_rejection=role_policy.screen(job.title),
        ))
    return ScreeningReport(as_of, tuple(results))


def screen_active_jobs(
    conn: psycopg.Connection,
    source: str = DEFAULT_SOURCE,
    *,
    as_of: date | None = None,
    role_policy: RoleScreeningPolicy = DEFAULT_ROLE_POLICY,
) -> ScreeningReport:
    """Screen the active dataset of ``source``. Writes nothing.

    The number of queries does not depend on the number of jobs. On an idle
    connection all of them see the same snapshot of the database.

    Args:
        as_of: the date on which exclusions are evaluated, for reproducible
            results. Defaults to today in the operational time zone.

    Raises:
        ValueError: invalid ``source``.
        NoActiveDatasetError: nothing has been imported for ``source``.
    """
    validate_source(source)
    if as_of is None:
        as_of = operational_today()
    # The isolation level cannot be changed inside a caller's transaction.
    is_idle = conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with conn.transaction():
        if is_idle:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        # PostgreSQL itself rejects writes until the block ends.
        conn.execute("SET TRANSACTION READ ONLY")
        jobs: Sequence[ScreeningJob] = job_repository.get_active_screening_jobs(conn, source)
        directory = CompanyDirectory(company_repository.list_normalized_names(conn))
        exclusions = company_repository.list_company_exclusions(conn, active_on=as_of)
    if not jobs:  # a stored dataset always has at least one job
        raise NoActiveDatasetError(f"The source '{source}' has no active dataset.")
    return screen_jobs(
        jobs,
        directory,
        {company.company_id for company, _exclusion in exclusions},
        as_of=as_of,
        role_policy=role_policy,
    )
