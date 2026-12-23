"""Deterministic, resumable execution of a search run.

``SearchOrchestrator.run`` selects due jobs, passes them one at a time to a
``JobProcessor``, and stores every result, until a termination condition is
met. It decides about order, limits, retries, and termination; the processor
only examines a single job. See ``docs/search_orchestration.md``.

Transactions are short and never open while a processor works:

1. start: take the search lock, close a crashed run, create the run;
2. claim: check the lock, check the job again, mark it IN_PROGRESS;
3. (process the job, without a transaction);
4. store: check the lock, replace the claim by the result, update the counters;
5. finish: close the run and release the lock.

Every write transaction first locks the ``search_lock`` row and checks that the
run still owns it. A run that was taken over can therefore never store
anything, no matter how long it was stalled. A crash between 3 and 4 leaves the
claim, and the next run processes the job again: processing is *at least once*.

The orchestrator uses only the given connection and never reconnects. If it is
lost, the run ends, and the next run continues after the lease has expired.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import psycopg

from job_hunter import job_repository
from job_hunter import search_repository as repo
from job_hunter.candidate_selection import CandidateSource, Selection, select_candidates
from job_hunter.clock import operational_today
from job_hunter.job_processing import (
    EMPLOYER_UNRESOLVED,
    CriticalProcessingError,
    JobProcessor,
    JobState,
    ProcessingContext,
    ProcessingResult,
    SpendingBudget,
    UnlimitedBudget,
)
from job_hunter.job_repository import StoredJob
from job_hunter.recommendation_guard import find_recommendable_jobs
from job_hunter.search_repository import (
    RunCounters,
    RunOutcome,
    SearchLockLostError,
    TerminationReason,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_MATCHES = 3
DEFAULT_MAX_SECONDS = 1800

_RESULT_COUNTERS = {
    JobState.PROCESSED: "processed_jobs",
    JobState.NON_MATCH: "non_match_jobs",
    JobState.RETRYABLE_FAILURE: "failed_jobs",
    JobState.DEFERRED: "deferred_jobs",
    JobState.VERIFIED_MATCH: "verified_jobs",
}


@dataclass(frozen=True)
class SearchLimits:
    """The limits of one run.

    Attributes:
        max_matches: stop when this many undelivered jobs can be recommended
            (see ``recommendation_guard``), including those of earlier runs.
        max_seconds: start no work after this time.
        max_attempt_seconds: time offered to a single job, if the run has that
            much left. Bounds how long a crashed run blocks the next one.
        lease_grace_seconds: how much longer than its time an attempt may take
            before another run can take over.
    """

    max_matches: int = DEFAULT_MAX_MATCHES
    max_seconds: int = DEFAULT_MAX_SECONDS
    max_attempt_seconds: int = 300
    lease_grace_seconds: int = 60

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer.")


@dataclass(frozen=True)
class RetryPolicy:
    """When a failed or deferred job is attempted again. Never in the same run.

    The delay after a failure starts at ``base_delay`` and doubles up to
    ``max_delay``. From the failure number ``max_attempts`` on, the job gets only
    one attempt per ``exhausted_delay``: retries stay bounded, but a technical
    problem never becomes a permanent rejection. A verified match without a
    resolved employer follows the same delays, but waits at least
    ``deferral_delay``.
    """

    base_delay: timedelta = timedelta(minutes=30)
    max_delay: timedelta = timedelta(days=1)
    max_attempts: int = 5
    exhausted_delay: timedelta = timedelta(days=7)
    deferral_delay: timedelta = timedelta(days=1)

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be positive.")
        if not timedelta(0) < self.base_delay <= self.max_delay <= self.exhausted_delay:
            raise ValueError("The delays must satisfy 0 < base <= max <= exhausted.")
        if self.deferral_delay < timedelta(0):
            raise ValueError("deferral_delay must not be negative.")

    def failure_delay(self, failure_count: int) -> timedelta:
        """Return the delay after the given number of consecutive failures (from 1)."""
        if failure_count >= self.max_attempts:
            return self.exhausted_delay
        delay = self.base_delay
        for _ in range(failure_count - 1):
            delay = min(delay * 2, self.max_delay)
        return delay

    def unresolved_delay(self, failure_count: int) -> timedelta:
        """The delay of a verified match whose employer is still unresolved."""
        return max(self.deferral_delay, self.failure_delay(failure_count))

    def interruption_delay(self, failure_count: int) -> timedelta:
        """Like ``failure_delay``, but a first interruption is not the job's fault."""
        return timedelta(0) if failure_count <= 1 else self.failure_delay(failure_count)


@dataclass(frozen=True)
class SearchRunResult:
    """How a run ended.

    Attributes:
        run_id: None if the run could not even be created.
        counters: as stored in the database.
        state_persisted: False if the end of the run could not be stored. The
            next run then closes it, and results stored so far are kept.
        error: what caused a critical failure. Its message can contain private
            data or connection details; report only its type.
    """

    run_id: int | None
    reason: TerminationReason
    counters: RunCounters
    elapsed_seconds: float
    state_persisted: bool
    error: Exception | None = field(default=None, repr=False)

    @property
    def outcome(self) -> RunOutcome:
        return self.reason.outcome


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SearchOrchestrator:
    """Runs searches with one processor and one candidate source.

    Args:
        now: the wall clock, for stored times, retry times, and the date on
            which exclusions are evaluated. Replaced only in tests.
        monotonic: the clock for elapsed time. Replaced only in tests.
        stop_requested: asked before each job; True ends the run as INTERRUPTED.
            A signal handler can use it to let the current job finish.
    """

    def __init__(
        self,
        source: CandidateSource,
        processor: JobProcessor,
        *,
        limits: SearchLimits = SearchLimits(),
        retry_policy: RetryPolicy = RetryPolicy(),
        budget: SpendingBudget | None = None,
        stop_requested: Callable[[], bool] = lambda: False,
        now: Callable[[], datetime] = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._processor = processor
        self._limits = limits
        self._retry = retry_policy
        self._budget = budget if budget is not None else UnlimitedBudget()
        self._stop_requested = stop_requested
        self._now = now
        self._monotonic = monotonic

    def run(self, conn: psycopg.Connection) -> SearchRunResult:
        """Execute one search run on an idle connection.

        Database errors and processor problems do not raise; they are reported
        as CRITICAL_FAILURE. KeyboardInterrupt and SystemExit propagate after
        the run has been closed as INTERRUPTED.

        Raises:
            ValueError: ``conn`` has an open transaction, so that results could
                not be committed one by one.
        """
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            raise ValueError("The search needs a connection without an open transaction.")
        return _Run(self, conn).execute()


class _Run:
    """The state of one execution."""

    def __init__(self, config: SearchOrchestrator, conn: psycopg.Connection) -> None:
        self._source = config._source
        self._processor = config._processor
        self._limits = config._limits
        self._retry = config._retry
        self._budget = config._budget
        self._stop_requested = config._stop_requested
        self._now = config._now
        self._monotonic = config._monotonic
        self._conn = conn

        self._started = self._monotonic()
        self._policy = ""
        self._run_id: int | None = None
        self._handled: set[int] = set()  # never processed twice in this run
        self._recommendable = 0  # undelivered jobs that count towards the limit

    # --- control flow --------------------------------------------------------

    def execute(self) -> SearchRunResult:
        error: Exception | None = None
        try:
            self._policy = self._processor.policy_fingerprint
            if not self._start():
                return self._result(TerminationReason.ALREADY_RUNNING, persisted=True)
            self._count_earlier_matches()
            reason = self._process_jobs()
        except Exception as exc:
            # The message may contain private data, so only the type is logged.
            logger.error("The search run failed (%s).", type(exc).__name__)
            reason, error = TerminationReason.CRITICAL_FAILURE, exc
        except BaseException:
            self._try_finish(TerminationReason.INTERRUPTED)
            raise
        return self._result(reason, persisted=self._try_finish(reason), error=error)

    def _process_jobs(self) -> TerminationReason:
        queue: deque[int] = deque()
        is_first_selection = True
        while True:
            reason = self._stop_reason()
            if reason is not None:
                return reason
            if not queue:
                # Select again when the queue is empty: jobs may have been
                # imported, become due, or lost their exclusion meanwhile.
                selection = self._select(store_coverage=is_first_selection)
                is_first_selection = False
                queue.extend(j for j in selection.due_job_ids if j not in self._handled)
                if not queue:
                    has_deferred_work = selection.waiting_jobs or selection.due_job_ids
                    return (TerminationReason.ALL_DEFERRED if has_deferred_work
                            else TerminationReason.NO_ELIGIBLE_WORK)
                continue  # the selection took time
            self._process(queue.popleft())

    def _stop_reason(self) -> TerminationReason | None:
        if self._recommendable >= self._limits.max_matches:
            return TerminationReason.MATCH_LIMIT
        if self._stop_requested():
            return TerminationReason.INTERRUPTED
        if self._remaining_seconds() <= 0:
            return TerminationReason.TIME_LIMIT
        if self._budget.is_exhausted():
            return TerminationReason.BUDGET_EXHAUSTED
        return None

    def _process(self, job_id: int) -> None:
        self._handled.add(job_id)
        job = self._claim(job_id)
        if job is None:
            return
        self._store(job, self._examine(job))

    def _examine(self, job: StoredJob) -> ProcessingResult:
        context = ProcessingContext(
            self._monotonic() + self._attempt_seconds(), self._monotonic
        )
        if context.remaining_seconds() <= 0:  # claiming the job took the rest
            return ProcessingResult.deferred("OUT_OF_TIME", timedelta(0))
        try:
            result = self._processor.process(job, context)
            if not isinstance(result, ProcessingResult):
                raise TypeError("The processor did not return a ProcessingResult.")
            return result
        except CriticalProcessingError:
            raise
        except Exception as exc:
            logger.warning("Processing job %d raised %s.", job.job_id, type(exc).__name__)
            return ProcessingResult.failed("UNEXPECTED_ERROR")

    # --- time ----------------------------------------------------------------

    def _elapsed_seconds(self) -> float:
        return self._monotonic() - self._started

    def _remaining_seconds(self) -> float:
        return self._limits.max_seconds - self._elapsed_seconds()

    def _attempt_seconds(self) -> float:
        return max(0.0, min(self._remaining_seconds(), self._limits.max_attempt_seconds))

    def _renew_lease(self) -> None:
        # Covers the attempt that may follow, whatever its length.
        assert self._run_id is not None
        repo.set_lease(
            self._conn, self._run_id,
            self._limits.max_attempt_seconds + self._limits.lease_grace_seconds,
        )

    def _today(self) -> date:
        return operational_today(self._now())

    # --- transactions --------------------------------------------------------

    def _begin(self) -> None:
        """Start a write transaction of the run. Must be its first statement."""
        self._conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        if self._run_id is not None:
            repo.require_ownership(self._conn, self._run_id)

    def _start(self) -> bool:
        """Create the run. Return False if another run is active."""
        with self._conn.transaction():
            self._begin()
            owner, is_expired = repo.lock_owner(self._conn)
            now = self._now()
            is_refused = owner is not None and not is_expired
            if not is_refused:
                if owner is not None:
                    repo.finish_run(self._conn, owner, TerminationReason.LEASE_EXPIRED, now)
                self._resolve_claims(now, is_crash=True)
            run_id = repo.insert_run(
                self._conn,
                mode=self._source.mode,
                source=self._source.name,
                policy_fingerprint=self._policy,
                max_matches=self._limits.max_matches,
                max_seconds=self._limits.max_seconds,
                started_at=now,
            )
            if is_refused:
                repo.finish_run(self._conn, run_id, TerminationReason.ALREADY_RUNNING, now)
            else:
                repo.set_lease(
                    self._conn, run_id,
                    self._limits.max_attempt_seconds + self._limits.lease_grace_seconds,
                )
        self._run_id = run_id
        return not is_refused

    def _resolve_claims(self, now: datetime, *, is_crash: bool) -> None:
        """Make interrupted jobs available again.

        After a crash the job itself may be the cause, so it counts as a failure
        and repeated crashes are delayed. An orderly interruption does not count.
        """
        for job_id, failures in repo.get_claims(self._conn):
            failures += is_crash
            delay = self._retry.interruption_delay(failures) if is_crash else timedelta(0)
            repo.settle_claim(
                self._conn, job_id, JobState.RETRYABLE_FAILURE,
                reason_code="INTERRUPTED",
                failure_count=failures,
                next_attempt_at=now + delay,
            )

    def _select(self, *, store_coverage: bool) -> Selection:
        selection = select_candidates(
            self._conn, self._source,
            policy_fingerprint=self._policy, as_of=self._today(), now=self._now(),
        )
        assert self._run_id is not None
        with self._conn.transaction():
            self._begin()
            self._renew_lease()
            if store_coverage:
                repo.add_to_counters(
                    self._conn, self._run_id,
                    active_jobs=selection.active_jobs,
                    filtered_jobs=selection.filtered_jobs,
                    settled_jobs=selection.settled_jobs,
                    waiting_jobs=selection.waiting_jobs,
                    due_jobs=len(selection.due_job_ids),
                )
        return selection

    def _claim(self, job_id: int) -> StoredJob | None:
        """Mark a job IN_PROGRESS and return its present data.

        Return None if it is no longer eligible, for example because it left the
        dataset or its employer was excluded after the selection.
        """
        assert self._run_id is not None
        with self._conn.transaction():
            self._begin()
            self._renew_lease()
            job = None
            if self._source.is_eligible(self._conn, job_id, self._today()):
                job = job_repository.get_job(self._conn, job_id)
            if job is None:
                repo.add_to_counters(self._conn, self._run_id, skipped_jobs=1)
                return None
            repo.claim_job(
                self._conn, job_id, self._run_id,
                content_hash=job.content_hash,
                policy_fingerprint=self._policy,
                attempted_at=self._now(),
            )
            repo.add_to_counters(self._conn, self._run_id, attempted_jobs=1)
        return job

    def _count_recommendable(self) -> int:
        """Count and store what the match limit applies to, in the open transaction."""
        assert self._run_id is not None
        count = len(find_recommendable_jobs(
            self._conn, self._source, policy_fingerprint=self._policy, as_of=self._today()))
        repo.set_recommendable_jobs(self._conn, self._run_id, count)
        return count

    def _count_earlier_matches(self) -> None:
        """Take over matches that earlier runs found but nobody delivered.

        Only stored facts are checked here. Before a real processor is used, the
        availability of these jobs must be verified again at this point, before
        they count; see "Mandatory re-verification" in the documentation.
        """
        with self._conn.transaction():
            self._begin()
            count = self._count_recommendable()
        self._recommendable = count

    def _store(self, job: StoredJob, result: ProcessingResult) -> None:
        """Store the result of an attempt.

        A verified match stays one only if it can be recommended now. Otherwise
        the job is deferred, so that it is neither counted nor settled.
        """
        assert self._run_id is not None
        recommendable = self._recommendable
        verification = result.verification
        is_unresolved = False
        with self._conn.transaction():
            self._begin()
            now = self._now()
            progress = repo.get_progress(self._conn, job.job_id)
            failures = 0 if progress is None else progress.failure_count
            if verification is not None:
                # Read again: the employer may have been resolved meanwhile.
                current = job_repository.get_job(self._conn, job.job_id)
                if (
                    current is None
                    or current.content_hash != job.content_hash
                    or not self._source.is_eligible(self._conn, job.job_id, self._today())
                ):
                    verification = None  # it does not apply to the present job
                    result = ProcessingResult.deferred("INPUTS_CHANGED", timedelta(0))
                elif current.company_id is None:
                    is_unresolved = True
                    failures += 1
                    result = ProcessingResult.deferred(
                        EMPLOYER_UNRESOLVED, self._retry.unresolved_delay(failures))

            next_attempt_at = None
            if result.state is JobState.RETRYABLE_FAILURE:
                failures += 1
                delay = self._retry.failure_delay(failures)
                next_attempt_at = now + max(delay, result.retry_after or delay)
            elif result.state is JobState.DEFERRED:
                delay = result.retry_after
                next_attempt_at = now + (self._retry.deferral_delay if delay is None else delay)
            else:
                failures = 0
            repo.settle_claim(
                self._conn, job.job_id, result.state,
                reason_code=result.reason_code,
                failure_count=failures,
                next_attempt_at=next_attempt_at,
            )
            if verification is not None:
                repo.insert_verified_match(
                    self._conn, job.job_id, self._run_id,
                    content_hash=job.content_hash,
                    policy_fingerprint=self._policy,
                    verification=verification,
                    verified_at=now,
                )
            repo.add_to_counters(
                self._conn, self._run_id,
                **{_RESULT_COUNTERS[result.state]: 1,
                   "unresolved_match_jobs": int(is_unresolved)},
            )
            if result.state is JobState.VERIFIED_MATCH:
                # Counted afresh: earlier matches may have become ineligible.
                recommendable = self._count_recommendable()
        self._recommendable = recommendable  # only after the commit

    def _try_finish(self, reason: TerminationReason) -> bool:
        """Close the run and release the lock; return whether that was stored."""
        if self._run_id is None:
            return False
        try:
            with self._conn.transaction():
                self._begin()
                now = self._now()
                self._resolve_claims(now, is_crash=False)
                repo.finish_run(self._conn, self._run_id, reason, now)
                repo.release_lock(self._conn)
        except (psycopg.Error, SearchLockLostError) as exc:
            logger.error("The end of the search run was not stored (%s).", type(exc).__name__)
            return False
        return True

    def _result(
        self, reason: TerminationReason, *, persisted: bool, error: Exception | None = None
    ) -> SearchRunResult:
        counters = None
        if self._run_id is not None:
            try:
                with self._conn.transaction():
                    counters = repo.get_counters(self._conn, self._run_id)
            except psycopg.Error:
                pass  # the connection is lost; the counters are in the database
        return SearchRunResult(
            run_id=self._run_id,
            reason=reason,
            counters=counters or RunCounters(),
            elapsed_seconds=self._elapsed_seconds(),
            state_persisted=persisted,
            error=error,
        )
