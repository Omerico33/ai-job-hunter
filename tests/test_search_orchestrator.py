"""Unit tests for limits, retry delays, and candidate order (no database).

Runs are tested with PostgreSQL in tests/integration/test_search_integration.py,
because their guarantees depend on real transactions and locks.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import psycopg
import pytest
from search_fakes import START, FakeClock, FakeProcessor

from job_hunter.candidate_selection import CandidatePool, CsvCandidateSource, order_candidates
from job_hunter.job_processing import ProcessingResult
from job_hunter.search_orchestrator import (
    RetryPolicy,
    SearchLimits,
    SearchOrchestrator,
    _Run,
)
from job_hunter.search_repository import (
    CandidateRow,
    RunCounters,
    RunOutcome,
    TerminationReason,
    add_to_counters,
)

HOUR = timedelta(hours=1)


def test_default_limits():
    assert (SearchLimits().max_matches, SearchLimits().max_seconds) == (3, 1800)


@pytest.mark.parametrize("name", ["max_matches", "max_seconds", "max_attempt_seconds",
                                  "lease_grace_seconds"])
@pytest.mark.parametrize("value", [0, -1, 1.5, True])
def test_limits_must_be_positive_integers(name, value):
    with pytest.raises(ValueError, match=name):
        SearchLimits(**{name: value})


def test_failure_delays_grow_and_stay_bounded():
    policy = RetryPolicy(base_delay=HOUR, max_delay=3 * HOUR, max_attempts=5,
                         exhausted_delay=100 * HOUR)
    assert [policy.failure_delay(n) / HOUR for n in range(1, 8)] == [1, 2, 3, 3, 100, 100, 100]
    assert [policy.interruption_delay(n) / HOUR for n in (1, 2, 5)] == [0, 2, 100]
    assert [policy.unresolved_delay(n) / HOUR for n in (1, 4, 5)] == [24, 24, 100]
    assert policy.failure_delay(10_000) == 100 * HOUR


@pytest.mark.parametrize("arguments", [
    {"max_attempts": 0}, {"base_delay": timedelta(0)}, {"base_delay": timedelta(days=2)},
    {"exhausted_delay": HOUR}, {"deferral_delay": -HOUR},
])
def test_invalid_retry_policies(arguments):
    with pytest.raises(ValueError):
        RetryPolicy(**arguments)


def test_every_reason_has_an_outcome():
    outcomes = {reason: reason.outcome for reason in TerminationReason}
    assert outcomes.pop(TerminationReason.CRITICAL_FAILURE) is RunOutcome.FAILED
    assert outcomes.pop(TerminationReason.ALREADY_RUNNING) is RunOutcome.REFUSED
    assert outcomes.pop(TerminationReason.INTERRUPTED) is RunOutcome.INTERRUPTED
    assert outcomes.pop(TerminationReason.LEASE_EXPIRED) is RunOutcome.INTERRUPTED
    assert set(outcomes.values()) == {RunOutcome.COMPLETED}


def test_derived_counters():
    counters = RunCounters(attempted_jobs=9, processed_jobs=1, non_match_jobs=2,
                           verified_jobs=1, failed_jobs=2, deferred_jobs=2)
    assert (counters.successful_jobs, counters.interrupted_jobs) == (4, 1)


def test_unknown_counters_never_reach_sql():
    with pytest.raises(ValueError):
        add_to_counters(mock.Mock(), 1, **{"run_id = 0; --": 1})


def test_source_name_is_validated():
    with pytest.raises(ValueError):
        CsvCandidateSource("Not valid")


def test_a_connection_in_a_transaction_is_refused():
    conn = mock.Mock()
    conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
    clock = FakeClock()
    with pytest.raises(ValueError, match="open transaction"):
        SearchOrchestrator(CsvCandidateSource(), FakeProcessor(clock)).run(conn)
    conn.execute.assert_not_called()


def test_processor_is_not_started_if_claiming_the_job_took_the_remaining_time():
    clock = FakeClock()
    processor = FakeProcessor(clock)
    orchestrator = SearchOrchestrator(
        CsvCandidateSource(), processor, limits=SearchLimits(max_seconds=10),
        monotonic=clock.monotonic)
    run = _Run(orchestrator, mock.Mock())
    clock.advance(10)
    assert run._examine(mock.Mock()) == ProcessingResult.deferred("OUT_OF_TIME", timedelta(0))
    assert processor.titles == []


def candidate(job_id, state=None, *, seen=0, attempted=None, due=None, content="c", policy="p",
              presented=False, resolved=True, reason=None):
    def at(hours):
        return None if hours is None else START + hours * HOUR
    return CandidateRow(
        job_id, at(seen), "c", presented, resolved, state,
        None if state is None else content, None if state is None else policy,
        at(due), at(attempted), reason,
    )


def select(*rows, active=None):
    pool = CandidatePool(active or len(rows), tuple(row.job_id for row in rows))
    return order_candidates(rows, pool, policy_fingerprint="p", now=START + 10 * HOUR)


def test_due_jobs_are_ordered_by_waiting_time_then_id():
    selection = select(
        candidate(1, seen=9),
        candidate(2, "RETRYABLE_FAILURE", attempted=1, due=5),
        candidate(3, "NON_MATCH", attempted=4, content="old"),
        candidate(4, "NON_MATCH", attempted=6, policy="old"),
        candidate(6, seen=5),
        candidate(5, seen=5),
        candidate(7, "DEFERRED", attempted=1, due=10),  # due exactly now
        candidate(8, "IN_PROGRESS", attempted=8),
    )
    assert selection.due_job_ids == (3, 2, 5, 6, 4, 8, 1, 7)


def test_settled_and_waiting_jobs_are_not_due():
    selection = select(
        candidate(1, "NON_MATCH", attempted=1),
        candidate(2, "PROCESSED", attempted=1),
        candidate(3, "VERIFIED_MATCH", attempted=1),
        candidate(4, "NON_MATCH", attempted=1, content="old", presented=True),
        candidate(5, "RETRYABLE_FAILURE", attempted=9, due=11),
        candidate(6, "DEFERRED", attempted=9, due=11),
        candidate(7, "DEFERRED", attempted=9, due=11, policy="old"),  # outdated: due
        active=10,
    )
    assert selection.due_job_ids == (7,)
    assert (selection.active_jobs, selection.filtered_jobs, selection.settled_jobs,
            selection.waiting_jobs) == (10, 3, 4, 2)


def test_employer_resolution_decides_about_verified_matches():
    unresolved = {"attempted": 9, "due": 33, "reason": "EMPLOYER_UNRESOLVED"}
    selection = select(
        candidate(1, "DEFERRED", resolved=False, **unresolved),  # waits
        candidate(2, "DEFERRED", resolved=True, **unresolved),  # resolved meanwhile
        candidate(3, "VERIFIED_MATCH", attempted=8, resolved=True),
        candidate(4, "VERIFIED_MATCH", attempted=8, resolved=False),  # resolution withdrawn
        candidate(5, "NON_MATCH", attempted=8, resolved=False),
    )
    assert selection.due_job_ids == (4, 2)
    assert (selection.waiting_jobs, selection.settled_jobs) == (1, 2)
