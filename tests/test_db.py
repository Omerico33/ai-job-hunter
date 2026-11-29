"""Unit tests for job_hunter.db.

These tests never connect to a real database: psycopg.connect is mocked and
all connection strings are synthetic.
"""

from unittest import mock

import psycopg
import pytest

from job_hunter import db

SYNTHETIC_URL = "postgresql://test_user:test_password@db.example.invalid:5432/test_db"


@pytest.fixture
def database_url(monkeypatch):
    monkeypatch.setenv(db.DATABASE_URL_ENV_VAR, SYNTHETIC_URL)
    return SYNTHETIC_URL


@pytest.fixture
def mock_connect():
    with mock.patch.object(db.psycopg, "connect", autospec=True) as patched:
        yield patched


# --- DATABASE_URL handling -------------------------------------------------


def test_missing_database_url_raises(monkeypatch, mock_connect):
    monkeypatch.delenv(db.DATABASE_URL_ENV_VAR, raising=False)
    with pytest.raises(db.DatabaseConfigurationError, match="not set"):
        db.connect()
    mock_connect.assert_not_called()


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_empty_database_url_raises(monkeypatch, mock_connect, value):
    monkeypatch.setenv(db.DATABASE_URL_ENV_VAR, value)
    with pytest.raises(db.DatabaseConfigurationError, match="empty"):
        db.connect()
    mock_connect.assert_not_called()


def test_get_database_url_returns_value(database_url):
    assert db.get_database_url() == database_url


def test_database_url_is_read_at_call_time(monkeypatch, mock_connect):
    monkeypatch.setenv(db.DATABASE_URL_ENV_VAR, "postgresql://a@db.example.invalid/one")
    db.connect()
    monkeypatch.setenv(db.DATABASE_URL_ENV_VAR, "postgresql://a@db.example.invalid/two")
    db.connect()
    urls = [c.args[0] for c in mock_connect.call_args_list]
    assert urls == [
        "postgresql://a@db.example.invalid/one",
        "postgresql://a@db.example.invalid/two",
    ]


# --- Connection parameters and timeout -------------------------------------


def test_connect_passes_url_and_default_timeout(database_url, mock_connect):
    conn = db.connect()
    mock_connect.assert_called_once_with(database_url, connect_timeout=30)
    assert conn is mock_connect.return_value


def test_default_timeout_constant_is_30_seconds():
    assert db.DEFAULT_CONNECT_TIMEOUT_SECONDS == 30


def test_connect_passes_custom_timeout(database_url, mock_connect):
    db.connect(connect_timeout=5)
    mock_connect.assert_called_once_with(database_url, connect_timeout=5)


@pytest.mark.parametrize("timeout", [0, -1])
def test_non_positive_timeout_raises_value_error(database_url, mock_connect, timeout):
    with pytest.raises(ValueError):
        db.connect(connect_timeout=timeout)
    mock_connect.assert_not_called()


@pytest.mark.parametrize("timeout", [True, 1.5, "30", None])
def test_non_integer_timeout_raises_type_error(database_url, mock_connect, timeout):
    with pytest.raises(TypeError):
        db.connect(connect_timeout=timeout)
    mock_connect.assert_not_called()


def test_connect_does_not_initialize_schema(database_url, mock_connect):
    conn = db.connect()
    conn.execute.assert_not_called()
    conn.transaction.assert_not_called()


# --- Connection failures ---------------------------------------------------


def test_connection_failure_propagates(database_url, mock_connect):
    mock_connect.side_effect = psycopg.OperationalError("connection refused")
    with pytest.raises(psycopg.OperationalError, match="connection refused"):
        db.connect()


def test_connection_timeout_propagates(database_url, mock_connect):
    mock_connect.side_effect = psycopg.OperationalError("timeout expired")
    with pytest.raises(psycopg.OperationalError, match="timeout expired"):
        db.connect(connect_timeout=1)
    mock_connect.assert_called_once_with(database_url, connect_timeout=1)


def test_configuration_error_does_not_expose_url(monkeypatch):
    monkeypatch.setenv(db.DATABASE_URL_ENV_VAR, "   ")
    with pytest.raises(db.DatabaseConfigurationError) as exc_info:
        db.get_database_url()
    assert "password" not in str(exc_info.value).lower()


# --- Schema resource loading -----------------------------------------------


def test_load_schema_sql_returns_initial_schema():
    sql = db.load_schema_sql()
    for table in ("companies", "company_aliases", "company_exclusions"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert sql.count("CREATE INDEX IF NOT EXISTS") == 2


def test_schema_has_no_status_enum_or_unique_normalized_name():
    # Inspect only SQL statements, not the explanatory "--" comments.
    lines = db.load_schema_sql().lower().splitlines()
    sql = "\n".join(line.split("--", 1)[0] for line in lines)
    assert "is_excluded" not in sql
    assert "create type" not in sql
    assert "unique index" not in sql
    assert "normalized_name text not null unique" not in sql


def test_load_missing_schema_resource_raises():
    with pytest.raises(FileNotFoundError):
        db.load_schema_sql("does_not_exist.sql")


# --- Schema initialization -------------------------------------------------


class RecordingTransaction:
    """Stand-in for psycopg's transaction() context manager."""

    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append("begin")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.events.append("rollback" if exc_type else "commit")
        return False  # never suppress exceptions


def make_connection(events, execute_error=None):
    conn = mock.MagicMock(spec=psycopg.Connection)
    conn.transaction.side_effect = lambda: RecordingTransaction(events)

    def execute(query, *args, **kwargs):
        events.append("execute")
        if execute_error is not None:
            raise execute_error

    conn.execute.side_effect = execute
    return conn


def test_initialize_schema_executes_sql_inside_transaction():
    events = []
    conn = make_connection(events)

    db.initialize_schema(conn)

    assert events == ["begin", "execute", "commit"]
    conn.execute.assert_called_once_with(db.load_schema_sql())


def test_initialize_schema_rolls_back_and_propagates_failure():
    events = []
    error = psycopg.errors.SyntaxError("synthetic failure")
    conn = make_connection(events, execute_error=error)

    with pytest.raises(psycopg.errors.SyntaxError, match="synthetic failure"):
        db.initialize_schema(conn)

    assert events == ["begin", "execute", "rollback"]


def test_initialize_schema_does_not_execute_when_resource_missing():
    events = []
    conn = make_connection(events)

    with mock.patch.object(db, "load_schema_sql", side_effect=FileNotFoundError):
        with pytest.raises(FileNotFoundError):
            db.initialize_schema(conn)

    assert events == []
    conn.transaction.assert_not_called()
