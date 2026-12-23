"""PostgreSQL integration tests for job_hunter.migrations and migration 002.

Skipped unless RUN_DB_INTEGRATION=1. Uses the safety guards and rollback-only
isolated schemas from tests/integration/conftest.py (the concurrency test uses
the committed, self-dropping schema). All data is synthetic.
"""

from __future__ import annotations

import datetime as dt
import os
import re

import psycopg
import pytest
from psycopg import errors, sql

from job_hunter import company_repository as repo
from job_hunter import db, migrations
from job_hunter import exclusion_service as svc
from job_hunter.company_repository import (
    ExclusionOperation,
    ExclusionSnapshot,
    ExclusionSource,
)
from job_hunter.migrations import Migration, MigrationError, SchemaMismatchError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

ALL_TABLES = set(migrations.EXPECTED_COLUMNS)
INITIAL_TABLES = {"companies", "company_aliases", "company_exclusions"}
INTRANS = psycopg.pq.TransactionStatus.INTRANS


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


def recorded_migrations(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()


def history_count(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM company_exclusion_history").fetchone()
    assert row is not None
    return row[0]


def dump(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    return {
        "companies": conn.execute(
            "SELECT company_id, name, normalized_name FROM companies ORDER BY company_id"
        ).fetchall(),
        "aliases": conn.execute(
            "SELECT alias_id, company_id, alias, normalized_alias "
            "FROM company_aliases ORDER BY alias_id"
        ).fetchall(),
        "exclusions": conn.execute(
            "SELECT company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason "
            "FROM company_exclusions ORDER BY company_id"
        ).fetchall(),
    }


def seed_initial_data(conn: psycopg.Connection) -> dict[str, int]:
    """Synthetic data written directly with SQL, as a 001-era database would hold."""
    legacy = repo.insert_company(conn, "Legacy Estimated Ltd", "legacy estimated")
    forever = repo.insert_company(conn, "Forever Corp", "forever")
    eligible = repo.insert_company(conn, "Eligible Co", "eligible")
    repo.insert_company_alias(conn, legacy, "LEL", "lel")
    repo.insert_company_exclusion(
        conn, legacy, dt.date(2030, 1, 15), dt.date(2030, 5, 15),
        excluded_at_is_estimated=True, reason="legacy list",
    )
    repo.insert_company_exclusion(
        conn, forever, dt.date(2030, 2, 1), None, excluded_at_is_estimated=False
    )
    return {"legacy": legacy, "forever": forever, "eligible": eligible}


# --- fresh database and repeated runs ----------------------------------------


def test_fresh_database_is_fully_migrated(empty_schema):
    conn, schema_name = empty_schema
    assert tables_in_schema(conn, schema_name) == set()

    assert migrations.apply_migrations(conn) == [1, 2, 3, 4]

    assert tables_in_schema(conn, schema_name) == ALL_TABLES
    assert recorded_migrations(conn) == [
        (m.version, m.name, m.checksum) for m in migrations.load_migrations()
    ]
    assert "company_exclusion_history_company_event_idx" in indexes_in_schema(conn, schema_name)
    assert history_count(conn) == 0
    assert conn.info.transaction_status == INTRANS  # caller's transaction untouched


def test_repeated_migration_is_a_noop(db_conn):
    ids = seed_initial_data(db_conn)
    svc.cancel_exclusion(db_conn, ids["forever"], as_of=dt.date(2030, 3, 1),
                         source=ExclusionSource.MANUAL)
    before = (dump(db_conn), recorded_migrations(db_conn), history_count(db_conn))

    assert migrations.apply_migrations(db_conn) == []
    assert migrations.apply_migrations(db_conn) == []

    assert (dump(db_conn), recorded_migrations(db_conn), history_count(db_conn)) == before


# --- upgrading a database initialized with 001 -------------------------------


def test_001_database_is_upgraded_preserving_data_and_backfilling_history(empty_schema):
    conn, schema_name = empty_schema
    db.initialize_schema(conn)  # the pre-migration-runner initialization
    ids = seed_initial_data(conn)
    before = dump(conn)
    assert tables_in_schema(conn, schema_name) == INITIAL_TABLES

    assert migrations.apply_migrations(conn) == [1, 2, 3, 4]

    assert tables_in_schema(conn, schema_name) == ALL_TABLES
    assert dump(conn) == before

    legacy_history = repo.get_exclusion_history(conn, ids["legacy"])
    assert len(legacy_history) == 1
    event = legacy_history[0]
    assert event.operation is ExclusionOperation.BACKFILL
    assert event.source is ExclusionSource.UNKNOWN
    assert event.previous is None
    assert event.resulting == ExclusionSnapshot(
        dt.date(2030, 1, 15), dt.date(2030, 5, 15), True, "legacy list"
    )
    assert event.event_reason  # explains that the origin is unknown
    assert event.recorded_at.tzinfo is not None

    forever_history = repo.get_exclusion_history(conn, ids["forever"])
    assert [e.resulting for e in forever_history] == [
        ExclusionSnapshot(dt.date(2030, 2, 1), None, False, None)  # still indefinite
    ]
    assert repo.get_exclusion_history(conn, ids["eligible"]) == []

    # A second run neither re-applies nor duplicates the backfill.
    assert migrations.apply_migrations(conn) == []
    assert history_count(conn) == 2


def test_version_2_database_is_upgraded_preserving_data(empty_schema):
    conn, schema_name = empty_schema
    known = migrations.load_migrations()
    assert migrations.apply_migrations(conn, migrations=known[:2]) == [1, 2]
    ids = seed_initial_data(conn)
    svc.cancel_exclusion(conn, ids["forever"], as_of=dt.date(2030, 3, 1),
                         source=ExclusionSource.MANUAL)
    before = (dump(conn), history_count(conn), recorded_migrations(conn))

    assert migrations.apply_migrations(conn) == [3, 4]

    assert tables_in_schema(conn, schema_name) == ALL_TABLES
    assert (dump(conn), history_count(conn)) == before[:2]
    assert recorded_migrations(conn)[:2] == before[2]
    assert migrations.apply_migrations(conn) == []


def test_failed_003_leaves_a_version_2_database_untouched(empty_schema):
    conn, schema_name = empty_schema
    known = migrations.load_migrations()
    migrations.apply_migrations(conn, migrations=known[:2])
    seed_initial_data(conn)
    before = (dump(conn), tables_in_schema(conn, schema_name), recorded_migrations(conn))
    failing = Migration(3, known[2].name, known[2].sql + "\nSELECT 1/0;")

    with pytest.raises(errors.DivisionByZero):
        migrations.apply_migrations(conn, migrations=[*known[:2], failing])

    assert (dump(conn), tables_in_schema(conn, schema_name), recorded_migrations(conn)) == before


def version_3_database(conn: psycopg.Connection) -> tuple:
    """Migrate to version 3 with a job; return the data that 004 must preserve."""
    known = migrations.load_migrations()
    assert migrations.apply_migrations(conn, migrations=known[:3]) == [1, 2, 3]
    seed_initial_data(conn)
    conn.execute(
        "INSERT INTO jobs (title, content_hash, content_changed_at, job_url, "
        " first_seen_at, last_seen_at) "
        "VALUES ('Engineer', repeat('a', 64), now(), 'https://example.com/1', now(), now())"
    )
    return version_3_contents(conn)


def version_3_contents(conn: psycopg.Connection) -> tuple:
    jobs = conn.execute("SELECT * FROM jobs ORDER BY job_id").fetchall()
    return dump(conn), jobs, history_count(conn), recorded_migrations(conn)[:3]


def test_version_3_database_is_upgraded_preserving_data(empty_schema):
    conn, schema_name = empty_schema
    before = version_3_database(conn)
    assert migrations.apply_migrations(conn) == [4]
    assert tables_in_schema(conn, schema_name) == ALL_TABLES
    assert version_3_contents(conn) == before
    assert migrations.apply_migrations(conn) == []


def test_failed_004_leaves_a_version_3_database_untouched(empty_schema):
    conn, schema_name = empty_schema
    before = version_3_database(conn)
    tables = tables_in_schema(conn, schema_name)
    known = migrations.load_migrations()
    failing = Migration(4, known[3].name, known[3].sql + "\nSELECT 1/0;")
    with pytest.raises(errors.DivisionByZero):
        migrations.apply_migrations(conn, migrations=[*known[:3], failing])
    assert version_3_contents(conn) == before
    assert tables_in_schema(conn, schema_name) == tables
    assert len(recorded_migrations(conn)) == 3


@pytest.mark.parametrize("index", [2, 3], ids=["003", "004"])
def test_rerunning_a_script_changes_nothing(db_conn, index):
    db_conn.execute(migrations.load_migrations()[index].sql)
    migrations.verify_schema(db_conn)


def test_rerunning_002_script_does_not_duplicate_backfill(db_conn):
    ids = seed_initial_data(db_conn)  # raw writes: no history yet
    managed = repo.insert_company(db_conn, "Managed Co", "managed")
    svc.create_exclusion(db_conn, managed, excluded_at=dt.date(2030, 1, 1),
                         excluded_until=None, excluded_at_is_estimated=False,
                         source=ExclusionSource.MANUAL)
    script = migrations.load_migrations()[1].sql

    db_conn.execute(script)
    after_first = history_count(db_conn)
    db_conn.execute(script)

    assert after_first == 3  # two backfills + the CREATE event
    assert history_count(db_conn) == after_first
    assert [e.operation for e in repo.get_exclusion_history(db_conn, managed)] == [
        ExclusionOperation.CREATE
    ]
    assert len(repo.get_exclusion_history(db_conn, ids["legacy"])) == 1


# --- failure handling --------------------------------------------------------


def test_failed_migration_rolls_back_the_whole_run(empty_schema):
    conn, schema_name = empty_schema
    broken = [
        Migration(1, "initial", db.load_schema_sql()),
        Migration(2, "broken", "CREATE TABLE partial_table (id int); SELECT 1/0;"),
    ]

    with pytest.raises(errors.DivisionByZero):
        migrations.apply_migrations(conn, migrations=broken)

    assert tables_in_schema(conn, schema_name) == set()  # not even schema_migrations
    assert conn.info.transaction_status == INTRANS


def test_failed_002_leaves_a_001_database_untouched(empty_schema):
    conn, schema_name = empty_schema
    db.initialize_schema(conn)
    seed_initial_data(conn)
    before = dump(conn)
    real = migrations.load_migrations()
    failing_002 = Migration(2, real[1].name, real[1].sql + "\nSELECT 1/0;")

    with pytest.raises(errors.DivisionByZero):
        migrations.apply_migrations(conn, migrations=[real[0], failing_002])

    assert tables_in_schema(conn, schema_name) == INITIAL_TABLES
    assert dump(conn) == before


_COMPANIES_SQL = (
    "CREATE TABLE companies ("
    " company_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
    " name TEXT NOT NULL, normalized_name TEXT NOT NULL);"
)

# A history table with the right columns, primary key and foreign key, but
# none of 002's CHECK constraints (and, before 002 runs, no triggers).
_HISTORY_WITHOUT_CHECKS_SQL = (
    "CREATE TABLE company_exclusion_history ("
    " event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
    " company_id BIGINT NOT NULL REFERENCES companies (company_id),"
    " operation TEXT NOT NULL, source TEXT NOT NULL,"
    " recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),"
    " previous_excluded_at DATE, previous_excluded_until DATE,"
    " previous_excluded_at_is_estimated BOOLEAN, previous_reason TEXT,"
    " resulting_excluded_at DATE, resulting_excluded_until DATE,"
    " resulting_excluded_at_is_estimated BOOLEAN, resulting_reason TEXT,"
    " event_reason TEXT);"
)


@pytest.mark.parametrize(
    "setup_sql, problem",
    [
        (
            "CREATE TABLE companies ("
            " company_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
            " name TEXT NOT NULL, normalized_name TEXT NOT NULL, status TEXT)",
            "companies.status is unexpected",
        ),
        (
            _COMPANIES_SQL
            + "CREATE TABLE company_exclusions ("
            " company_id BIGINT PRIMARY KEY REFERENCES companies (company_id),"
            " excluded_at DATE NOT NULL, excluded_until DATE,"
            " reason VARCHAR(200),"
            " excluded_at_is_estimated BOOLEAN NOT NULL DEFAULT FALSE)",
            "company_exclusions.reason",
        ),
        (
            _COMPANIES_SQL
            + "CREATE TABLE company_exclusions ("
            " company_id BIGINT PRIMARY KEY REFERENCES companies (company_id),"
            " excluded_at DATE NOT NULL, excluded_until DATE, reason TEXT,"
            " excluded_at_is_estimated BOOLEAN NOT NULL DEFAULT FALSE)",
            "company_exclusions CHECK",
        ),
        (
            _COMPANIES_SQL
            + "CREATE TABLE company_exclusions ("
            " company_id BIGINT PRIMARY KEY,"
            " excluded_at DATE NOT NULL, excluded_until DATE, reason TEXT,"
            " excluded_at_is_estimated BOOLEAN NOT NULL DEFAULT FALSE,"
            " CHECK (excluded_until IS NULL OR excluded_at <= excluded_until))",
            "company_exclusions foreign key",
        ),
        (
            _COMPANIES_SQL
            + "CREATE UNIQUE INDEX companies_unique_normalized_name ON companies (normalized_name)",
            "companies unique key ('normalized_name',) is unexpected",
        ),
        (
            _COMPANIES_SQL
            + "CREATE TABLE company_aliases ("
            " alias_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
            " company_id BIGINT NOT NULL REFERENCES companies (company_id),"
            " alias TEXT NOT NULL, normalized_alias TEXT NOT NULL)",
            "company_aliases unique key ('company_id', 'normalized_alias') is missing",
        ),
        (
            _COMPANIES_SQL
            + "CREATE INDEX companies_normalized_name_idx ON companies (name)",
            "companies index",
        ),
        (
            _COMPANIES_SQL + _HISTORY_WITHOUT_CHECKS_SQL,
            "company_exclusion_history CHECK",
        ),
    ],
    ids=["extra-column", "different-type", "missing-check", "missing-foreign-key",
         "unique-normalized-name", "missing-alias-unique", "index-on-wrong-column",
         "history-without-checks"],
)
def test_incompatible_existing_schema_is_not_marked_migrated(empty_schema, setup_sql, problem):
    conn, schema_name = empty_schema
    conn.execute(setup_sql)
    before = tables_in_schema(conn, schema_name)

    with pytest.raises(SchemaMismatchError, match=re.escape(problem)):
        migrations.apply_migrations(conn)

    assert tables_in_schema(conn, schema_name) == before  # no schema_migrations, no history


def _drop_constraint(conn: psycopg.Connection, table: str, contype: str) -> None:
    row = conn.execute(
        "SELECT conname FROM pg_constraint "
        "WHERE conrelid = %s::regclass AND contype = %s::\"char\"",
        (table, contype),
    ).fetchone()
    assert row is not None
    conn.execute(
        sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
            sql.Identifier(table), sql.Identifier(row[0])
        )
    )


@pytest.mark.parametrize(
    "drift, problem",
    [
        (lambda c: c.execute(
            "ALTER TABLE company_exclusion_history "
            "DISABLE TRIGGER company_exclusion_history_no_update_delete"),
         "company_exclusion_history trigger"),
        (lambda c: c.execute(
            "DROP TRIGGER company_exclusion_history_no_truncate ON company_exclusion_history"),
         "company_exclusion_history trigger"),
        (lambda c: c.execute(
            "CREATE OR REPLACE FUNCTION company_exclusion_history_reject_change() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END; $$"),
         "company_exclusion_history trigger"),
        (lambda c: _drop_constraint(c, "company_exclusions", "c"),
         "company_exclusions CHECK"),
        (lambda c: _drop_constraint(c, "company_exclusion_history", "f"),
         "company_exclusion_history foreign key"),
        (lambda c: _drop_constraint(c, "company_aliases", "u"),
         "company_aliases unique key"),
        (lambda c: c.execute("CREATE UNIQUE INDEX drift_idx ON companies (normalized_name)"),
         "companies unique key"),
        (lambda c: c.execute("DROP INDEX company_exclusion_history_company_event_idx"),
         "company_exclusion_history index"),
        (lambda c: c.execute("ALTER TABLE jobs ADD COLUMN poster_full_name TEXT"),
         "jobs.poster_full_name is unexpected"),
        (lambda c: c.execute("ALTER TABLE jobs DROP CONSTRAINT jobs_content_hash_format"),
         "jobs CHECK"),
        (lambda c: _drop_constraint(c, "active_csv_datasets", "f"),
         "active_csv_datasets foreign key"),
        (lambda c: _drop_constraint(c, "job_identities", "p"),
         "job_identities primary key"),
        (lambda c: c.execute("DROP INDEX jobs_company_id_idx"),
         "jobs index"),
        (lambda c: c.execute("ALTER TABLE search_runs DROP CONSTRAINT search_runs_results"),
         "search_runs CHECK"),
        (lambda c: _drop_constraint(c, "search_lock", "p"),
         "search_lock primary key"),
        (lambda c: c.execute(
            "ALTER TABLE job_progress DROP CONSTRAINT job_progress_next_attempt"),
         "job_progress CHECK"),
        (lambda c: _drop_constraint(c, "presented_jobs", "p"),
         "presented_jobs primary key"),
        (lambda c: _drop_constraint(c, "presented_jobs", "f"),
         "presented_jobs foreign key"),
        (lambda c: c.execute("DROP INDEX verified_matches_job_id_idx"),
         "verified_matches index"),
    ],
    ids=["trigger-disabled", "trigger-dropped", "trigger-function-replaced",
         "check-dropped", "foreign-key-dropped", "unique-dropped", "unique-added",
         "index-dropped", "job-column-added", "job-check-dropped",
         "active-dataset-foreign-key-dropped", "job-identity-key-dropped",
         "job-index-dropped", "run-check-dropped", "search-lock-key-dropped",
         "progress-check-dropped", "presented-key-dropped", "presented-foreign-key-dropped",
         "match-index-dropped"],
)
def test_schema_drift_after_migration_is_detected(db_conn, drift, problem):
    migrations.verify_schema(db_conn)  # the migrated schema itself passes
    drift(db_conn)

    with pytest.raises(SchemaMismatchError, match=re.escape(problem)):
        migrations.verify_schema(db_conn)
    with pytest.raises(SchemaMismatchError):
        migrations.apply_migrations(db_conn)  # an up-to-date run still verifies


def test_temporary_tables_cannot_shadow_migration_targets(empty_schema):
    conn, _schema_name = empty_schema
    db.initialize_schema(conn)
    ids = seed_initial_data(conn)
    # Created last: pg_temp is searched first by default, so this would
    # otherwise shadow the real table during 002's backfill.
    conn.execute(
        "CREATE TEMPORARY TABLE company_exclusions ("
        " company_id BIGINT, excluded_at DATE, excluded_until DATE,"
        " excluded_at_is_estimated BOOLEAN, reason TEXT)"
    )
    conn.execute(
        "INSERT INTO pg_temp.company_exclusions VALUES (%s, %s, NULL, FALSE, 'shadow')",
        (ids["eligible"], dt.date(2030, 1, 1)),
    )

    migrations.apply_migrations(conn)

    conn.execute("DROP TABLE pg_temp.company_exclusions")
    assert history_count(conn) == 2  # the two real exclusions only
    assert repo.get_exclusion_history(conn, ids["eligible"]) == []


def test_callers_search_path_is_restored(db_conn):
    before = db_conn.execute("SELECT current_setting('search_path')").fetchone()
    migrations.apply_migrations(db_conn)
    assert db_conn.execute("SELECT current_setting('search_path')").fetchone() == before


def test_migrations_refuse_repeatable_read(committed_schema):
    conn = committed_schema()
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with pytest.raises(MigrationError, match="READ COMMITTED"):
        migrations.apply_migrations(conn)


def test_edited_migration_is_rejected(db_conn):
    db_conn.execute(
        "UPDATE schema_migrations SET checksum = %s WHERE version = 1", ("0" * 64,)
    )
    with pytest.raises(MigrationError, match="differs"):
        migrations.apply_migrations(db_conn)


def test_database_newer_than_code_is_rejected(db_conn):
    db_conn.execute(
        "INSERT INTO schema_migrations (version, name, checksum) VALUES (5, 'future', 'x')"
    )
    with pytest.raises(MigrationError, match="unknown"):
        migrations.apply_migrations(db_conn)
    assert len(recorded_migrations(db_conn)) == 5


# --- the history table -------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE company_exclusion_history SET event_reason = 'tampered'",
        "DELETE FROM company_exclusion_history",
        "TRUNCATE company_exclusion_history",
    ],
    ids=["update", "delete", "truncate"],
)
def test_history_is_append_only(db_conn, statement):
    company_id = repo.insert_company(db_conn, "Audited Co", "audited")
    svc.create_exclusion(db_conn, company_id, excluded_at=dt.date(2030, 1, 1),
                         excluded_until=None, excluded_at_is_estimated=False,
                         source=ExclusionSource.MANUAL)
    before = repo.get_exclusion_history(db_conn, company_id)

    with pytest.raises(errors.RaiseException, match="append-only"):
        with db_conn.transaction():
            db_conn.execute(statement)

    assert repo.get_exclusion_history(db_conn, company_id) == before


_D1, _D2 = dt.date(2030, 1, 1), dt.date(2030, 5, 1)


@pytest.mark.parametrize(
    "values",
    [
        {"operation": "CREATE", "source": "MANUAL",
         "previous_excluded_at": _D1, "previous_excluded_at_is_estimated": False,
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
        {"operation": "EDIT", "source": "MANUAL",
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
        {"operation": "CANCEL", "source": "MANUAL",
         "previous_excluded_at": _D1, "previous_excluded_at_is_estimated": False},
        {"operation": "BACKFILL", "source": "MANUAL",
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
        {"operation": "CREATE", "source": "UNKNOWN",
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
        {"operation": "CREATE", "source": "MANUAL",
         "resulting_excluded_at": _D2, "resulting_excluded_until": _D1,
         "resulting_excluded_at_is_estimated": False},
        {"operation": "CREATE", "source": "MANUAL",
         "resulting_excluded_at": _D1},  # estimation flag missing
        {"operation": "EDIT", "source": "MANUAL",
         "previous_excluded_until": _D2, "previous_excluded_at_is_estimated": False,
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
        {"operation": "DELETE", "source": "MANUAL",
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
        {"operation": "CREATE", "source": "ROBOT",
         "resulting_excluded_at": _D1, "resulting_excluded_at_is_estimated": False},
    ],
    ids=["create-with-previous", "edit-without-previous", "cancel-without-resulting",
         "backfill-known-source", "unknown-source-not-backfill", "end-before-start",
         "missing-flag", "previous-until-without-start", "bad-operation", "bad-source"],
)
def test_history_constraints_reject_malformed_events(db_conn, values):
    company_id = repo.insert_company(db_conn, "Checked Co", "checked")
    columns = ["company_id", *values]
    placeholders = ", ".join(["%s"] * len(columns))
    query = (
        f"INSERT INTO company_exclusion_history ({', '.join(columns)}) "
        f"VALUES ({placeholders})"
    )  # column names come only from the fixed parameter list above

    with pytest.raises(errors.CheckViolation):
        with db_conn.transaction():
            db_conn.execute(query, [company_id, *values.values()])

    assert history_count(db_conn) == 0


def test_history_requires_an_existing_company(db_conn):
    row = db_conn.execute("SELECT COALESCE(MAX(company_id), 0) + 1000 FROM companies").fetchone()
    with pytest.raises(errors.ForeignKeyViolation):
        with db_conn.transaction():
            repo.insert_exclusion_history_event(
                db_conn, row[0], ExclusionOperation.CREATE, ExclusionSource.MANUAL,
                previous=None, resulting=ExclusionSnapshot(_D1, None, False, None),
            )


# --- concurrency -------------------------------------------------------------


def test_server_pid_identifies_the_session_in_pg_stat_activity(committed_schema, server_pid):
    # The lock-wait helper looks sessions up by this PID. (The client-reported
    # PID from the connection handshake may differ behind a proxy and is not used.)
    monitored, observer = committed_schema(), committed_schema()
    pid = server_pid(monitored)
    row = observer.execute(
        "SELECT application_name FROM pg_stat_activity WHERE pid = %s", (pid,)
    ).fetchone()
    assert row is not None
    assert row[0] == "job_hunter_integration_tests"


def test_concurrent_migration_runs_are_serialized(committed_schema, background, wait_until_blocked,
                                                  server_pid):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)

    with first.transaction():
        assert migrations.apply_migrations(first) == []  # holds the advisory lock
        call = background(lambda: migrations.apply_migrations(second))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)
    assert call.outcome() == []

    assert len(recorded_migrations(observer)) == 4
