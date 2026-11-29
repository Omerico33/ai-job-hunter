"""PostgreSQL integration tests for the initial schema.

Skipped unless RUN_DB_INTEGRATION=1. See tests/integration/conftest.py for the
connection safety checks and the isolation strategy. All data is synthetic.
"""

from __future__ import annotations

import datetime as dt
import os

import psycopg
import pytest
from psycopg import errors, sql

from job_hunter import db

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

EXPECTED_TABLES = {"companies", "company_aliases", "company_exclusions"}
EXPECTED_INDEXES = {"companies_normalized_name_idx", "company_aliases_normalized_alias_idx"}


# --- helpers -----------------------------------------------------------------


def insert_company(conn: psycopg.Connection, name: str, normalized_name: str) -> int:
    row = conn.execute(
        "INSERT INTO companies (name, normalized_name) VALUES (%s, %s) "
        "RETURNING company_id",
        (name, normalized_name),
    ).fetchone()
    assert row is not None
    return row[0]


def insert_alias(
    conn: psycopg.Connection, company_id: int, alias: str, normalized_alias: str
) -> int:
    row = conn.execute(
        "INSERT INTO company_aliases (company_id, alias, normalized_alias) "
        "VALUES (%s, %s, %s) RETURNING alias_id",
        (company_id, alias, normalized_alias),
    ).fetchone()
    assert row is not None
    return row[0]


def insert_exclusion(
    conn: psycopg.Connection,
    company_id: int,
    excluded_at: dt.date,
    excluded_until: dt.date | None,
    reason: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO company_exclusions "
        "(company_id, excluded_at, excluded_until, reason) "
        "VALUES (%s, %s, %s, %s)",
        (company_id, excluded_at, excluded_until, reason),
    )


def count_rows(conn: psycopg.Connection, table: str) -> int:
    # Table names come only from the fixed set above, never from input.
    assert table in EXPECTED_TABLES
    row = conn.execute(
        sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
    ).fetchone()
    assert row is not None
    return row[0]


def tables_in_schema(conn: psycopg.Connection, schema_name: str) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = %s AND table_type = 'BASE TABLE'",
        (schema_name,),
    ).fetchall()
    return {row[0] for row in rows}


def indexes_in_schema(conn: psycopg.Connection, schema_name: str) -> set[str]:
    rows = conn.execute(
        "SELECT indexname FROM pg_indexes WHERE schemaname = %s", (schema_name,)
    ).fetchall()
    return {row[0] for row in rows}


# --- companies ---------------------------------------------------------------


def test_insert_company_returns_generated_id(db_conn):
    company_id = insert_company(db_conn, "Example Systems Ltd.", "example systems")

    assert isinstance(company_id, int)
    row = db_conn.execute(
        "SELECT name, normalized_name FROM companies WHERE company_id = %s",
        (company_id,),
    ).fetchone()
    assert row == ("Example Systems Ltd.", "example systems")


def test_companies_with_identical_names_are_allowed(db_conn):
    first_id = insert_company(db_conn, "Acme", "acme")
    second_id = insert_company(db_conn, "Acme", "acme")

    assert first_id != second_id
    assert count_rows(db_conn, "companies") == 2


# --- company aliases ---------------------------------------------------------


def test_insert_valid_alias(db_conn):
    company_id = insert_company(db_conn, "Synthetic Labs", "synthetic labs")
    alias_id = insert_alias(db_conn, company_id, "SynthLabs", "synthlabs")

    row = db_conn.execute(
        "SELECT company_id, alias, normalized_alias FROM company_aliases "
        "WHERE alias_id = %s",
        (alias_id,),
    ).fetchone()
    assert row == (company_id, "SynthLabs", "synthlabs")


def test_duplicate_normalized_alias_within_company_is_rejected(db_conn):
    company_id = insert_company(db_conn, "Synthetic Labs", "synthetic labs")
    insert_alias(db_conn, company_id, "SynthLabs", "synthlabs")

    with pytest.raises(errors.UniqueViolation):
        with db_conn.transaction():  # savepoint: contains the failure
            insert_alias(db_conn, company_id, "SYNTHLABS", "synthlabs")

    # The outer transaction is still usable and the first alias survives.
    assert count_rows(db_conn, "company_aliases") == 1


def test_identical_normalized_alias_across_companies_is_allowed(db_conn):
    first_id = insert_company(db_conn, "Nimbus One", "nimbus one")
    second_id = insert_company(db_conn, "Nimbus Two", "nimbus two")

    insert_alias(db_conn, first_id, "Nimbus", "nimbus")
    insert_alias(db_conn, second_id, "Nimbus", "nimbus")

    rows = db_conn.execute(
        "SELECT company_id FROM company_aliases WHERE normalized_alias = %s "
        "ORDER BY company_id",
        ("nimbus",),
    ).fetchall()
    assert [row[0] for row in rows] == sorted([first_id, second_id])


def test_alias_for_nonexistent_company_is_rejected(db_conn):
    row = db_conn.execute(
        "SELECT COALESCE(MAX(company_id), 0) + 1000 FROM companies"
    ).fetchone()
    assert row is not None
    missing_company_id = row[0]

    with pytest.raises(errors.ForeignKeyViolation):
        with db_conn.transaction():
            insert_alias(db_conn, missing_company_id, "Ghost", "ghost")

    assert count_rows(db_conn, "company_aliases") == 0


# --- company exclusions ------------------------------------------------------


def test_indefinite_exclusion_with_null_excluded_until_is_allowed(db_conn):
    company_id = insert_company(db_conn, "Forever Corp", "forever")
    insert_exclusion(db_conn, company_id, dt.date(2030, 1, 15), None, "synthetic")

    row = db_conn.execute(
        "SELECT excluded_at, excluded_until, excluded_at_is_estimated "
        "FROM company_exclusions WHERE company_id = %s",
        (company_id,),
    ).fetchone()
    # excluded_at_is_estimated defaults to FALSE for application-recorded dates.
    assert row == (dt.date(2030, 1, 15), None, False)


def test_exclusion_ending_before_it_starts_is_rejected(db_conn):
    company_id = insert_company(db_conn, "Backwards Inc", "backwards")

    with pytest.raises(errors.CheckViolation):
        with db_conn.transaction():
            insert_exclusion(
                db_conn, company_id, dt.date(2030, 5, 1), dt.date(2030, 4, 30)
            )

    assert count_rows(db_conn, "company_exclusions") == 0


def test_exclusion_ending_on_its_start_date_is_allowed(db_conn):
    # Boundary case for the CHECK constraint (excluded_at <= excluded_until).
    company_id = insert_company(db_conn, "Same Day Co", "same day")
    insert_exclusion(db_conn, company_id, dt.date(2030, 5, 1), dt.date(2030, 5, 1))

    assert count_rows(db_conn, "company_exclusions") == 1


def test_second_exclusion_for_same_company_is_rejected(db_conn):
    company_id = insert_company(db_conn, "Repeat Ltd", "repeat")
    insert_exclusion(db_conn, company_id, dt.date(2030, 1, 1), dt.date(2030, 5, 1))

    with pytest.raises(errors.UniqueViolation):
        with db_conn.transaction():
            insert_exclusion(db_conn, company_id, dt.date(2030, 6, 1), None)

    row = db_conn.execute(
        "SELECT excluded_until FROM company_exclusions WHERE company_id = %s",
        (company_id,),
    ).fetchone()
    assert row == (dt.date(2030, 5, 1),)


# --- transaction behavior ----------------------------------------------------


class _DeliberateRollback(Exception):
    pass


def test_savepoint_rollback_discards_only_its_own_changes(db_conn):
    kept_id = insert_company(db_conn, "Kept Co", "kept")

    with pytest.raises(_DeliberateRollback):
        with db_conn.transaction():
            insert_company(db_conn, "Discarded Co", "discarded")
            assert count_rows(db_conn, "companies") == 2
            raise _DeliberateRollback

    rows = db_conn.execute("SELECT company_id FROM companies").fetchall()
    assert rows == [(kept_id,)]


def test_test_changes_are_not_visible_to_other_connections(
    empty_schema, open_test_connection
):
    conn, schema_name = empty_schema
    db.initialize_schema(conn)
    insert_company(conn, "Invisible Co", "invisible")

    # A second, independent connection must not see the uncommitted schema,
    # which proves nothing was committed by the test or by initialize_schema().
    with open_test_connection() as observer:
        row = observer.execute(
            "SELECT to_regnamespace(%s) IS NULL", (schema_name,)
        ).fetchone()
    assert row == (True,)


# --- schema initialization ---------------------------------------------------


def test_initialize_schema_creates_tables_and_is_repeatable(empty_schema):
    conn, schema_name = empty_schema
    assert tables_in_schema(conn, schema_name) == set()

    db.initialize_schema(conn)

    assert tables_in_schema(conn, schema_name) == EXPECTED_TABLES
    assert EXPECTED_INDEXES <= indexes_in_schema(conn, schema_name)

    # Existing data must survive a repeated initialization.
    company_id = insert_company(conn, "Persistent Co", "persistent")

    db.initialize_schema(conn)

    assert tables_in_schema(conn, schema_name) == EXPECTED_TABLES
    assert EXPECTED_INDEXES <= indexes_in_schema(conn, schema_name)
    row = conn.execute(
        "SELECT name FROM companies WHERE company_id = %s", (company_id,)
    ).fetchone()
    assert row == ("Persistent Co",)
