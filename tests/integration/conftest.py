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

Error messages raised here never include the connection string, user name, or
password.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from typing import NoReturn

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from job_hunter import db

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
    """A connection whose isolated schema contains the application tables."""
    conn, _schema_name = empty_schema
    db.initialize_schema(conn)
    return conn
