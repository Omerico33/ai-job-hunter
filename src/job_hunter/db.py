"""PostgreSQL connectivity and schema initialization.

The connection string is read from the ``DATABASE_URL`` environment variable at
call time (never at import time) and is never printed or logged.

Typical usage::

    from job_hunter import db

    with db.connect() as conn:          # commits on success, rolls back on error
        conn.execute("SELECT 1")

    from job_hunter import migrations

    with db.connect() as conn:
        migrations.apply_migrations(conn)   # explicit, never automatic
"""

from __future__ import annotations

import os
from importlib import resources

import psycopg

DATABASE_URL_ENV_VAR = "DATABASE_URL"
DEFAULT_CONNECT_TIMEOUT_SECONDS = 30
INITIAL_SCHEMA_RESOURCE = "001_initial.sql"

_SQL_PACKAGE = "job_hunter"
_SQL_DIRECTORY = "sql"


class DatabaseConfigurationError(RuntimeError):
    """Raised when the database connection is not configured correctly."""


def get_database_url() -> str:
    """Return the connection string from the ``DATABASE_URL`` environment variable.

    Raises:
        DatabaseConfigurationError: if the variable is missing, empty, or blank.
    """
    database_url = os.environ.get(DATABASE_URL_ENV_VAR)
    if database_url is None:
        raise DatabaseConfigurationError(
            f"The {DATABASE_URL_ENV_VAR} environment variable is not set."
        )
    if not database_url.strip():
        raise DatabaseConfigurationError(
            f"The {DATABASE_URL_ENV_VAR} environment variable is empty."
        )
    return database_url


def _validate_timeout(connect_timeout: int) -> None:
    # bool is a subclass of int; reject it explicitly to avoid connect_timeout=True.
    if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int):
        raise TypeError("connect_timeout must be an integer number of seconds.")
    if connect_timeout <= 0:
        raise ValueError("connect_timeout must be a positive number of seconds.")


def connect(
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT_SECONDS,
) -> psycopg.Connection:
    """Open a new PostgreSQL connection using ``DATABASE_URL``.

    The returned psycopg connection is a context manager. Used in a ``with``
    block, it commits the current transaction when the block exits normally,
    rolls it back when the block raises, and closes the connection in both
    cases.

    Args:
        connect_timeout: maximum number of seconds to wait while connecting.

    Raises:
        DatabaseConfigurationError: if ``DATABASE_URL`` is missing or empty.
        TypeError / ValueError: if ``connect_timeout`` is not a positive integer.
        psycopg.OperationalError: if the connection fails or times out. It is
            propagated unchanged; this module never adds the connection string
            to error messages.
    """
    _validate_timeout(connect_timeout)
    database_url = get_database_url()
    return psycopg.connect(database_url, connect_timeout=connect_timeout)


def load_schema_sql(resource_name: str = INITIAL_SCHEMA_RESOURCE) -> str:
    """Load a packaged SQL script from ``job_hunter/sql/``."""
    resource = (
        resources.files(_SQL_PACKAGE)
        / _SQL_DIRECTORY
        / resource_name
        )
    return resource.read_text(encoding="utf-8")


def initialize_schema(conn: psycopg.Connection) -> None:
    """Create the initial schema (migration 001 only) on the given connection.

    Prefer ``job_hunter.migrations.apply_migrations``, which applies every
    versioned migration and records them; it also upgrades databases that
    were initialized with this function.

    The script runs inside ``conn.transaction()``: on success its changes are
    committed when the block exits; on any error they are rolled back and the
    exception is re-raised. (If the caller already has a transaction open,
    psycopg uses a savepoint, and the final commit is the caller's decision.)

    The script is repeatable, so calling this function on an already
    initialized database is safe.
    """
    schema_sql = load_schema_sql()
    with conn.transaction():
        # No query parameters are passed, so psycopg allows several
        # semicolon-separated statements in a single execute() call.
        conn.execute(schema_sql)
