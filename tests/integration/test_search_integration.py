"""PostgreSQL integration tests for search runs (synthetic jobs and processors).

Skipped unless RUN_DB_INTEGRATION=1; see tests/integration/conftest.py for the
safety guards. A run commits after every step, so these tests use the
committed, self-dropping schema. No test waits: both clocks are injected, and
the lease, which uses the database clock, is expired by changing its row.
"""

from __future__ import annotations

import os
from datetime import timedelta

import psycopg
import pytest
from job_csv_data import csv_bytes, row
from search_fakes import START, VERIFICATION, FakeClock, FakeProcessor, verified

from job_hunter import company_repository as companies
from job_hunter import job_repository, manual_exclusion_service
from job_hunter import search_repository as repo
from job_hunter.candidate_selection import CsvCandidateSource
from job_hunter.clock import operational_today
from job_hunter.company_utils import normalize_company_name
from job_hunter.csv_import_service import apply_import
from job_hunter.job_csv import parse_jobs_csv
from job_hunter.job_processing import CriticalProcessingError, JobState, ProcessingResult
from job_hunter.job_screening import NoActiveDatasetError
from job_hunter.manual_exclusion_service import CompanyRef, ExclusionEnd
from job_hunter.recommendation_guard import (
    PublicationBlocker,
    find_publication_blockers,
    find_recommendable_jobs,
)
from job_hunter.search_orchestrator import (
    RetryPolicy,
    SearchLimits,
    SearchOrchestrator,
)
from job_hunter.search_repository import SearchLockLostError, TerminationReason

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

DAY = timedelta(days=1)
IDLE = psycopg.pq.TransactionStatus.IDLE
Reason = TerminationReason


class World:
    """A database with synthetic jobs named "Engineer N", and a clock."""

    def __init__(self, connect):
        self.connect = connect
        self.conn = connect()
        self.clock = FakeClock()

    def load(self, *rows, source="linsrael"):
        rows = [row(r) if isinstance(r, int) else r for r in rows]
        apply_import(self.conn, parse_jobs_csv(csv_bytes(rows)), source,
                     imported_at=self.clock.now())

    def processor(self, results=None, **options):
        results = {f"Engineer {n}" if isinstance(n, int) else n: r
                   for n, r in (results or {}).items()}
        return FakeProcessor(self.clock, results, **options)

    def search(self, processor, conn=None, source=None, **options):
        orchestrator = SearchOrchestrator(
            source or CsvCandidateSource(), processor,
            now=self.clock.now, monotonic=self.clock.monotonic, **options)
        return orchestrator.run(conn or self.conn)

    def job_id(self, number):
        found = self.conn.execute(
            "SELECT job_id FROM jobs WHERE job_url LIKE %s", (f"%/{4_000_000_000 + number}",)
        ).fetchone()
        return found[0]

    def progress(self, number):
        return repo.get_progress(self.conn, self.job_id(number))

    def states(self):
        return dict(self.conn.execute(
            "SELECT j.title, p.state FROM job_progress AS p JOIN jobs AS j USING (job_id)"
        ).fetchall())

    def count(self, table, conn=None):
        return (conn or self.conn).execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def company(self, name):
        """Return the ID of a company, creating it if necessary."""
        normalized = normalize_company_name(name)
        found = companies.find_companies_by_normalized_name(self.conn, normalized)
        return found[0].company_id if found else companies.insert_company(
            self.conn, name, normalized)

    def resolve(self, *numbers):
        """Resolve the employers of some or all jobs, as a later milestone will do."""
        for job_id, name in self.conn.execute(
            "SELECT job_id, company_name FROM jobs WHERE company_id IS NULL"
        ).fetchall():
            if not numbers or job_id in {self.job_id(n) for n in numbers}:
                self.conn.execute("UPDATE jobs SET company_id = %s WHERE job_id = %s",
                                  (self.company(name), job_id))

    def recommendable(self, policy="policy-1", source=None):
        """Return the titles of the jobs a report could contain now."""
        job_ids = find_recommendable_jobs(
            self.conn, source or CsvCandidateSource(), policy_fingerprint=policy,
            as_of=operational_today(self.clock.now()))
        return [job_repository.get_job(self.conn, job_id).title for job_id in job_ids]

    def exclude(self, name, days=None):
        company_id = self.company(name)
        today = operational_today(self.clock.now())
        companies.insert_company_exclusion(
            self.conn, company_id, today, None if days is None else today + days * DAY,
            excluded_at_is_estimated=False)
        return company_id

    def expire_lease(self):
        self.conn.execute(
            "UPDATE search_lock SET lease_expires_at = clock_timestamp() - interval '1 second'")

    def assert_lock_is_free(self):
        assert self.conn.execute(
            "SELECT run_id, lease_expires_at FROM search_lock").fetchall() == [(None, None)]


@pytest.fixture
def world(committed_schema):
    return World(committed_schema)


def titles(*numbers):
    return [f"Engineer {n}" for n in numbers]


# --- limits and termination --------------------------------------------------


def test_stops_at_exactly_three_matches(world):
    world.load(*range(1, 11))
    world.resolve()
    processor = world.processor({n: verified() for n in (2, 4, 5, 7)})
    result = world.search(processor)
    assert result.reason is Reason.MATCH_LIMIT
    assert processor.titles == titles(1, 2, 3, 4, 5)
    assert (result.counters.recommendable_jobs, world.count("verified_matches")) == (3, 3)
    assert world.recommendable() == titles(2, 4, 5)
    assert world.count("presented_jobs") == 0  # verified is not presented
    world.assert_lock_is_free()


@pytest.mark.parametrize("limit", [1, 2, 4])
def test_match_limit_is_configurable(world, limit):
    world.load(*range(1, 6))
    world.resolve()
    processor = world.processor({n: verified() for n in range(1, 6)})
    result = world.search(processor, limits=SearchLimits(max_matches=limit))
    assert (len(processor.titles), result.counters.recommendable_jobs) == (limit, limit)


def test_continues_until_no_work_is_left(world):
    world.load(*range(1, 6), row(6, title="Accountant"))
    world.resolve(2)
    world.exclude("Synthetic Company 5")
    result = world.search(world.processor({1: ProcessingResult.processed("NOT_CONFIRMED"),
                                           2: verified()}))
    assert result.reason is Reason.NO_ELIGIBLE_WORK
    counters = result.counters
    assert (counters.active_jobs, counters.filtered_jobs, counters.due_jobs) == (6, 2, 4)
    assert (counters.attempted_jobs, counters.processed_jobs, counters.non_match_jobs,
            counters.verified_jobs) == (4, 1, 2, 1)
    # An unverified suitable job is not a match.
    assert (counters.recommendable_jobs, world.count("verified_matches")) == (1, 1)

    stored = repo.get_run(world.conn, result.run_id)
    assert (stored.mode, stored.source, stored.max_matches, stored.max_seconds) == (
        "CSV", "linsrael", 3, 1800)
    assert (stored.outcome, stored.termination_reason) == ("COMPLETED", "NO_ELIGIBLE_WORK")
    assert (stored.started_at, stored.finished_at) == (START, START + timedelta(seconds=4))
    assert result.state_persisted and result.elapsed_seconds == 4


def test_time_limit_without_waiting(world):
    world.load(*range(1, 11))
    processor = world.processor(seconds=700)
    result = world.search(processor)
    # The third job starts in time and ends late; its result is kept.
    assert result.reason is Reason.TIME_LIMIT
    assert processor.titles == titles(1, 2, 3)
    assert processor.remaining == [300, 300, 300]
    assert result.counters.non_match_jobs == 3

    limits = SearchLimits(max_seconds=250)
    processor = world.processor(seconds=100)
    assert world.search(processor, limits=limits).reason is Reason.TIME_LIMIT
    assert processor.titles == titles(4, 5, 6)
    assert processor.remaining == [250, 150, 50]


def test_match_found_at_the_deadline_counts(world):
    world.load(1, 2)
    world.resolve()
    result = world.search(world.processor({1: verified()}, seconds=10),
                          limits=SearchLimits(max_matches=1, max_seconds=10))
    assert (result.reason, result.counters.recommendable_jobs) == (Reason.MATCH_LIMIT, 1)


def test_exhausted_budget_starts_no_work(world):
    world.load(*range(1, 5))
    processor = world.processor()

    class Budget:
        def is_exhausted(self):
            return len(processor.titles) >= 2

    result = world.search(processor, budget=Budget())
    assert (result.reason, processor.titles) == (Reason.BUDGET_EXHAUSTED, titles(1, 2))


def test_requested_stop(world):
    world.load(1, 2)
    processor = world.processor()
    result = world.search(processor, stop_requested=lambda: bool(processor.titles))
    assert (result.reason, processor.titles) == (Reason.INTERRUPTED, titles(1))
    assert repo.get_run(world.conn, result.run_id).outcome == "INTERRUPTED"


def test_missing_dataset_is_a_critical_failure(world):
    result = world.search(world.processor())
    assert result.reason is Reason.CRITICAL_FAILURE and result.state_persisted
    assert isinstance(result.error, NoActiveDatasetError)
    world.assert_lock_is_free()


# --- progress across runs ----------------------------------------------------


def test_repeated_runs_continue_without_repeating_work(world):
    world.load(*range(1, 8))
    limits = SearchLimits(max_seconds=3)
    seen = []
    for expected in (titles(1, 2, 3), titles(4, 5, 6), titles(7)):
        processor = world.processor()
        world.search(processor, limits=limits)
        assert processor.titles == expected
        seen += processor.titles
        world.clock.advance(hours=1)
    processor = world.processor()
    result = world.search(processor)
    assert (processor.titles, result.reason) == ([], Reason.NO_ELIGIBLE_WORK)
    assert result.counters.settled_jobs == 7
    assert world.count("job_progress") == 7


def test_failures_back_off_and_are_never_final(world):
    world.load(1)
    retry = RetryPolicy(base_delay=timedelta(hours=1), max_delay=timedelta(hours=2),
                        max_attempts=4, exhausted_delay=7 * DAY)
    delays = []
    for _ in range(5):
        processor = world.processor({1: ProcessingResult.failed("NETWORK")})
        result = world.search(processor, retry_policy=retry)
        assert processor.titles == titles(1)  # once per run
        assert (result.reason, result.counters.failed_jobs) == (Reason.ALL_DEFERRED, 1)
        progress = world.progress(1)
        delays.append((progress.next_attempt_at - world.clock.now()) / timedelta(hours=1))

        processor = world.processor()
        world.clock.current = progress.next_attempt_at - timedelta(seconds=1)
        result = world.search(processor, retry_policy=retry)
        assert (processor.titles, result.reason) == ([], Reason.ALL_DEFERRED)
        assert result.counters.waiting_jobs == 1
        world.clock.current = progress.next_attempt_at
    assert delays == [1, 2, 2, 168, 168]

    world.resolve()
    world.search(world.processor({1: verified()}))
    assert (world.progress(1).state, world.progress(1).failure_count) == (
        JobState.VERIFIED_MATCH, 0)


def test_deferral_is_not_a_failure(world):
    world.load(1, 2, 3)
    result = world.search(world.processor({
        1: ProcessingResult.deferred("DESCRIPTION_MISSING"),
        2: ProcessingResult.deferred("LATER", timedelta(hours=2)),
        3: ProcessingResult.failed("RATE_LIMIT", timedelta(days=3)),
    }))
    assert (result.counters.deferred_jobs, result.counters.failed_jobs) == (2, 1)
    first, second, third = (world.progress(n) for n in (1, 2, 3))
    assert (first.failure_count, first.reason_code) == (0, "DESCRIPTION_MISSING")
    assert first.next_attempt_at - first.attempted_at == DAY + timedelta(seconds=1)
    assert second.next_attempt_at - second.attempted_at == timedelta(hours=2, seconds=1)
    assert third.next_attempt_at - third.attempted_at == timedelta(days=3, seconds=1)


def test_immediately_due_job_is_not_repeated_in_the_same_run(world):
    world.load(1)
    processor = world.processor({1: ProcessingResult.deferred("LATER", timedelta(0))})
    result = world.search(processor)
    assert (processor.titles, result.reason) == (titles(1), Reason.ALL_DEFERRED)


def test_unexpected_exception_affects_only_its_job(world):
    world.load(1, 2, 3)
    result = world.search(world.processor({1: RuntimeError("private"), 2: lambda *_: None}))
    assert (result.reason, result.counters.failed_jobs, result.counters.non_match_jobs) == (
        Reason.ALL_DEFERRED, 2, 1)
    assert world.progress(1).reason_code == "UNEXPECTED_ERROR"


@pytest.mark.parametrize("failure", [ProcessingResult.failed("NETWORK"), RuntimeError("bug")],
                         ids=["reported", "raised"])
def test_many_failures_do_not_prevent_later_matches(world, failure):
    world.load(*range(1, 16))
    world.resolve()
    results = {n: failure for n in range(1, 13)}
    processor = world.processor(results | {n: verified() for n in (13, 14, 15)})
    result = world.search(processor)
    assert processor.titles == titles(*range(1, 16))
    assert (result.reason, result.error) == (Reason.MATCH_LIMIT, None)
    assert (result.counters.failed_jobs, result.counters.recommendable_jobs) == (12, 3)
    for number in range(1, 13):
        progress = world.progress(number)
        assert (progress.state, progress.failure_count) == (JobState.RETRYABLE_FAILURE, 1)
        assert progress.next_attempt_at > world.clock.now()


def test_failures_alone_end_with_the_ordinary_conditions(world):
    world.load(*range(1, 13))
    failures = {n: ProcessingResult.failed("NETWORK") for n in range(1, 13)}
    result = world.search(world.processor(failures), limits=SearchLimits(max_seconds=8))
    assert (result.reason, result.counters.failed_jobs) == (Reason.TIME_LIMIT, 8)
    result = world.search(world.processor(failures))
    assert (result.reason, result.counters.failed_jobs) == (Reason.ALL_DEFERRED, 4)


def test_changed_content_and_policy_are_processed_again(world):
    world.load(1, 2, 3)
    world.resolve()
    world.search(world.processor({3: verified()}))
    world.clock.advance(days=1)
    world.load(1, row(2, description="Changed."), row(3, applications_count="99"))
    processor = world.processor()
    world.search(processor)
    assert processor.titles == titles(2)  # applications do not matter

    world.clock.advance(days=1)
    processor = world.processor({3: verified()}, policy="policy-2")
    result = world.search(processor)
    assert sorted(processor.titles) == titles(1, 2, 3)
    # Job 3 was verified again, but it is still only one job to recommend.
    assert (result.counters.verified_jobs, result.counters.recommendable_jobs) == (1, 1)
    assert (world.recommendable(), world.recommendable("policy-2")) == ([], titles(3))
    assert result.reason is Reason.NO_ELIGIBLE_WORK
    assert world.count("verified_matches") == 2


def test_new_content_resets_failures(world):
    world.load(1)
    failing = {1: ProcessingResult.failed("NETWORK")}
    world.search(world.processor(failing))
    world.clock.advance(minutes=1)
    world.load(row(1, description="Changed."))
    world.search(world.processor(failing))  # due at once in spite of the back-off
    assert world.progress(1).failure_count == 1


def test_csv_replacement_preserves_progress(world):
    world.load(1, 2, 3, 4)
    world.search(world.processor(), limits=SearchLimits(max_seconds=2))
    world.clock.advance(days=1)
    world.load(2, 4, 5)  # 1 (processed) and 3 (not processed) disappear
    processor = world.processor()
    assert world.search(processor).counters.active_jobs == 3
    assert processor.titles == titles(4, 5)
    world.clock.advance(days=1)
    world.load(1, 3)
    processor = world.processor()
    world.search(processor)
    assert processor.titles == titles(3)


def test_new_jobs_and_failures_do_not_starve_old_ones(world):
    world.load(*range(10, 16))
    failure = ProcessingResult.failed("NETWORK")
    order = []
    for day in range(4):
        world.load(*range(10, 16), *range(1, day + 2))  # one new job, lower number, each day
        processor = world.processor({10: failure})
        world.search(processor, limits=SearchLimits(max_seconds=2))
        order += processor.titles
        world.clock.advance(days=1)
    # The old jobs, then the first new one, then the retry before later new jobs.
    assert order == titles(10, 11, 12, 13, 14, 15, 1, 10)


# --- employers ---------------------------------------------------------------


def test_expired_and_cancelled_exclusions_bring_jobs_back(world):
    world.load(1, 2, 3)
    world.exclude("Synthetic Company 1", days=1)
    world.exclude("Synthetic Company 2")
    processor = world.processor()
    assert world.search(processor).reason is Reason.NO_ELIGIBLE_WORK
    assert processor.titles == titles(3)

    world.clock.advance(days=1)
    processor = world.processor()
    world.search(processor)
    assert processor.titles == titles(1)

    manual_exclusion_service.remove(world.conn, CompanyRef(name="Synthetic Company 2"),
                                    as_of=operational_today(world.clock.now()))
    processor = world.processor()
    world.search(processor)
    assert processor.titles == titles(2)


def test_unresolved_and_incomplete_jobs_are_processed(world):
    world.load(row(1, company_name=""), row(2, description=""),
               row(3, company_name="A"), row(3, company_name="B"))
    processor = world.processor()
    world.search(processor)
    assert processor.titles == titles(1, 2, 3)


def test_job_is_checked_again_before_processing(world):
    world.load(1, 2, 3, 4)
    other = World(world.connect)

    def change_everything(_job, _context):
        other.exclude("Synthetic Company 2")
        other.load(1, 2, row(4, description="Changed."), 5)
        return ProcessingResult.non_match()

    processor = world.processor({1: change_everything})
    result = world.search(processor)
    # 2 is excluded, 3 is gone, 4 is used with its new content, 5 is found later.
    assert processor.titles == titles(1, 4, 5)
    assert result.counters.skipped_jobs == 2
    assert result.reason is Reason.NO_ELIGIBLE_WORK
    assert world.progress(2) is None
    current = job_repository.get_job(world.conn, world.job_id(4))
    assert world.progress(4).content_hash == current.content_hash


@pytest.mark.parametrize("change", ["exclusion", "content", "removal"])
def test_match_with_outdated_inputs_is_not_counted(world, change):
    world.load(1, 2)
    world.resolve()
    other = World(world.connect)

    def verify_slowly(_job, _context):
        if change == "exclusion":
            other.exclude("Synthetic Company 1")
        else:
            other.load(2, *([row(1, description="Changed.")] if change == "content" else []))
        return verified()

    result = world.search(world.processor({1: verify_slowly}))
    assert (result.counters.verified_jobs, result.counters.deferred_jobs) == (0, 1)
    assert world.count("verified_matches") == 0
    assert (world.progress(1).state, world.progress(1).reason_code) == (
        JobState.DEFERRED, "INPUTS_CHANGED")
    assert result.counters.recommendable_jobs == 0


# --- the match limit ---------------------------------------------------------


def test_unresolved_employers_do_not_count_and_the_search_continues(world):
    world.load(*range(1, 11))
    world.resolve(3, 6, 8, 9)
    # 1, 2, 4, 5 and 7 are verified too, but their employers are unknown.
    processor = world.processor({n: verified() for n in range(1, 11)})
    result = world.search(processor)
    assert (result.reason, processor.titles) == (Reason.MATCH_LIMIT, titles(*range(1, 9)))
    counters = result.counters
    assert (counters.recommendable_jobs, counters.verified_jobs, counters.deferred_jobs,
            counters.unresolved_match_jobs) == (3, 3, 5, 5)
    assert world.recommendable() == titles(3, 6, 8)
    assert world.count("verified_matches") == 8  # the evidence is kept


def test_unresolved_match_backs_off_and_returns_when_resolved(world):
    world.load(1)
    delays = []
    for _ in range(5):
        processor = world.processor({1: verified()})
        assert world.search(processor).reason is Reason.ALL_DEFERRED
        assert processor.titles == titles(1)
        progress = world.progress(1)
        assert (progress.state, progress.reason_code) == (
            JobState.DEFERRED, "EMPLOYER_UNRESOLVED")
        delays.append((progress.next_attempt_at - world.clock.now()) / DAY)
        processor = world.processor()
        assert world.search(processor).reason is Reason.ALL_DEFERRED
        assert processor.titles == []
        if len(delays) < 5:
            world.clock.current = progress.next_attempt_at
    assert delays == [1, 1, 1, 1, 7]

    world.resolve()  # no need to wait for the week to pass
    result = world.search(world.processor({1: verified()}))
    assert (result.reason, result.counters.recommendable_jobs) == (Reason.NO_ELIGIBLE_WORK, 1)
    assert world.progress(1).failure_count == 0


def test_employer_resolved_during_processing_counts(world):
    world.load(1)
    other = World(world.connect)

    def resolve_and_verify(_job, _context):
        other.resolve()
        return verified()

    result = world.search(world.processor({1: resolve_and_verify}))
    assert (result.counters.recommendable_jobs, world.recommendable()) == (1, titles(1))


@pytest.mark.parametrize("change", ["exclusion", "removal"])
def test_earlier_match_that_became_ineligible_is_replaced(world, change):
    world.load(*range(1, 7))
    world.resolve()
    other = World(world.connect)

    def change_and_verify(_job, _context):
        if change == "exclusion":
            other.exclude("Synthetic Company 1")
        else:
            other.load(*range(2, 7))
        return verified()

    processor = world.processor({n: verified() for n in range(1, 7)}
                                | {"Engineer 3": change_and_verify})
    result = world.search(processor)
    # The third match no longer completes the quota, because the first is gone.
    assert (result.reason, processor.titles) == (Reason.MATCH_LIMIT, titles(1, 2, 3, 4))
    assert (result.counters.verified_jobs, result.counters.recommendable_jobs) == (4, 3)
    assert world.recommendable() == titles(2, 3, 4)


def test_undelivered_matches_of_an_interrupted_run_are_kept(world):
    world.load(*range(1, 8))
    world.resolve()
    with pytest.raises(KeyboardInterrupt):
        world.search(world.processor({1: verified(), 2: verified(), 3: KeyboardInterrupt()}))
    assert world.recommendable() == titles(1, 2)

    # The next run completes the report instead of starting from zero.
    world.clock.advance(days=1)
    processor = world.processor({n: verified() for n in range(1, 8)})
    result = world.search(processor)
    assert (result.reason, processor.titles) == (Reason.MATCH_LIMIT, titles(4))
    assert (result.counters.verified_jobs, result.counters.recommendable_jobs) == (1, 3)
    assert world.recommendable() == titles(1, 2, 4)

    # Until they are delivered, there is nothing more to find.
    processor = world.processor()
    assert world.search(processor).reason is Reason.MATCH_LIMIT
    assert (processor.titles, world.recommendable()) == ([], titles(1, 2, 4))


def test_undelivered_match_survives_a_crash_and_a_csv_replacement(world):
    world.load(1, 2, 3)
    world.resolve()

    def verify_then_crash(world):
        conn = world.connect()
        processor = world.processor(
            {1: verified(), 2: lambda *_: (conn.close(), verified())[1]})
        return world.search(processor, conn=conn)

    assert not verify_then_crash(world).state_persisted
    assert world.recommendable() == titles(1)
    world.expire_lease()
    world.clock.advance(days=1)
    world.load(3)
    result = world.search(world.processor())
    assert result.counters.recommendable_jobs == 0  # not offered at present
    world.load(1, 3)
    processor = world.processor()
    result = world.search(processor)
    assert (processor.titles, result.counters.recommendable_jobs) == ([], 1)


# --- interruption and recovery -----------------------------------------------


def test_no_transaction_is_open_during_processing(world):
    world.load(1)
    seen = []

    def inspect(job, _context):
        seen.append(world.conn.info.transaction_status)
        observer = world.connect()
        # Earlier steps are committed, and nothing is locked.
        seen.append(repo.get_progress(observer, job.job_id).state)
        observer.execute("SELECT 1 FROM search_lock, job_progress, jobs, search_runs "
                         "FOR UPDATE NOWAIT")
        return ProcessingResult.non_match()

    assert world.search(world.processor({1: inspect})).state_persisted
    assert seen == [IDLE, JobState.IN_PROGRESS]


def production_connection(world):
    """A connection in the transaction mode of ``db.connect()``: no autocommit."""
    conn = world.connect()
    conn.autocommit = False
    return conn


def test_run_without_autocommit_commits_every_step(world):
    world.load(1, 2, 3)
    world.resolve()
    conn = production_connection(world)
    observer = world.connect()
    seen = []

    def inspect(result):
        def process(job, _context):
            assert conn.info.transaction_status == IDLE
            # Visible to others, so really committed; NOWAIT: nothing is locked.
            states = [state for state, in observer.execute(
                "SELECT state FROM job_progress ORDER BY job_id").fetchall()]
            owner, lease = observer.execute(
                "SELECT run_id, extract(epoch FROM lease_expires_at - clock_timestamp()) "
                "FROM search_lock FOR UPDATE NOWAIT").fetchone()
            observer.execute("SELECT 1 FROM job_progress, search_runs, jobs FOR UPDATE NOWAIT")
            seen.append((states, owner, 300 < lease <= 360))
            # Expire the lease: the next claim must renew it.
            world.expire_lease()
            return result
        return process

    with conn:  # as in production: "with db.connect() as conn"
        result = world.search(world.processor({
            1: inspect(verified()),
            2: inspect(ProcessingResult.failed("NETWORK")),
            3: inspect(ProcessingResult.non_match()),
        }), conn=conn)
        assert conn.info.transaction_status == IDLE  # nothing is left to commit
        # Stored before the block ends.
        assert repo.get_run(observer, result.run_id).termination_reason == "ALL_DEFERRED"
    assert conn.closed

    run_id = result.run_id
    assert seen == [
        (["IN_PROGRESS"], run_id, True),
        (["VERIFIED_MATCH", "IN_PROGRESS"], run_id, True),
        (["VERIFIED_MATCH", "RETRYABLE_FAILURE", "IN_PROGRESS"], run_id, True),
    ]
    assert (result.reason, result.state_persisted, result.error) == (
        Reason.ALL_DEFERRED, True, None)
    assert repo.get_counters(observer, run_id) == result.counters
    assert (result.counters.attempted_jobs, result.counters.recommendable_jobs) == (3, 1)
    assert world.recommendable() == titles(1)
    assert world.count("verified_matches") == 1
    world.assert_lock_is_free()


def test_lost_connection_without_autocommit_keeps_committed_results(world):
    world.load(1, 2)
    world.resolve()
    conn = production_connection(world)
    with conn:
        result = world.search(world.processor(
            {1: verified(), 2: lambda *_: (conn.close(), verified())[1]}), conn=conn)
    assert result.reason is Reason.CRITICAL_FAILURE and not result.state_persisted
    assert world.states() == {"Engineer 1": "VERIFIED_MATCH", "Engineer 2": "IN_PROGRESS"}

    # The next run, in the same mode, is refused, then takes over and completes.
    with production_connection(world) as conn:
        assert world.search(world.processor(), conn=conn).reason is Reason.ALREADY_RUNNING
        world.expire_lease()
        result = world.search(world.processor({2: verified()}), conn=conn)
    assert (result.reason, result.counters.recommendable_jobs) == (Reason.NO_ELIGIBLE_WORK, 2)
    world.assert_lock_is_free()


def test_open_implicit_transaction_is_refused(world):
    world.load(1)
    with production_connection(world) as conn:
        conn.execute("SELECT 1")  # opens a transaction without autocommit
        with pytest.raises(ValueError, match="open transaction"):
            world.search(world.processor(), conn=conn)
    assert world.count("search_runs") == 0


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_orderly_interruption_releases_everything(world, interruption):
    world.load(1, 2, 3)
    with pytest.raises(interruption):
        world.search(world.processor({2: interruption()}))
    run_id, = world.conn.execute("SELECT max(run_id) FROM search_runs").fetchone()
    assert repo.get_run(world.conn, run_id).termination_reason == "INTERRUPTED"
    counters = repo.get_counters(world.conn, run_id)
    assert (counters.attempted_jobs, counters.interrupted_jobs) == (2, 1)
    progress = world.progress(2)
    assert (progress.state, progress.reason_code, progress.failure_count) == (
        JobState.RETRYABLE_FAILURE, "INTERRUPTED", 0)
    world.assert_lock_is_free()

    processor = world.processor()
    assert world.search(processor).reason is Reason.NO_ELIGIBLE_WORK
    assert processor.titles == titles(3, 2)


def test_critical_failure_keeps_earlier_results(world):
    world.load(1, 2, 3)
    result = world.search(world.processor({2: CriticalProcessingError("bad key")}))
    assert result.reason is Reason.CRITICAL_FAILURE and result.state_persisted
    assert world.states() == {"Engineer 1": "NON_MATCH", "Engineer 2": "RETRYABLE_FAILURE"}
    assert world.progress(2).failure_count == 0  # not the fault of the job
    world.assert_lock_is_free()


def crash(world, number):
    """Lose the connection while job ``number`` is processed."""
    conn = world.connect()

    def lose_connection(_job, _context):
        conn.close()
        return verified()

    return world.search(world.processor({number: lose_connection}), conn=conn)


def test_crash_between_processing_and_storing_is_recovered(world):
    world.load(1, 2, 3)
    world.resolve()
    crashed = crash(world, 2)
    assert crashed.reason is Reason.CRITICAL_FAILURE and not crashed.state_persisted
    assert isinstance(crashed.error, psycopg.OperationalError)
    assert world.states() == {"Engineer 1": "NON_MATCH", "Engineer 2": "IN_PROGRESS"}
    assert world.count("verified_matches") == 0

    # The lease still protects the crashed run.
    assert world.search(world.processor()).reason is Reason.ALREADY_RUNNING
    world.expire_lease()
    world.clock.advance(minutes=10)
    processor = world.processor({2: verified()})
    result = world.search(processor)
    assert processor.titles == titles(3, 2)  # job 2 again: at least once
    assert result.counters.recommendable_jobs == 1
    old = repo.get_run(world.conn, crashed.run_id)
    assert (old.outcome, old.termination_reason, old.finished_at) == (
        "INTERRUPTED", "LEASE_EXPIRED", START + timedelta(minutes=10, seconds=2))
    assert repo.get_counters(world.conn, crashed.run_id).interrupted_jobs == 1


def test_job_that_crashes_every_run_is_delayed(world):
    world.load(1)
    delays = []
    for _ in range(3):
        crash(world, 1)
        world.expire_lease()
        world.search(world.processor(), stop_requested=lambda: True)
        progress = world.progress(1)
        assert progress.state is JobState.RETRYABLE_FAILURE
        delays.append(progress.next_attempt_at - world.clock.now())
        world.clock.current = progress.next_attempt_at
    assert delays == [timedelta(0), timedelta(hours=1), timedelta(hours=2)]


def test_server_side_disconnect(world, server_pid):
    world.load(1, 2)
    conn = world.connect()
    pid = server_pid(conn)

    def terminate(_job, _context):
        world.conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        return ProcessingResult.non_match()

    result = world.search(world.processor({1: terminate}), conn=conn)
    assert result.reason is Reason.CRITICAL_FAILURE and not result.state_persisted
    assert world.states() == {"Engineer 1": "IN_PROGRESS"}


@pytest.mark.parametrize("function", ["settle_claim", "insert_verified_match", "add_to_counters",
                                      "set_recommendable_jobs"])
def test_failed_storing_is_rolled_back_completely(world, monkeypatch, function):
    world.load(1)
    world.resolve()
    original = getattr(repo, function)

    def write_and_fail(conn, *args, **options):
        result = original(conn, *args, **options)
        is_storing = world.count("verified_matches", conn) == 1  # not an earlier step
        if is_storing or function == "settle_claim":
            monkeypatch.setattr(repo, function, original)
            conn.execute("SELECT 1/0")
        return result

    monkeypatch.setattr(repo, function, write_and_fail)
    result = world.search(world.processor({1: verified()}))
    assert result.reason is Reason.CRITICAL_FAILURE and result.state_persisted
    assert isinstance(result.error, psycopg.errors.DivisionByZero)
    assert world.count("verified_matches") == 0
    assert (result.counters.attempted_jobs, result.counters.verified_jobs) == (1, 0)
    assert world.states() == {"Engineer 1": "RETRYABLE_FAILURE"}
    world.assert_lock_is_free()


# --- overlapping runs --------------------------------------------------------


def test_second_run_is_refused_while_the_first_works(world):
    world.load(1, 2)
    second = []

    def search_again(_job, _context):
        processor = world.processor()
        second.append((world.search(processor, conn=world.connect()), processor.titles))
        return ProcessingResult.non_match()

    first = world.search(world.processor({1: search_again}))
    (refused, processed), = second
    assert (refused.reason, processed) == (Reason.ALREADY_RUNNING, [])
    stored = repo.get_run(world.conn, refused.run_id)
    assert (stored.outcome, stored.termination_reason) == ("REFUSED", "ALREADY_RUNNING")
    assert (first.reason, first.counters.non_match_jobs) == (Reason.NO_ELIGIBLE_WORK, 2)


def test_simultaneous_starts_admit_one_run(world, background, wait_until_blocked, server_pid):
    world.load(1)
    first, second = world.connect(), world.connect()
    first_pid, second_pid = server_pid(first), server_pid(second)
    processor = world.processor()
    with first.transaction():
        repo.lock_owner(first)  # the first run is starting
        call = background(lambda: world.search(processor, conn=second))
        wait_until_blocked(world.conn, call, waiter=second_pid, holder=first_pid)
        run_id = repo.insert_run(
            first, mode=repo.SearchMode.CSV, source="linsrael", policy_fingerprint="p",
            max_matches=1, max_seconds=1, started_at=START)
        repo.set_lease(first, run_id, 60)
    assert call.outcome().reason is Reason.ALREADY_RUNNING
    assert processor.titles == []


def test_overtaken_run_cannot_store_anything(world):
    world.load(1, 2)
    successor = []

    def stall(_job, _context):
        world.expire_lease()
        conn = world.connect()
        successor.append(world.search(world.processor(), conn=conn))
        return verified()

    stale = world.search(world.processor({1: stall}), conn=world.connect())
    assert stale.reason is Reason.CRITICAL_FAILURE and not stale.state_persisted
    assert isinstance(stale.error, SearchLockLostError)
    assert successor[0].counters.non_match_jobs == 2
    assert world.states() == {"Engineer 1": "NON_MATCH", "Engineer 2": "NON_MATCH"}
    assert world.count("verified_matches") == 0
    assert repo.get_run(world.conn, stale.run_id).termination_reason == "LEASE_EXPIRED"


def test_expired_lease_that_nobody_took_is_still_owned(world):
    world.load(1, 2)

    def overrun(_job, _context):
        world.expire_lease()
        return ProcessingResult.non_match()

    result = world.search(world.processor({1: overrun}))
    assert (result.reason, result.counters.non_match_jobs) == (Reason.NO_ELIGIBLE_WORK, 2)


# --- publication groundwork --------------------------------------------------


def test_publication_blockers(world):
    world.load(1)
    job_id = world.job_id(1)
    today = operational_today(world.clock.now())

    def blockers(policy="policy-1", as_of=today):
        return find_publication_blockers(
            world.conn, CsvCandidateSource(), job_id, policy_fingerprint=policy, as_of=as_of)

    kinds = PublicationBlocker
    assert blockers() == {kinds.NOT_VERIFIED, kinds.EMPLOYER_UNRESOLVED}
    world.search(world.processor({1: verified()}))
    # Verified without a resolved employer: deferred, so it must be verified again.
    assert blockers() == {kinds.NOT_VERIFIED, kinds.EMPLOYER_UNRESOLVED}
    world.resolve()
    assert blockers() == {kinds.NOT_VERIFIED}
    world.search(world.processor({1: verified()}))
    assert blockers() == set()
    world.exclude("Synthetic Company 1", days=1)
    assert blockers() == {kinds.EMPLOYER_EXCLUDED}
    assert blockers(as_of=today + DAY) == set()
    assert blockers("policy-2", today + DAY) == {kinds.NOT_VERIFIED}
    world.load(2)
    assert blockers(as_of=today + DAY) == {kinds.NOT_ELIGIBLE}
    world.load(row(1, description="Changed."))
    assert blockers(as_of=today + DAY) == {kinds.NOT_VERIFIED}
    with pytest.raises(LookupError):
        find_publication_blockers(
            world.conn, CsvCandidateSource(), 0, policy_fingerprint="p", as_of=today)


def test_presented_job_is_never_processed_or_presented_again(world):
    world.load(1)
    world.resolve()
    world.search(world.processor({1: verified()}))
    insert = ("INSERT INTO presented_jobs (job_id, match_id, presented_at) "
              "SELECT job_id, match_id, now() FROM verified_matches")
    assert world.recommendable() == titles(1)
    world.conn.execute(insert)
    assert world.recommendable() == []
    with pytest.raises(psycopg.errors.UniqueViolation):
        world.conn.execute(insert)
    world.load(row(1, description="Changed."))
    processor = world.processor(policy="policy-2")
    result = world.search(processor)
    assert (processor.titles, result.counters.settled_jobs) == ([], 1)
    assert PublicationBlocker.ALREADY_PRESENTED in find_publication_blockers(
        world.conn, CsvCandidateSource(), world.job_id(1), policy_fingerprint="policy-2",
        as_of=operational_today(world.clock.now()))


def test_only_a_verified_match_of_the_job_can_be_presented(world):
    world.load(1, 2)
    world.search(world.processor({1: verified()}))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        world.conn.execute(
            "INSERT INTO presented_jobs SELECT %s, match_id, now() FROM verified_matches",
            (world.job_id(2),))
    assert world.conn.execute(
        "SELECT verification_kind, verification_url FROM verified_matches"
    ).fetchall() == [(VERIFICATION.kind.value, VERIFICATION.url)]


# --- size --------------------------------------------------------------------


def test_large_dataset_is_selected_with_few_queries(world, monkeypatch):
    world.load(*range(16_000))
    statements = []
    original = psycopg.Cursor.execute

    def execute(cursor, query, *args, **options):
        statements.append(query)
        return original(cursor, query, *args, **options)

    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    result = world.search(world.processor(), limits=SearchLimits(max_seconds=5))
    assert (result.counters.due_jobs, result.counters.non_match_jobs) == (16_000, 5)
    assert world.count("job_progress") == 5  # the dataset is not copied
    assert len(statements) < 150
