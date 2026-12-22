"""Fixtures and safety guards for PostgreSQL integration tests.

Integration tests are skipped unless ``RUN_DB_INTEGRATION=1`` is set (the skip
marker lives in the test module, so nothing here runs by default). When
enabled, the connection string is read exclusively from ``TEST_DATABASE_URL``
(never from ``DATABASE_URL``), and its host must exactly match
``TEST_DATABASE_HOST`` before any connection is attempted.

Isolation strategy:

* One connection per test session, opened in autocommit mode so that every
  transaction boundary is explicit.
* Each test runs inside ``conn.transaction(force_rollback=True)``: whatever the
  test does, the outermost transaction is always rolled back.
* Inside that transaction, each test creates a uniquely named, empty schema and
  points ``search_path`` at it with ``SET LOCAL``. The application schema is
  created there, so tests never read or write the existing application tables
  (this also avoids advancing their identity sequences, which PostgreSQL does
  not roll back).
* Nested ``conn.transaction()`` blocks inside a test become savepoints, which is
  how expected constraint violations are contained.
* The only exception is ``committed_schema`` (concurrency tests), which commits
  a uniquely named schema so several connections can see it, and drops it
  afterwards.

Error messages raised here never include the connection string, user name, or
password.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import NoReturn

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from job_hunter import migrations

TEST_URL_ENV_VAR = "TEST_DATABASE_URL"
TEST_HOST_ENV_VAR = "TEST_DATABASE_HOST"

CONNECT_TIMEOUT_SECONDS = 15
STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "10s"

# Connection parameters (and libpq environment variables) that could redirect
# the connection away from the validated host or pull settings from elsewhere.
_FORBIDDEN_CONNINFO_KEYS = ("hostaddr", "service", "servicefile")
_FORBIDDEN_LIBPQ_ENV_VARS = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")


def _fail(message: str) -> NoReturn:
    # pytrace=False keeps the output to this message only: no traceback, no
    # source lines, no local variables.
    pytest.fail(f"Integration test configuration error: {message}", pytrace=False)


def _validated_test_conninfo() -> str:
    """Return ``TEST_DATABASE_URL`` after checking that it targets the expected host.

    Does not connect. Fails the test run with a credential-free message on any
    misconfiguration.
    """
    expected_host = os.environ.get(TEST_HOST_ENV_VAR, "").strip()
    if not expected_host:
        _fail(f"{TEST_HOST_ENV_VAR} is not set or empty.")

    test_url = os.environ.get(TEST_URL_ENV_VAR, "")
    if not test_url.strip():
        _fail(
            f"{TEST_URL_ENV_VAR} is not set or empty. "
            "(DATABASE_URL is never used for integration tests.)"
        )

    try:
        params = conninfo_to_dict(test_url)
    except psycopg.ProgrammingError:
        # Suppress the original error: libpq may quote part of the string.
        params = None
    if params is None:
        _fail(f"{TEST_URL_ENV_VAR} is not a valid PostgreSQL connection string.")

    for key in _FORBIDDEN_CONNINFO_KEYS:
        if params.get(key):
            _fail(f"{TEST_URL_ENV_VAR} must not set the '{key}' parameter.")
    for env_var in _FORBIDDEN_LIBPQ_ENV_VARS:
        if os.environ.get(env_var):
            _fail(f"The {env_var} environment variable must not be set.")

    actual_host = str(params.get("host") or "").strip()
    if not actual_host:
        _fail(f"{TEST_URL_ENV_VAR} does not specify a host.")
    if "," in actual_host:
        _fail(f"{TEST_URL_ENV_VAR} must specify exactly one host.")
    if actual_host.lower() != expected_host.lower():
        # Neither host is printed: the mismatch alone is enough to act on.
        _fail(f"The host in {TEST_URL_ENV_VAR} does not match {TEST_HOST_ENV_VAR}.")

    return test_url


def _connect_to_test_database() -> psycopg.Connection:
    """Open an autocommit connection to the validated test database."""
    conninfo = _validated_test_conninfo()
    try:
        return psycopg.connect(
            conninfo,
            autocommit=True,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name="job_hunter_integration_tests",
        )
    except psycopg.Error as exc:
        # Report only the error class: libpq messages can include host and
        # user names. Debug connection problems manually if needed.
        error_name = type(exc).__name__
    _fail(f"Could not connect to the test database ({error_name}).")


@pytest.fixture(scope="session")
def open_test_connection() -> Callable[[], psycopg.Connection]:
    """Return a factory for extra connections (e.g. to observe isolation).

    Callers own the returned connection and should use it in a ``with`` block.
    """
    return _connect_to_test_database


@pytest.fixture(scope="session")
def integration_connection() -> Iterator[psycopg.Connection]:
    """A single autocommit connection shared by the test session."""
    conn = _connect_to_test_database()
    try:
        yield conn
    finally:
        conn.close()


def _set_local(conn: psycopg.Connection, setting: str, value: str) -> None:
    # set_config(..., is_local => true) is the parameterizable form of SET LOCAL.
    conn.execute("SELECT set_config(%s, %s, true)", (setting, value))


@pytest.fixture
def empty_schema(
    integration_connection: psycopg.Connection,
) -> Iterator[tuple[psycopg.Connection, str]]:
    """Yield ``(conn, schema_name)`` inside a rollback-only transaction.

    The schema is new and empty, and ``search_path`` points only at it for the
    duration of the transaction. Everything is discarded when the test ends.
    """
    conn = integration_connection
    schema_name = f"it_{uuid.uuid4().hex}"

    with conn.transaction(force_rollback=True):
        _set_local(conn, "statement_timeout", STATEMENT_TIMEOUT)
        _set_local(conn, "lock_timeout", LOCK_TIMEOUT)
        conn.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name))
        )
        _set_local(conn, "search_path", sql.Identifier(schema_name).as_string(conn))
        yield conn, schema_name


@pytest.fixture
def db_conn(empty_schema: tuple[psycopg.Connection, str]) -> psycopg.Connection:
    """A connection whose isolated schema contains the fully migrated schema."""
    conn, _schema_name = empty_schema
    migrations.apply_migrations(conn)
    return conn


_COMMITTED_SCHEMA_PREFIX = "it_committed_"
_COMMITTED_SCHEMA_NAME = re.compile(r"it_committed_[0-9a-f]{32}")
THREAD_JOIN_TIMEOUT_SECONDS = 60

# Catalog rows that lie OUTSIDE the schema with the given OID (pg_toast is
# excluded: the TOAST tables of the schema's own tables live there and are
# legitimately dropped with them). If dropping the schema with CASCADE changes
# any of these counts, it reached beyond the schema.
_OUTSIDE = "NOT IN (%(nsp)s::oid, 'pg_toast'::regnamespace::oid)"
_OUTSIDE_SCHEMA_FINGERPRINT = f"""
SELECT
  (SELECT count(*) FROM pg_class WHERE relnamespace {_OUTSIDE}),
  (SELECT count(*) FROM pg_constraint WHERE connamespace {_OUTSIDE}),
  (SELECT count(*) FROM pg_proc WHERE pronamespace {_OUTSIDE}),
  (SELECT count(*) FROM pg_type WHERE typnamespace {_OUTSIDE}),
  (SELECT count(*) FROM pg_trigger AS tg JOIN pg_class AS c ON c.oid = tg.tgrelid
     WHERE c.relnamespace {_OUTSIDE}),
  (SELECT count(*) FROM pg_attrdef AS d JOIN pg_class AS c ON c.oid = d.adrelid
     WHERE c.relnamespace {_OUTSIDE}),
  (SELECT count(*) FROM pg_rewrite AS r JOIN pg_class AS c ON c.oid = r.ev_class
     WHERE c.relnamespace {_OUTSIDE})
"""


def _configure_session(conn: psycopg.Connection) -> None:
    conn.execute("SELECT set_config('statement_timeout', %s, false)", (STATEMENT_TIMEOUT,))
    conn.execute("SELECT set_config('lock_timeout', %s, false)", (LOCK_TIMEOUT,))


def _drop_committed_schema(admin: psycopg.Connection, schema_name: str) -> None:
    """Drop exactly the fixture's schema, refusing if CASCADE would reach outside it."""
    if not _COMMITTED_SCHEMA_NAME.fullmatch(schema_name):
        _fail("Refusing to drop a schema that was not generated by the test fixture.")
    with admin.transaction():
        # REPEATABLE READ: the catalog counts below see only this transaction's
        # own changes, not concurrent activity in other sessions.
        admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        row = admin.execute(
            "SELECT oid FROM pg_namespace WHERE nspname = %s", (schema_name,)
        ).fetchone()
        if row is None:
            return  # already gone
        params = {"nsp": row[0]}
        before = admin.execute(_OUTSIDE_SCHEMA_FINGERPRINT, params).fetchone()
        admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema_name)))
        after = admin.execute(_OUTSIDE_SCHEMA_FINGERPRINT, params).fetchone()
        if before != after:
            # Raising rolls the DROP back; the schema is left for manual review.
            _fail(
                f"Dropping test schema {schema_name} would also drop objects outside "
                "it; the drop was rolled back."
            )


@pytest.fixture
def committed_schema(
    open_test_connection: Callable[[], psycopg.Connection],
) -> Iterator[Callable[[], psycopg.Connection]]:
    """A migrated, *committed* schema for tests that need several connections.

    Concurrency tests cannot use the rollback-only schemas above, because
    uncommitted objects are invisible to other connections. This fixture:

    * creates a schema with a freshly generated name (``CREATE SCHEMA`` fails
      rather than reusing an existing schema);
    * yields a factory for validated autocommit connections whose
      ``search_path`` is that schema only, with statement and lock timeouts;
    * afterwards, even if the test failed, closes every connection it opened
      (which also ends any transaction left open) and drops exactly that
      schema, refusing if ``CASCADE`` would remove anything outside it.

    Every connection, including the administrative one, comes from
    ``open_test_connection`` and therefore passes the host safety checks.
    """
    schema_name = f"{_COMMITTED_SCHEMA_PREFIX}{uuid.uuid4().hex}"
    assert _COMMITTED_SCHEMA_NAME.fullmatch(schema_name)
    schema_ident = sql.Identifier(schema_name)
    opened: list[psycopg.Connection] = []

    def connect() -> psycopg.Connection:
        conn = open_test_connection()
        opened.append(conn)
        _configure_session(conn)
        conn.execute(
            "SELECT set_config('search_path', %s, false)",
            (schema_ident.as_string(conn),),
        )
        return conn

    admin = open_test_connection()
    try:
        _configure_session(admin)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema_ident))
        try:
            setup = connect()
            migrations.apply_migrations(setup)  # autocommit: commits on success
            yield connect
        finally:
            for conn in opened:
                conn.close()
            _drop_committed_schema(admin, schema_name)
    finally:
        admin.close()


def _server_backend_pid(conn: psycopg.Connection) -> int:
    """Return the PID of the server backend serving ``conn``, as the server sees it.

    Deliberately NOT ``conn.info.backend_pid``: that is the process ID from the
    BackendKeyData message received at connection time, which a proxy in front
    of PostgreSQL (for example Neon's, even on a non-pooled endpoint) may
    replace with its own cancellation key. Such a value never matches
    ``pg_stat_activity.pid``. ``pg_backend_pid()`` is answered by the backend
    itself. Call this before handing ``conn`` to a background thread.
    """
    row = conn.execute("SELECT pg_backend_pid()").fetchone()
    if row is None:
        _fail("Could not read pg_backend_pid().")
    return int(row[0])


@pytest.fixture
def server_pid() -> Callable[[psycopg.Connection], int]:
    """Return ``pid(conn)``: the server-side backend PID of ``conn``."""
    return _server_backend_pid


BLOCK_WAIT_TIMEOUT_SECONDS = 10.0
BLOCK_POLL_INTERVAL_SECONDS = 0.05

# pg_blocking_pids() reports exactly which sessions hold (or are queued ahead
# for) the heavyweight lock the waiter needs: row locks (via transactionid /
# tuple), relation locks and advisory locks alike.
_BLOCKING_QUERY = (
    "SELECT a.wait_event_type, pg_blocking_pids(a.pid) "
    "FROM pg_stat_activity AS a WHERE a.pid = %s"
)


def _describe_outcome(outcome: object) -> str:
    if isinstance(outcome, BaseException):
        return f"raised {type(outcome).__name__}: {outcome}"
    return f"returned {outcome!r}"


def _wait_until_blocked(
    observer: psycopg.Connection,
    call: "BackgroundCall",
    *,
    waiter: int,
    holder: int,
    timeout: float = BLOCK_WAIT_TIMEOUT_SECONDS,
    poll_interval: float = BLOCK_POLL_INTERVAL_SECONDS,
) -> None:
    """Poll until backend ``waiter`` is blocked on a lock held by backend ``holder``.

    ``waiter`` and ``holder`` must be server-side PIDs (see
    ``_server_backend_pid``). Fails immediately, surfacing the worker's
    result or exception, if ``call`` finishes without ever blocking; fails if
    ``waiter`` is not visible in ``pg_stat_activity`` at all (a wrong PID);
    fails after ``timeout`` seconds otherwise.
    """
    # pg_stat_activity is snapshotted once per transaction: inside an open
    # transaction every poll would return the same stale row.
    if not observer.autocommit or (
        observer.info.transaction_status != psycopg.pq.TransactionStatus.IDLE
    ):
        _fail("The lock observer must be an idle autocommit connection.")

    deadline = time.monotonic() + timeout
    while True:
        row = observer.execute(_BLOCKING_QUERY, (waiter,)).fetchone()
        if row is None:
            pytest.fail(
                f"Backend {waiter} is not visible in pg_stat_activity; "
                "the monitored PID is not a server backend PID.",
                pytrace=False,
            )
        wait_event_type, blocking_pids = row
        if wait_event_type == "Lock" and holder in (blocking_pids or ()):
            return
        if call.done():
            pytest.fail(
                "The concurrent session finished without waiting on a lock: it "
                f"{_describe_outcome(call.outcome())}",
                pytrace=False,
            )
        if time.monotonic() >= deadline:
            pytest.fail(
                f"The concurrent session never waited on a lock held by backend "
                f"{holder} (last wait_event_type={wait_event_type!r}, "
                f"blocking_pids={blocking_pids!r}).",
                pytrace=False,
            )
        time.sleep(poll_interval)


@pytest.fixture
def wait_until_blocked() -> Callable[..., None]:
    """Return ``wait(observer, call, waiter=pid, holder=pid)``.

    Used by concurrency tests to know, without sleeping blindly, that a second
    connection (running ``call``) is really blocked behind the first one.
    """
    return _wait_until_blocked


class BackgroundCall:
    """Run one function in a daemon thread; collect its result with a timeout."""

    def __init__(self, function: Callable[[], object]) -> None:
        self._result: object = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(function,), daemon=True)
        self._thread.start()

    def _run(self, function: Callable[[], object]) -> None:
        try:
            self._result = function()
        except BaseException as exc:  # noqa: BLE001 - re-raised or returned by outcome()
            self._error = exc

    def done(self) -> bool:
        """True once the function has returned or raised."""
        return not self._thread.is_alive()

    def join(self, timeout: float = THREAD_JOIN_TIMEOUT_SECONDS) -> None:
        self._thread.join(timeout)
        if self._thread.is_alive():
            _fail("A background database call did not finish in time.")

    def outcome(self, timeout: float = THREAD_JOIN_TIMEOUT_SECONDS) -> object:
        """Return the function's result, or the exception it raised (not re-raised)."""
        self.join(timeout)
        return self._error if self._error is not None else self._result


@pytest.fixture
def background(
    committed_schema: Callable[[], psycopg.Connection],
) -> Iterator[Callable[[Callable[[], object]], BackgroundCall]]:
    """Start functions in daemon threads; join them (bounded) at teardown.

    Depends on ``committed_schema`` so that its teardown, which closes the
    connections, runs only after every background call has finished. Daemon
    threads cannot keep the test process alive, and every database wait in
    them is bounded by the sessions' lock and statement timeouts.
    """
    calls: list[BackgroundCall] = []

    def start(function: Callable[[], object]) -> BackgroundCall:
        call = BackgroundCall(function)
        calls.append(call)
        return call

    yield start
    for call in calls:
        call.join()


@pytest.fixture
def drop_committed_schema_function() -> Callable[[psycopg.Connection, str], None]:
    """Expose the cleanup guard so it can be tested without a database."""
    return _drop_committed_schema
