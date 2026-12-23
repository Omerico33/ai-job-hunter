"""The conditions a job must meet before it may be recommended.

This is the only definition of "recommendable". The search uses it to count
matches towards its limit. The future report publication must

* take its jobs from ``find_recommendable_jobs``, which includes undelivered
  matches of earlier and interrupted runs; and
* call ``find_publication_blockers`` again in the transaction that records the
  delivery in ``presented_jobs``.

Nothing is published or recorded here.
"""

from __future__ import annotations

from datetime import date
from enum import Enum

import psycopg

from job_hunter import company_repository, job_repository
from job_hunter import search_repository as repo
from job_hunter.candidate_selection import CandidateSource
from job_hunter.job_processing import JobState


class PublicationBlocker(str, Enum):
    """Why a job must not be recommended now."""

    # No positive match with official verification for the present content and policy.
    NOT_VERIFIED = "NOT_VERIFIED"
    EMPLOYER_UNRESOLVED = "EMPLOYER_UNRESOLVED"  # a name match is not enough
    EMPLOYER_EXCLUDED = "EMPLOYER_EXCLUDED"
    # The source no longer offers the job (CSV: it left the active dataset), or
    # the pre-screening filters it for another reason than its employer.
    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    ALREADY_PRESENTED = "ALREADY_PRESENTED"


def find_publication_blockers(
    conn: psycopg.Connection,
    source: CandidateSource,
    job_id: int,
    *,
    policy_fingerprint: str,
    as_of: date,
) -> frozenset[PublicationBlocker]:
    """Return everything that forbids recommending the job; empty means allowed.

    Works on the caller's transaction and writes nothing.

    Raises:
        LookupError: the job does not exist.
    """
    job = job_repository.get_job(conn, job_id)
    if job is None:
        raise LookupError(f"Job {job_id} does not exist.")
    blockers = set()

    progress = repo.get_progress(conn, job_id)
    current = (job.content_hash, policy_fingerprint)
    if (
        progress is None
        or progress.state is not JobState.VERIFIED_MATCH
        or (progress.content_hash, progress.policy_fingerprint) != current
        or not repo.has_match_for(
            conn, job_id, content_hash=job.content_hash, policy_fingerprint=policy_fingerprint)
    ):
        blockers.add(PublicationBlocker.NOT_VERIFIED)
    if job.company_id is None:
        blockers.add(PublicationBlocker.EMPLOYER_UNRESOLVED)
    elif company_repository.get_active_company_exclusion(conn, job.company_id, as_of) is not None:
        blockers.add(PublicationBlocker.EMPLOYER_EXCLUDED)
    if (
        PublicationBlocker.EMPLOYER_EXCLUDED not in blockers
        and not source.is_eligible(conn, job_id, as_of)
    ):
        blockers.add(PublicationBlocker.NOT_ELIGIBLE)
    if repo.is_presented(conn, job_id):
        blockers.add(PublicationBlocker.ALREADY_PRESENTED)
    return frozenset(blockers)


def find_recommendable_jobs(
    conn: psycopg.Connection, source: CandidateSource, *, policy_fingerprint: str, as_of: date
) -> tuple[int, ...]:
    """Return the undelivered jobs that may be recommended now, oldest match first.

    Works on the caller's transaction and writes nothing.
    """
    return tuple(
        job_id
        for job_id in repo.get_undelivered_match_ids(conn, policy_fingerprint)
        if not find_publication_blockers(
            conn, source, job_id, policy_fingerprint=policy_fingerprint, as_of=as_of)
    )
