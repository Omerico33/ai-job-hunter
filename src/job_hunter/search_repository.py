"""Repository primitives for search runs, the search lock, and job progress.

As in the other repositories, every function works on the caller's transaction
and never commits. The rules that connect them are in
``job_hunter.search_orchestrator``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, fields
from datetime import datetime
from enum import Enum

import psycopg
from psycopg.rows import class_row

from job_hunter.job_processing import JobState, OfficialVerification


class SearchMode(str, Enum):
    CSV = "CSV"
    WEB = "WEB"  # not implemented yet


class RunOutcome(str, Enum):
    COMPLETED = "COMPLETED"
    INTERRUPTED = "INTERRUPTED"
    FAILED = "FAILED"
    REFUSED = "REFUSED"


class TerminationReason(str, Enum):
    """Why a run ended."""

    MATCH_LIMIT = "MATCH_LIMIT"
    TIME_LIMIT = "TIME_LIMIT"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    NO_ELIGIBLE_WORK = "NO_ELIGIBLE_WORK"
    ALL_DEFERRED = "ALL_DEFERRED"  # the remaining jobs wait for a later attempt
    INTERRUPTED = "INTERRUPTED"  # stopped on request
    LEASE_EXPIRED = "LEASE_EXPIRED"  # crashed or lost its connection
    CRITICAL_FAILURE = "CRITICAL_FAILURE"
    ALREADY_RUNNING = "ALREADY_RUNNING"

    @property
    def outcome(self) -> RunOutcome:
        return _OUTCOMES.get(self, RunOutcome.COMPLETED)


_OUTCOMES = {
    TerminationReason.INTERRUPTED: RunOutcome.INTERRUPTED,
    TerminationReason.LEASE_EXPIRED: RunOutcome.INTERRUPTED,
    TerminationReason.CRITICAL_FAILURE: RunOutcome.FAILED,
    TerminationReason.ALREADY_RUNNING: RunOutcome.REFUSED,
}


class SearchLockLostError(RuntimeError):
    """Another run has taken over; this one must not write anything any more."""


@dataclass(frozen=True)
class RunCounters:
    """The counters of a run; the names are columns of ``search_runs``.

    ``active = filtered + settled + waiting + due`` describes the jobs when the
    run first selected candidates. ``recommendable_jobs`` is the number of
    undelivered jobs that could be recommended, whichever run found them; it is
    what the match limit applies to. The others count the work of the run.
    """

    active_jobs: int = 0
    filtered_jobs: int = 0
    settled_jobs: int = 0
    waiting_jobs: int = 0
    due_jobs: int = 0
    attempted_jobs: int = 0
    processed_jobs: int = 0
    non_match_jobs: int = 0
    failed_jobs: int = 0
    deferred_jobs: int = 0
    verified_jobs: int = 0
    unresolved_match_jobs: int = 0
    skipped_jobs: int = 0
    recommendable_jobs: int = 0

    @property
    def successful_jobs(self) -> int:
        """Attempts that led to a result for the present content and policy."""
        return self.processed_jobs + self.non_match_jobs + self.verified_jobs

    @property
    def interrupted_jobs(self) -> int:
        """Attempts without any stored result."""
        return (
            self.attempted_jobs - self.successful_jobs - self.failed_jobs - self.deferred_jobs
        )


_COUNTERS = tuple(f.name for f in fields(RunCounters))


@dataclass(frozen=True)
class SearchRun:
    """A row of ``search_runs`` without its counters."""

    run_id: int
    mode: str
    source: str
    policy_fingerprint: str
    max_matches: int
    max_seconds: int
    started_at: datetime
    finished_at: datetime | None
    outcome: str | None
    termination_reason: str | None


@dataclass(frozen=True)
class JobProgress:
    """A row of ``job_progress``."""

    job_id: int
    state: JobState
    content_hash: str
    policy_fingerprint: str
    reason_code: str | None
    failure_count: int
    next_attempt_at: datetime | None
    attempted_at: datetime
    last_run_id: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", JobState(self.state))


@dataclass(frozen=True)
class CandidateRow:
    """What the selection needs to know about a job and its latest attempt."""

    job_id: int
    first_seen_at: datetime
    content_hash: str
    is_presented: bool
    is_employer_resolved: bool = False
    state: str | None = None
    progress_content_hash: str | None = None
    progress_policy_fingerprint: str | None = None
    next_attempt_at: datetime | None = None
    attempted_at: datetime | None = None
    reason_code: str | None = None


# --- runs --------------------------------------------------------------------


def insert_run(
    conn: psycopg.Connection,
    *,
    mode: SearchMode,
    source: str,
    policy_fingerprint: str,
    max_matches: int,
    max_seconds: int,
    started_at: datetime,
) -> int:
    row = conn.execute(
        "INSERT INTO search_runs "
        "(mode, source, policy_fingerprint, max_matches, max_seconds, started_at) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING run_id",
        (mode.value, source, policy_fingerprint, max_matches, max_seconds, started_at),
    ).fetchone()
    assert row is not None
    return row[0]


def finish_run(
    conn: psycopg.Connection, run_id: int, reason: TerminationReason, finished_at: datetime
) -> None:
    """Close a run. A run that is already closed is left alone."""
    conn.execute(
        "UPDATE search_runs SET finished_at = %s, outcome = %s, termination_reason = %s "
        "WHERE run_id = %s AND finished_at IS NULL",
        (finished_at, reason.outcome.value, reason.value, run_id),
    )


def add_to_counters(conn: psycopg.Connection, run_id: int, **increments: int) -> None:
    """Increase counters of a run, named as in ``RunCounters``."""
    unknown = increments.keys() - set(_COUNTERS)
    if unknown:
        raise ValueError(f"Unknown counters: {sorted(unknown)}")
    # The names were checked against the fixed list above.
    changes = ", ".join(f"{name} = {name} + %({name})s" for name in increments)
    conn.execute(
        f"UPDATE search_runs SET {changes} WHERE run_id = %(run_id)s",
        {**increments, "run_id": run_id},
    )


def set_recommendable_jobs(conn: psycopg.Connection, run_id: int, count: int) -> None:
    conn.execute(
        "UPDATE search_runs SET recommendable_jobs = %s WHERE run_id = %s", (count, run_id)
    )


def get_run(conn: psycopg.Connection, run_id: int) -> SearchRun | None:
    with conn.cursor(row_factory=class_row(SearchRun)) as cursor:
        return cursor.execute(
            f"SELECT {', '.join(f.name for f in fields(SearchRun))} "
            "FROM search_runs WHERE run_id = %s",
            (run_id,),
        ).fetchone()


def get_counters(conn: psycopg.Connection, run_id: int) -> RunCounters | None:
    with conn.cursor(row_factory=class_row(RunCounters)) as cursor:
        return cursor.execute(
            f"SELECT {', '.join(_COUNTERS)} FROM search_runs WHERE run_id = %s", (run_id,)
        ).fetchone()


# --- lock --------------------------------------------------------------------


def lock_owner(conn: psycopg.Connection) -> tuple[int | None, bool]:
    """Lock the row of the search lock; return its owner and whether the lease expired.

    Until the transaction ends, no other run can start, write, or finish. The
    lease is measured by the database clock, the only one that all runs share.
    """
    conn.execute(
        "INSERT INTO search_lock (lock_name) VALUES ('search') ON CONFLICT DO NOTHING"
    )
    row = conn.execute("SELECT run_id FROM search_lock FOR UPDATE").fetchone()
    assert row is not None
    # A second statement, so that the time is read after waiting for the row.
    expired = conn.execute(
        "SELECT COALESCE(lease_expires_at <= clock_timestamp(), TRUE) FROM search_lock"
    ).fetchone()
    assert expired is not None
    return row[0], expired[0]


def require_ownership(conn: psycopg.Connection, run_id: int) -> None:
    """Lock the search lock and check that ``run_id`` still owns it.

    An expired lease that nobody took over is still owned.

    Raises:
        SearchLockLostError: the run is no longer the owner.
    """
    row = conn.execute("SELECT run_id FROM search_lock FOR UPDATE").fetchone()
    if row is None or row[0] != run_id:
        raise SearchLockLostError(f"Search run {run_id} no longer owns the search lock.")


def set_lease(conn: psycopg.Connection, run_id: int, seconds: float) -> None:
    """Make ``run_id`` the owner for the given time from now."""
    conn.execute(
        "UPDATE search_lock SET run_id = %s, "
        "lease_expires_at = clock_timestamp() + make_interval(secs => %s)",
        (run_id, seconds),
    )


def release_lock(conn: psycopg.Connection) -> None:
    conn.execute("UPDATE search_lock SET run_id = NULL, lease_expires_at = NULL")


# --- progress ----------------------------------------------------------------


def get_candidate_rows(
    conn: psycopg.Connection, job_ids: Collection[int]
) -> list[CandidateRow]:
    """Return the selection data of jobs, by ID, with one query."""
    with conn.cursor(row_factory=class_row(CandidateRow)) as cursor:
        return cursor.execute(
            "SELECT j.job_id, j.first_seen_at, j.content_hash, "
            "       s.job_id IS NOT NULL AS is_presented, "
            "       j.company_id IS NOT NULL AS is_employer_resolved, p.state, p.reason_code, "
            "       p.content_hash AS progress_content_hash, "
            "       p.policy_fingerprint AS progress_policy_fingerprint, "
            "       p.next_attempt_at, p.attempted_at "
            "FROM jobs AS j "
            "LEFT JOIN job_progress AS p USING (job_id) "
            "LEFT JOIN presented_jobs AS s USING (job_id) "
            "WHERE j.job_id = ANY(%s) ORDER BY j.job_id",
            (list(job_ids),),
        ).fetchall()


def get_progress(conn: psycopg.Connection, job_id: int) -> JobProgress | None:
    with conn.cursor(row_factory=class_row(JobProgress)) as cursor:
        return cursor.execute(
            f"SELECT {', '.join(f.name for f in fields(JobProgress))} "
            "FROM job_progress WHERE job_id = %s",
            (job_id,),
        ).fetchone()


def claim_job(
    conn: psycopg.Connection,
    job_id: int,
    run_id: int,
    *,
    content_hash: str,
    policy_fingerprint: str,
    attempted_at: datetime,
) -> int:
    """Mark a job as being processed; return its failures so far.

    Failures with other content or another policy are not counted.
    """
    row = conn.execute(
        "INSERT INTO job_progress AS p "
        "(job_id, state, content_hash, policy_fingerprint, attempted_at, last_run_id) "
        "VALUES (%s, 'IN_PROGRESS', %s, %s, %s, %s) "
        "ON CONFLICT (job_id) DO UPDATE SET "
        " state = EXCLUDED.state, reason_code = NULL, next_attempt_at = NULL, "
        " failure_count = CASE WHEN p.content_hash = EXCLUDED.content_hash "
        "   AND p.policy_fingerprint = EXCLUDED.policy_fingerprint "
        "   THEN p.failure_count ELSE 0 END, "
        " content_hash = EXCLUDED.content_hash, "
        " policy_fingerprint = EXCLUDED.policy_fingerprint, "
        " attempted_at = EXCLUDED.attempted_at, last_run_id = EXCLUDED.last_run_id "
        "RETURNING failure_count",
        (job_id, content_hash, policy_fingerprint, attempted_at, run_id),
    ).fetchone()
    assert row is not None
    return row[0]


def get_claims(conn: psycopg.Connection) -> list[tuple[int, int]]:
    """Return ``(job_id, failure_count)`` of the jobs being processed."""
    return conn.execute(
        "SELECT job_id, failure_count FROM job_progress "
        "WHERE state = 'IN_PROGRESS' ORDER BY job_id"
    ).fetchall()


def settle_claim(
    conn: psycopg.Connection,
    job_id: int,
    state: JobState,
    *,
    reason_code: str | None,
    failure_count: int,
    next_attempt_at: datetime | None,
) -> None:
    """Replace the claim of a job by the result of the attempt.

    Raises:
        RuntimeError: the job is not claimed.
    """
    cursor = conn.execute(
        "UPDATE job_progress SET state = %s, reason_code = %s, failure_count = %s, "
        "next_attempt_at = %s WHERE job_id = %s AND state = 'IN_PROGRESS'",
        (state.value, reason_code, failure_count, next_attempt_at, job_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"Job {job_id} is not being processed.")


# --- verified matches --------------------------------------------------------


def insert_verified_match(
    conn: psycopg.Connection,
    job_id: int,
    run_id: int,
    *,
    content_hash: str,
    policy_fingerprint: str,
    verification: OfficialVerification,
    verified_at: datetime,
) -> None:
    """Record a verification, whether or not the job can be recommended."""
    conn.execute(
        "INSERT INTO verified_matches (job_id, run_id, content_hash, policy_fingerprint, "
        " verification_kind, verification_url, verified_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (job_id, run_id, content_hash, policy_fingerprint, verification.kind.value,
         verification.url, verified_at),
    )


def get_undelivered_match_ids(conn: psycopg.Connection, policy_fingerprint: str) -> list[int]:
    """Return jobs whose present state is a current, undelivered verified match.

    Oldest first. Whether they can be recommended now is decided by
    ``recommendation_guard``.
    """
    rows = conn.execute(
        "SELECT p.job_id FROM job_progress AS p JOIN jobs AS j USING (job_id) "
        "WHERE p.state = 'VERIFIED_MATCH' AND p.policy_fingerprint = %s "
        "AND p.content_hash = j.content_hash AND j.company_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM presented_jobs AS s WHERE s.job_id = p.job_id) "
        "ORDER BY p.attempted_at, p.job_id",
        (policy_fingerprint,),
    ).fetchall()
    return [row[0] for row in rows]


def has_match_for(
    conn: psycopg.Connection, job_id: int, *, content_hash: str, policy_fingerprint: str
) -> bool:
    """True if the job was verified with exactly this content and policy."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM verified_matches WHERE job_id = %s "
        "AND content_hash = %s AND policy_fingerprint = %s)",
        (job_id, content_hash, policy_fingerprint),
    ).fetchone()
    return row is not None and row[0]


def is_presented(conn: psycopg.Connection, job_id: int) -> bool:
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM presented_jobs WHERE job_id = %s)", (job_id,)
    ).fetchone()
    return row is not None and row[0]
