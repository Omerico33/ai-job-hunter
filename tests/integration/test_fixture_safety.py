"""Database-free tests of the integration fixtures' safety guards.

Unlike the other modules in this directory these tests are NOT skipped by
default: they never connect to anything (the administrative connection is a
fake) and run with the ordinary unit test suite.
"""

from __future__ import annotations

import inspect
import pathlib
import re

import pytest
from psycopg import sql

GENERATED = "it_committed_" + "0123456789abcdef" * 2


class FakeTransaction:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append("begin")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.events.append("rollback" if exc_type else "commit")
        return False


class FakeAdmin:
    """Answers the cleanup guard's queries; records what it executes."""

    def __init__(self, fingerprints=((1, 2), (1, 2)), exists=True):
        self.events: list[object] = []
        self.fingerprints = list(fingerprints)
        self.exists = exists

    def transaction(self):
        return FakeTransaction(self.events)

    def execute(self, query, params=None):
        self.events.append(query)
        cursor = _Cursor()
        if isinstance(query, str) and "FROM pg_namespace" in query:
            cursor.row = (12345,) if self.exists else None
        elif isinstance(query, str) and "count(*)" in query:
            cursor.row = self.fingerprints.pop(0)
        return cursor

    def drops(self) -> list[sql.Composed]:
        return [e for e in self.events if isinstance(e, sql.Composed)]


class _Cursor:
    row = None

    def fetchone(self):
        return self.row


def identifiers(composed: sql.Composed) -> list[sql.Identifier]:
    return [part for part in composed if isinstance(part, sql.Identifier)]


@pytest.mark.parametrize(
    "name",
    [
        "public",
        "job_hunter",
        "it_committed_",
        "it_committed_xyz",
        "it_" + "0" * 32,                      # rollback-only fixture prefix
        GENERATED.upper(),
        GENERATED + "; DROP SCHEMA public",
        GENERATED + "0",
    ],
)
def test_cleanup_refuses_names_the_fixture_did_not_generate(drop_committed_schema_function, name):
    admin = FakeAdmin()
    with pytest.raises(pytest.fail.Exception, match="not generated"):
        drop_committed_schema_function(admin, name)
    assert admin.events == []  # nothing was executed


def test_cleanup_drops_exactly_the_generated_schema(drop_committed_schema_function):
    admin = FakeAdmin()
    drop_committed_schema_function(admin, GENERATED)

    [drop] = admin.drops()
    assert identifiers(drop) == [sql.Identifier(GENERATED)]
    assert list(drop) == [sql.SQL("DROP SCHEMA "), sql.Identifier(GENERATED), sql.SQL(" CASCADE")]
    assert admin.events[0] == "begin" and admin.events[-1] == "commit"
    assert "REPEATABLE READ" in admin.events[1]


def test_cleanup_rolls_back_if_cascade_reaches_outside_the_schema(drop_committed_schema_function):
    admin = FakeAdmin(fingerprints=((10, 5), (9, 5)))
    with pytest.raises(pytest.fail.Exception, match="outside"):
        drop_committed_schema_function(admin, GENERATED)
    assert len(admin.drops()) == 1
    assert admin.events[-1] == "rollback"


def test_cleanup_of_already_dropped_schema_does_nothing(drop_committed_schema_function):
    admin = FakeAdmin(exists=False)
    drop_committed_schema_function(admin, GENERATED)
    assert admin.drops() == []


def test_every_fixture_connection_goes_through_the_validated_factory():
    conftest = pathlib.Path(__file__).with_name("conftest.py").read_text(encoding="utf-8")
    # One physical connect call, inside _connect_to_test_database, which
    # validates TEST_DATABASE_URL and TEST_DATABASE_HOST first.
    assert len(re.findall(r"psycopg\.connect\(", conftest)) == 1
    connect_function = conftest[conftest.index("def _connect_to_test_database"):]
    connect_function = connect_function[:connect_function.index("\n\n\n")]
    assert "_validated_test_conninfo()" in connect_function
    assert "psycopg.connect(" in connect_function
    assert "DATABASE_URL\"" not in conftest.replace("TEST_DATABASE_URL", "")


def test_fixture_sessions_have_lock_and_statement_timeouts():
    conftest = pathlib.Path(__file__).with_name("conftest.py").read_text(encoding="utf-8")
    configure = conftest[conftest.index("def _configure_session"):]
    configure = configure[:configure.index("\n\n\n")]
    assert "statement_timeout" in configure and "lock_timeout" in configure
    committed = conftest[conftest.index("def committed_schema"):]
    assert "_configure_session(admin)" in committed
    assert "_configure_session(conn)" in committed


def test_background_calls_are_bounded(request):
    from conftest import THREAD_JOIN_TIMEOUT_SECONDS, BackgroundCall  # noqa: PLC0415

    assert 0 < THREAD_JOIN_TIMEOUT_SECONDS <= 120
    call = BackgroundCall(lambda: 42)
    assert call._thread.daemon
    assert call.outcome() == 42
    failing = BackgroundCall(lambda: 1 / 0)
    assert isinstance(failing.outcome(), ZeroDivisionError)
    assert "timeout" in inspect.signature(BackgroundCall.join).parameters


# --- lock-wait detection -------------------------------------------------------


class FakeObserver:
    """Stands in for the observer connection; answers the blocking query."""

    def __init__(self, rows, *, autocommit=True, status=None):
        from psycopg import pq  # noqa: PLC0415

        self.rows = list(rows)
        self.autocommit = autocommit
        self.info = type("Info", (), {"transaction_status": status or pq.TransactionStatus.IDLE})()
        self.queries: list[tuple[str, object]] = []

    def execute(self, query, params=None):
        self.queries.append((query, params))
        cursor = _Cursor()
        cursor.row = self.rows.pop(0) if len(self.rows) > 1 else self.rows[0]
        return cursor


class FakeCall:
    def __init__(self, done_after=None, outcome=None):
        self.polls = 0
        self.done_after = done_after
        self._outcome = outcome

    def done(self):
        self.polls += 1
        return self.done_after is not None and self.polls >= self.done_after

    def outcome(self, timeout=None):
        return self._outcome


WAITER, HOLDER = 4242, 1717


def wait(observer, call, **kwargs):
    from conftest import _wait_until_blocked  # noqa: PLC0415

    kwargs.setdefault("timeout", 1.0)
    kwargs.setdefault("poll_interval", 0.0)
    _wait_until_blocked(observer, call, waiter=WAITER, holder=HOLDER, **kwargs)


def test_wait_returns_once_the_holder_blocks_the_waiter():
    observer = FakeObserver([("Client", []), ("Lock", [HOLDER])])
    wait(observer, FakeCall())
    assert len(observer.queries) == 2
    query, params = observer.queries[0]
    assert "pg_blocking_pids" in query and "pg_stat_activity" in query
    assert params == (WAITER,)


def test_wait_ignores_locks_held_by_other_sessions():
    observer = FakeObserver([("Lock", [9999])])
    with pytest.raises(pytest.fail.Exception, match="never waited on a lock held by backend 1717"):
        wait(observer, FakeCall(), timeout=0.05)


def test_unknown_waiter_pid_fails_immediately_with_a_clear_message():
    # Regression: conn.info.backend_pid can be a proxy's cancellation key that
    # matches no row in pg_stat_activity; this used to poll until timeout.
    observer = FakeObserver([None])
    with pytest.raises(pytest.fail.Exception, match="not visible in pg_stat_activity"):
        wait(observer, FakeCall(), timeout=60.0)
    assert len(observer.queries) == 1


def test_worker_exception_is_surfaced_instead_of_a_polling_timeout():
    observer = FakeObserver([("Client", [])])
    call = FakeCall(done_after=1, outcome=ValueError("boom"))
    with pytest.raises(pytest.fail.Exception, match="finished without waiting.*ValueError: boom"):
        wait(observer, call, timeout=60.0)
    assert len(observer.queries) == 1


def test_worker_result_is_reported_if_it_never_blocked():
    call = FakeCall(done_after=1, outcome="no-lock")
    with pytest.raises(pytest.fail.Exception, match="returned 'no-lock'"):
        wait(FakeObserver([(None, [])]), call)


@pytest.mark.parametrize("in_transaction", [False, True])
def test_observer_must_be_idle_autocommit(in_transaction):
    from psycopg import pq  # noqa: PLC0415

    if in_transaction:
        observer = FakeObserver([("Lock", [HOLDER])], status=pq.TransactionStatus.INTRANS)
    else:
        observer = FakeObserver([("Lock", [HOLDER])], autocommit=False)
    # A transaction would freeze the pg_stat_activity snapshot across polls.
    with pytest.raises(pytest.fail.Exception, match="idle autocommit"):
        wait(observer, FakeCall())
    assert observer.queries == []


def test_wait_is_bounded():
    from conftest import BLOCK_WAIT_TIMEOUT_SECONDS  # noqa: PLC0415

    assert 0 < BLOCK_WAIT_TIMEOUT_SECONDS <= 30


def test_background_call_reports_completion():
    from conftest import BackgroundCall  # noqa: PLC0415

    call = BackgroundCall(lambda: 1)
    call.join()
    assert call.done()


def test_concurrency_tests_never_monitor_the_client_reported_pid():
    here = pathlib.Path(__file__)
    for path in here.parent.glob("*.py"):
        if path == here:
            continue
        source = path.read_text(encoding="utf-8")
        # conftest mentions it only to explain why it is not used.
        assert ".info.backend_pid" not in source.replace("``conn.info.backend_pid``", ""), path.name
