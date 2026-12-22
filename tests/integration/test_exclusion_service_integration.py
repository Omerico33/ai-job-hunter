"""PostgreSQL integration tests for job_hunter.exclusion_service.

Skipped unless RUN_DB_INTEGRATION=1. Most tests use the rollback-only isolated
schemas from tests/integration/conftest.py; the concurrency tests use the
committed, self-dropping schema. All data is synthetic.
"""

from __future__ import annotations

import datetime as dt
import os

import psycopg
import pytest

from job_hunter import company_repository as repo
from job_hunter import db, migrations
from job_hunter import exclusion_service as svc
from job_hunter.company_repository import (
    CompanyExclusion,
    ExclusionOperation,
    ExclusionSnapshot,
    ExclusionSource,
)
from job_hunter.exclusion_service import (
    ActiveExclusionError,
    CompanyNotFoundError,
    ExclusionConflictError,
    ExclusionNotFoundError,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

MANUAL = ExclusionSource.MANUAL
APPLY = ExclusionSource.APPLY_FEEDBACK
JAN_15 = dt.date(2030, 1, 15)
MAY_15 = dt.date(2030, 5, 15)
INTRANS = psycopg.pq.TransactionStatus.INTRANS


def new_company(conn: psycopg.Connection, name: str = "Synthetic Co") -> int:
    return repo.insert_company(conn, name, name.lower())


def create(conn, company_id, **overrides) -> svc.ExclusionChange:
    kwargs = dict(excluded_at=JAN_15, excluded_until=MAY_15,
                  excluded_at_is_estimated=False, reason=None, source=MANUAL)
    kwargs.update(overrides)
    return svc.create_exclusion(conn, company_id, **kwargs)


def reexclude(conn, company_id, as_of, excluded_at, excluded_until, source=APPLY):
    return svc.reexclude_company(
        conn, company_id, as_of=as_of, excluded_at=excluded_at,
        excluded_until=excluded_until, excluded_at_is_estimated=False, source=source,
    )


def assert_history_consistent(conn, company_id) -> list[repo.ExclusionHistoryEvent]:
    """History chains correctly and ends in the current record."""
    history = repo.get_exclusion_history(conn, company_id)
    ids = [event.event_id for event in history]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    for before, after in zip(history, history[1:]):
        assert after.previous == before.resulting
    current = repo.get_company_exclusion(conn, company_id)
    if history:
        assert current is not None and history[-1].resulting == current.snapshot()
    return history


# --- create ------------------------------------------------------------------


def test_create_persists_record_and_one_create_event(db_conn):
    company_id = new_company(db_conn)

    change = create(db_conn, company_id, reason="applied", source=APPLY,
                    event_reason="user chose APPLY")

    expected = CompanyExclusion(company_id, JAN_15, MAY_15, False, "applied")
    assert change.changed and change.exclusion == expected
    assert repo.get_company_exclusion(db_conn, company_id) == expected
    [event] = assert_history_consistent(db_conn, company_id)
    assert event.event_id == change.event_id
    assert (event.operation, event.source) == (ExclusionOperation.CREATE, APPLY)
    assert event.previous is None
    assert event.resulting == expected.snapshot()
    assert event.event_reason == "user chose APPLY"


def test_repeated_identical_create_is_idempotent(db_conn):
    company_id = new_company(db_conn)
    first = create(db_conn, company_id)

    second = create(db_conn, company_id)
    third = create(db_conn, company_id)

    assert not second.changed and not third.changed
    assert second.exclusion == first.exclusion and second.event_id is None
    assert len(repo.get_exclusion_history(db_conn, company_id)) == 1


def test_create_never_overwrites_a_different_record(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id)

    with pytest.raises(ExclusionConflictError):
        create(db_conn, company_id, excluded_until=dt.date(2030, 9, 15))

    assert repo.get_company_exclusion(db_conn, company_id).excluded_until == MAY_15
    assert len(repo.get_exclusion_history(db_conn, company_id)) == 1


def test_create_for_missing_company_is_rejected(db_conn):
    row = db_conn.execute("SELECT COALESCE(MAX(company_id), 0) + 1000 FROM companies").fetchone()
    with pytest.raises(CompanyNotFoundError):
        create(db_conn, row[0])


def test_legacy_import_keeps_estimated_dates_flagged(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id, excluded_at_is_estimated=True,
           source=ExclusionSource.LEGACY_IMPORT)

    assert repo.get_company_exclusion(db_conn, company_id).excluded_at_is_estimated is True
    [event] = repo.get_exclusion_history(db_conn, company_id)
    assert event.source is ExclusionSource.LEGACY_IMPORT
    assert event.resulting.excluded_at_is_estimated is True

    # Later manual edits keep the flag unless it is changed explicitly.
    svc.edit_exclusion(db_conn, company_id, excluded_at=JAN_15, excluded_until=None,
                       excluded_at_is_estimated=True, reason=None, source=MANUAL)
    history = assert_history_consistent(db_conn, company_id)
    assert history[-1].previous.excluded_at_is_estimated is True
    assert history[-1].resulting.excluded_at_is_estimated is True


# --- re-exclusion ------------------------------------------------------------


def test_reexclude_on_expiration_day_replaces_record_and_keeps_history(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id, excluded_at_is_estimated=True, reason="old",
           source=ExclusionSource.LEGACY_IMPORT)

    change = reexclude(db_conn, company_id, MAY_15, MAY_15, dt.date(2030, 9, 15))

    assert change.changed
    assert repo.get_company_exclusion(db_conn, company_id) == CompanyExclusion(
        company_id, MAY_15, dt.date(2030, 9, 15), False, None
    )
    history = assert_history_consistent(db_conn, company_id)
    assert [e.operation for e in history] == [ExclusionOperation.CREATE, ExclusionOperation.REEXCLUDE]
    assert history[-1].previous == ExclusionSnapshot(JAN_15, MAY_15, True, "old")


@pytest.mark.parametrize(
    "excluded_at, excluded_until, as_of",
    [
        (JAN_15, MAY_15, dt.date(2030, 5, 14)),            # last excluded day
        (JAN_15, None, dt.date(2099, 1, 1)),               # indefinite
        (dt.date(2031, 1, 1), dt.date(2031, 5, 1), JAN_15),  # future-dated
    ],
    ids=["active", "indefinite", "future-dated"],
)
def test_reexclude_never_overwrites_an_unexpired_exclusion(db_conn, excluded_at, excluded_until, as_of):
    company_id = new_company(db_conn)
    create(db_conn, company_id, excluded_at=excluded_at, excluded_until=excluded_until)
    before = repo.get_company_exclusion(db_conn, company_id)

    with pytest.raises(ActiveExclusionError):
        reexclude(db_conn, company_id, as_of, as_of, None)

    assert repo.get_company_exclusion(db_conn, company_id) == before
    assert len(repo.get_exclusion_history(db_conn, company_id)) == 1


def test_repeated_reexclude_does_not_extend_or_duplicate(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id)
    first = reexclude(db_conn, company_id, dt.date(2030, 6, 1), dt.date(2030, 6, 1), dt.date(2030, 10, 1))

    repeated = reexclude(db_conn, company_id, dt.date(2030, 6, 2), dt.date(2030, 6, 1), dt.date(2030, 10, 1))

    assert first.changed and not repeated.changed
    assert repo.get_company_exclusion(db_conn, company_id).excluded_until == dt.date(2030, 10, 1)
    assert len(repo.get_exclusion_history(db_conn, company_id)) == 2


def test_reexclude_without_record_is_rejected(db_conn):
    company_id = new_company(db_conn)
    with pytest.raises(ExclusionNotFoundError):
        reexclude(db_conn, company_id, JAN_15, JAN_15, MAY_15)


# --- manual edits ------------------------------------------------------------


def test_manual_extension_and_shortening_are_recorded(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id)

    def edit(until):
        return svc.edit_exclusion(db_conn, company_id, excluded_at=JAN_15, excluded_until=until,
                                  excluded_at_is_estimated=False, reason=None, source=MANUAL)

    assert edit(dt.date(2030, 9, 15)).changed   # extension
    assert edit(dt.date(2030, 2, 15)).changed   # shortening
    assert not edit(dt.date(2030, 2, 15)).changed  # identical repeat

    history = assert_history_consistent(db_conn, company_id)
    assert [(e.previous and e.previous.excluded_until, e.resulting.excluded_until) for e in history] == [
        (None, MAY_15),
        (MAY_15, dt.date(2030, 9, 15)),
        (dt.date(2030, 9, 15), dt.date(2030, 2, 15)),
    ]
    assert svc.is_company_eligible(db_conn, company_id, as_of=dt.date(2030, 2, 15))


def test_edit_without_record_is_rejected(db_conn):
    company_id = new_company(db_conn)
    with pytest.raises(ExclusionNotFoundError):
        svc.edit_exclusion(db_conn, company_id, excluded_at=JAN_15, excluded_until=None,
                           excluded_at_is_estimated=False, reason=None, source=MANUAL)
    assert repo.get_exclusion_history(db_conn, company_id) == []


# --- cancellation ------------------------------------------------------------


@pytest.mark.parametrize("excluded_until", [MAY_15, None], ids=["finite", "indefinite"])
def test_cancel_ends_exclusion_on_as_of_and_preserves_previous(db_conn, excluded_until):
    company_id = new_company(db_conn)
    create(db_conn, company_id, excluded_until=excluded_until, reason="applied", source=APPLY)
    cancel_day = dt.date(2030, 3, 1)
    assert not svc.is_company_eligible(db_conn, company_id, as_of=cancel_day)

    change = svc.cancel_exclusion(db_conn, company_id, as_of=cancel_day, source=MANUAL,
                                  event_reason="entered by mistake")

    assert change.exclusion == CompanyExclusion(company_id, JAN_15, cancel_day, False, "applied")
    assert not svc.is_company_eligible(db_conn, company_id, as_of=cancel_day - dt.timedelta(days=1))
    assert svc.is_company_eligible(db_conn, company_id, as_of=cancel_day)
    event = assert_history_consistent(db_conn, company_id)[-1]
    assert event.operation is ExclusionOperation.CANCEL
    assert event.previous == ExclusionSnapshot(JAN_15, excluded_until, False, "applied")
    assert event.event_reason == "entered by mistake"


def test_cancel_future_dated_exclusion_means_it_never_starts(db_conn):
    company_id = new_company(db_conn)
    start = dt.date(2031, 1, 1)
    create(db_conn, company_id, excluded_at=start, excluded_until=dt.date(2031, 5, 1))

    svc.cancel_exclusion(db_conn, company_id, as_of=JAN_15, source=MANUAL)

    assert repo.get_company_exclusion(db_conn, company_id).excluded_until == start
    for day in (JAN_15, start, dt.date(2031, 3, 1)):
        assert svc.is_company_eligible(db_conn, company_id, as_of=day)


def test_repeated_cancel_is_idempotent(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id, excluded_until=None)
    svc.cancel_exclusion(db_conn, company_id, as_of=dt.date(2030, 3, 1), source=MANUAL)

    again = svc.cancel_exclusion(db_conn, company_id, as_of=dt.date(2030, 3, 1), source=MANUAL)
    later = svc.cancel_exclusion(db_conn, company_id, as_of=dt.date(2030, 4, 1), source=MANUAL)

    assert not again.changed and not later.changed
    assert repo.get_company_exclusion(db_conn, company_id).excluded_until == dt.date(2030, 3, 1)
    assert len(repo.get_exclusion_history(db_conn, company_id)) == 2


def test_cancel_without_record_is_rejected(db_conn):
    company_id = new_company(db_conn)
    with pytest.raises(ExclusionNotFoundError):
        svc.cancel_exclusion(db_conn, company_id, as_of=JAN_15, source=MANUAL)


# --- eligibility -------------------------------------------------------------


@pytest.mark.parametrize(
    "as_of, eligible",
    [
        (dt.date(2030, 1, 14), True),   # future-dated: not active before its start
        (JAN_15, False),
        (dt.date(2030, 5, 14), False),
        (MAY_15, True),                 # eligible again on excluded_until
        (dt.date(2031, 1, 1), True),    # natural expiration needs no update
    ],
)
def test_eligibility_boundaries(db_conn, as_of, eligible):
    company_id = new_company(db_conn)
    create(db_conn, company_id)
    assert svc.is_company_eligible(db_conn, company_id, as_of=as_of) is eligible


def test_indefinite_exclusion_and_unexcluded_company(db_conn):
    excluded = new_company(db_conn, "Forever Co")
    free = new_company(db_conn, "Free Co")
    create(db_conn, excluded, excluded_until=None)
    assert svc.is_company_eligible(db_conn, excluded, as_of=dt.date(2099, 12, 31)) is False
    assert svc.is_company_eligible(db_conn, free, as_of=JAN_15) is True


# --- history ordering --------------------------------------------------------


def test_history_is_per_company_and_in_operation_order(db_conn):
    first = new_company(db_conn, "First Co")
    second = new_company(db_conn, "Second Co")
    create(db_conn, first)
    create(db_conn, second, excluded_until=None)
    svc.edit_exclusion(db_conn, first, excluded_at=JAN_15, excluded_until=dt.date(2030, 7, 1),
                       excluded_at_is_estimated=False, reason="extended", source=MANUAL)
    svc.cancel_exclusion(db_conn, second, as_of=dt.date(2030, 2, 1), source=MANUAL)
    svc.cancel_exclusion(db_conn, first, as_of=dt.date(2030, 3, 1), source=MANUAL)
    reexclude(db_conn, first, dt.date(2030, 4, 1), dt.date(2030, 4, 1), dt.date(2030, 8, 1))

    history = assert_history_consistent(db_conn, first)
    assert [e.operation for e in history] == [
        ExclusionOperation.CREATE, ExclusionOperation.EDIT,
        ExclusionOperation.CANCEL, ExclusionOperation.REEXCLUDE,
    ]
    assert all(e.company_id == first for e in history)
    assert repo.get_exclusion_history(db_conn, first) == history  # stable
    assert [e.operation for e in assert_history_consistent(db_conn, second)] == [
        ExclusionOperation.CREATE, ExclusionOperation.CANCEL,
    ]


def test_backfilled_exclusion_continues_its_history(empty_schema):
    conn, _schema_name = empty_schema
    db.initialize_schema(conn)
    company_id = new_company(conn)
    repo.insert_company_exclusion(conn, company_id, JAN_15, None,
                                  excluded_at_is_estimated=True, reason="legacy")
    migrations.apply_migrations(conn)

    svc.cancel_exclusion(conn, company_id, as_of=dt.date(2030, 3, 1), source=MANUAL)

    history = assert_history_consistent(conn, company_id)
    assert [e.operation for e in history] == [ExclusionOperation.BACKFILL, ExclusionOperation.CANCEL]
    assert history[-1].previous == ExclusionSnapshot(JAN_15, None, True, "legacy")


# --- atomicity and transaction ownership -------------------------------------


def test_history_failure_rolls_back_the_current_record(db_conn, monkeypatch):
    company_id = new_company(db_conn)
    create(db_conn, company_id)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic history failure")

    monkeypatch.setattr(svc.repo, "insert_exclusion_history_event", fail)
    with pytest.raises(RuntimeError):
        svc.cancel_exclusion(db_conn, company_id, as_of=dt.date(2030, 3, 1), source=MANUAL)
    other = new_company(db_conn, "Other Co")
    with pytest.raises(RuntimeError):
        create(db_conn, other)
    monkeypatch.undo()

    assert repo.get_company_exclusion(db_conn, company_id).excluded_until == MAY_15
    assert len(repo.get_exclusion_history(db_conn, company_id)) == 1
    assert repo.get_company_exclusion(db_conn, other) is None


def test_operations_leave_the_callers_transaction_open(db_conn):
    company_id = new_company(db_conn)
    create(db_conn, company_id)
    svc.edit_exclusion(db_conn, company_id, excluded_at=JAN_15, excluded_until=None,
                       excluded_at_is_estimated=False, reason=None, source=MANUAL)
    svc.cancel_exclusion(db_conn, company_id, as_of=dt.date(2030, 3, 1), source=MANUAL)
    svc.is_company_eligible(db_conn, company_id, as_of=JAN_15)
    assert db_conn.info.transaction_status == INTRANS


def test_caller_rollback_discards_record_and_history_together(db_conn):
    company_id = new_company(db_conn)

    class _Abort(Exception):
        pass

    with pytest.raises(_Abort):
        with db_conn.transaction():
            create(db_conn, company_id)
            raise _Abort

    assert repo.get_company_exclusion(db_conn, company_id) is None
    assert repo.get_exclusion_history(db_conn, company_id) == []


# --- concurrency (committed schema, several connections) ---------------------


def run_concurrently(committed_schema, background, wait_until_blocked, server_pid,
                     first_op, second_op, *, commit=True):
    """Run ``first_op`` in an open transaction, start ``second_op`` on another
    connection in a background thread, wait until it blocks, then end the
    first transaction (commit, or roll back with ``commit=False``).

    Returns ``(observer_connection, company_id, second_op result or exception)``.
    """
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    # Server-side PIDs, read before ``second`` is handed to the worker thread.
    first_pid, second_pid = server_pid(first), server_pid(second)
    company_id = new_company(observer, "Race Co")  # autocommit: committed

    class _Rollback(Exception):
        pass

    try:
        with first.transaction():
            first_op(first, company_id)
            call = background(lambda: second_op(second, company_id))
            wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)
            if not commit:
                raise _Rollback
    except _Rollback:
        pass
    return observer, company_id, call.outcome()


def test_concurrent_identical_creates_produce_one_event(
    committed_schema, background, wait_until_blocked, server_pid
):
    observer, company_id, outcome = run_concurrently(
        committed_schema, background, wait_until_blocked, server_pid,
        lambda conn, cid: create(conn, cid, source=APPLY),
        lambda conn, cid: create(conn, cid, source=APPLY),
    )
    assert isinstance(outcome, svc.ExclusionChange) and not outcome.changed
    assert len(assert_history_consistent(observer, company_id)) == 1


def test_concurrent_conflicting_create_is_rejected(
    committed_schema, background, wait_until_blocked, server_pid
):
    observer, company_id, outcome = run_concurrently(
        committed_schema, background, wait_until_blocked, server_pid,
        lambda conn, cid: create(conn, cid),
        lambda conn, cid: create(conn, cid, excluded_until=None),
    )
    assert isinstance(outcome, ExclusionConflictError)
    assert repo.get_company_exclusion(observer, company_id).excluded_until == MAY_15
    assert len(assert_history_consistent(observer, company_id)) == 1


def test_concurrent_apply_does_not_extend_a_fresh_exclusion(
    committed_schema, background, wait_until_blocked, server_pid
):
    def setup_and_reexclude(conn, cid):
        create(conn, cid, excluded_at=dt.date(2029, 1, 1), excluded_until=dt.date(2029, 5, 1))
        reexclude(conn, cid, JAN_15, JAN_15, MAY_15)

    observer, company_id, outcome = run_concurrently(
        committed_schema, background, wait_until_blocked, server_pid,
        setup_and_reexclude,
        lambda conn, cid: reexclude(conn, cid, dt.date(2030, 2, 1), dt.date(2030, 2, 1), dt.date(2030, 6, 1)),
    )
    assert isinstance(outcome, ActiveExclusionError)
    assert repo.get_company_exclusion(observer, company_id).excluded_until == MAY_15
    assert len(assert_history_consistent(observer, company_id)) == 2


def test_blocked_operation_proceeds_after_the_first_rolls_back(
    committed_schema, background, wait_until_blocked, server_pid
):
    observer, company_id, outcome = run_concurrently(
        committed_schema, background, wait_until_blocked, server_pid,
        lambda conn, cid: create(conn, cid),
        lambda conn, cid: create(conn, cid, excluded_until=None),
        commit=False,
    )
    assert isinstance(outcome, svc.ExclusionChange) and outcome.changed
    assert repo.get_company_exclusion(observer, company_id).excluded_until is None
    [event] = assert_history_consistent(observer, company_id)
    assert event.operation is ExclusionOperation.CREATE
