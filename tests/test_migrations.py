"""Unit tests for job_hunter.migrations.

No database is used: a scripted fake connection stands in for psycopg.
"""

from __future__ import annotations

import dataclasses
import hashlib
from importlib import resources
import re
import subprocess
import sys
from unittest import mock

import psycopg
import pytest

from job_hunter import db, migrations
from job_hunter.migrations import (
    AppliedMigration,
    Migration,
    MigrationError,
    SchemaMismatchError,
    compare_schema,
    parse_migration_filename,
    plan_migrations,
    validate_migration_sequence,
)

# Pinned checksums. A migration's text must never change once it may have been
# applied anywhere: the runner rejects a database whose recorded checksum
# differs. If one of these tests fails, add a new migration instead of editing
# an existing one.
MIGRATION_001_SHA256 = "007ec95cfdc11273744a7d8c05a9f490977ad609f3f527f68f662a79e2caed10"
MIGRATION_002_SHA256 = "f3f2c216770fd3081e944af462b021a2379ef1c7f8cc296ab461417e5fec96e7"
MIGRATION_003_SHA256 = "c337914811c36036f57401356c0f9adfe039efddc2d92e958d867295b8f3fcbb"
MIGRATION_004_SHA256 = "140a8d2bac2e37243344c53ed3aa7ee564a66795648618e5eb84ae10d795aa37"


def sql_statements_only(text: str) -> str:
    """Lower-cased SQL with "--" comments removed."""
    return "\n".join(line.split("--", 1)[0] for line in text.lower().splitlines())


# --- loading -----------------------------------------------------------------


def test_load_migrations_returns_packaged_scripts_in_order():
    loaded = migrations.load_migrations()
    assert [(m.version, m.name) for m in loaded] == [
        (1, "initial"),
        (2, "exclusion_history"),
        (3, "jobs_and_csv_datasets"),
        (4, "search_runs"),
    ]


def test_migration_001_is_the_unchanged_initial_schema():
    first = migrations.load_migrations()[0]
    assert first.sql == db.load_schema_sql()
    assert first.checksum == MIGRATION_001_SHA256


@pytest.mark.parametrize(
    "filename, checksum",
    [
        ("001_initial.sql", MIGRATION_001_SHA256),
        ("002_exclusion_history.sql", MIGRATION_002_SHA256),
        ("003_jobs_and_csv_datasets.sql", MIGRATION_003_SHA256),
        ("004_search_runs.sql", MIGRATION_004_SHA256),
    ],
)
def test_migration_files_are_pinned_byte_for_byte(filename, checksum):
    raw = (resources.files("job_hunter") / "sql" / filename).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == checksum


def test_migration_checksums_are_pinned():
    assert [m.checksum for m in migrations.load_migrations()] == [
        MIGRATION_001_SHA256,
        MIGRATION_002_SHA256,
        MIGRATION_003_SHA256,
        MIGRATION_004_SHA256,
    ]


class _FakeEntry:
    def __init__(self, name, text="SELECT 1;"):
        self.name = name
        self._text = text

    def read_text(self, encoding):
        return self._text


class _FakeDirectory:
    def __init__(self, names):
        self.entries = [_FakeEntry(name) for name in names]

    def __truediv__(self, other):
        return self

    def iterdir(self):
        return iter(self.entries)


@pytest.mark.parametrize("bad_name", ["2_second.sql", "002-second.sql", "002_Second.sql"])
def test_misnamed_sql_file_is_rejected_not_skipped(bad_name):
    directory = _FakeDirectory(["001_initial.sql", bad_name])
    with mock.patch.object(migrations.resources, "files", return_value=directory):
        with pytest.raises(MigrationError, match="not named"):
            migrations.load_migrations()


def test_non_sql_files_are_ignored():
    directory = _FakeDirectory(["001_initial.sql", "README.md", "__init__.py"])
    with mock.patch.object(migrations.resources, "files", return_value=directory):
        assert [m.version for m in migrations.load_migrations()] == [1]


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("001_initial.sql", (1, "initial")),
        ("002_exclusion_history.sql", (2, "exclusion_history")),
        ("123_a_b_c.sql", (123, "a_b_c")),
        ("1_initial.sql", None),
        ("001-initial.sql", None),
        ("001_Initial.sql", None),
        ("001_initial.sql.bak", None),
        ("README.md", None),
        ("__init__.py", None),
    ],
)
def test_parse_migration_filename(filename, expected):
    assert parse_migration_filename(filename) == expected


def test_checksum_is_sha256_of_sql_text():
    migration = Migration(1, "x", "SELECT 1;")
    assert migration.checksum == hashlib.sha256(b"SELECT 1;").hexdigest()
    assert Migration(1, "x", "SELECT 2;").checksum != migration.checksum


@pytest.mark.parametrize(
    "versions",
    [[], [2], [1, 3], [1, 1], [2, 1], [0, 1]],
)
def test_invalid_migration_sequences_are_rejected(versions):
    sequence = [Migration(v, f"m{v}", "SELECT 1;") for v in versions]
    with pytest.raises(MigrationError):
        validate_migration_sequence(sequence)


def test_importing_migrations_does_not_connect():
    # A fresh interpreter, so the import really happens (and nothing here is
    # reloaded, which would replace the exception classes other tests use).
    code = (
        "import psycopg\n"
        "def refuse(*args, **kwargs):\n"
        "    raise AssertionError('connect called on import')\n"
        "psycopg.connect = refuse\n"
        "import job_hunter.migrations, job_hunter.exclusion_service\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


# --- static checks on 002 ----------------------------------------------------


def migration_002_sql() -> str:
    return sql_statements_only(migrations.load_migrations()[1].sql)


def test_002_only_adds_objects_and_never_alters_existing_tables():
    sql = migration_002_sql()
    assert "alter table" not in sql
    assert "drop table" not in sql
    assert "truncate company_exclusions" not in sql
    assert not re.search(r"(update|delete\s+from)\s+(companies|company_aliases|company_exclusions)\b", sql)


def test_002_backfill_is_rerun_safe_and_does_not_invent_origin():
    sql = migration_002_sql()
    assert "insert into company_exclusion_history" in sql
    assert "where not exists" in sql
    assert "'backfill', 'unknown'" in sql


def test_002_has_no_status_enum():
    sql = migration_002_sql()
    assert "create type" not in sql
    assert "is_excluded" not in sql


def test_003_only_adds_objects_and_stores_no_poster_data():
    sql = sql_statements_only(migrations.load_migrations()[2].sql)
    assert not re.search(r"\b(alter|drop|truncate|update|delete|insert|cascade)\b", sql)
    assert "poster" not in sql
    assert "create type" not in sql


def test_004_only_adds_objects_and_does_not_mention_companies():
    sql = sql_statements_only(migrations.load_migrations()[3].sql)
    assert not re.search(r"\b(alter|drop|truncate|update|delete|insert|cascade)\b", sql)
    assert "compan" not in sql  # processing states are no company states
    assert "create type" not in sql


def test_004_allows_exactly_the_values_the_code_uses():
    from job_hunter.job_processing import JobState, VerificationKind
    from job_hunter.search_repository import RunOutcome, SearchMode, TerminationReason

    literals = {
        spec.columns: spec.literals
        for table in ("search_runs", "job_progress", "verified_matches")
        for spec in migrations.EXPECTED_SCHEMA.checks[table]
    }
    for column, enum in {
        "mode": SearchMode, "outcome": RunOutcome, "termination_reason": TerminationReason,
        "state": JobState, "verification_kind": VerificationKind,
    }.items():
        assert literals[frozenset({column})] == {member.value for member in enum}


def test_expected_columns_appear_in_migration_sql():
    all_sql = "\n".join(m.sql for m in migrations.load_migrations()).lower()
    for table, columns in migrations.EXPECTED_COLUMNS.items():
        if table == "schema_migrations":
            continue  # created by the runner, not by a migration script
        assert table in all_sql
        for column in columns:
            assert column in all_sql, f"{table}.{column}"


# --- plan_migrations ---------------------------------------------------------

KNOWN = [
    Migration(1, "initial", "CREATE TABLE a (id int);"),
    Migration(2, "second", "CREATE TABLE b (id int);"),
    Migration(3, "third", "CREATE TABLE c (id int);"),
]


def applied(*migrations_: Migration) -> list[AppliedMigration]:
    return [AppliedMigration(m.version, m.name, m.checksum) for m in migrations_]


def test_plan_fresh_database_applies_everything():
    assert plan_migrations(KNOWN, []) == KNOWN


def test_plan_partial_database_applies_the_rest_in_order():
    assert plan_migrations(KNOWN, applied(KNOWN[0])) == KNOWN[1:]


def test_plan_current_database_applies_nothing():
    assert plan_migrations(KNOWN, applied(*KNOWN)) == []


def test_plan_rejects_migrations_unknown_to_the_code():
    with pytest.raises(MigrationError, match="unknown"):
        plan_migrations(KNOWN[:2], applied(*KNOWN))


def test_plan_rejects_gap_in_recorded_versions():
    with pytest.raises(MigrationError, match="contiguous"):
        plan_migrations(KNOWN, applied(KNOWN[0], KNOWN[2]))


def test_plan_rejects_changed_checksum():
    edited = AppliedMigration(1, "initial", "0" * 64)
    with pytest.raises(MigrationError, match="differs"):
        plan_migrations(KNOWN, [edited])


def test_plan_rejects_changed_name():
    renamed = AppliedMigration(1, "renamed", KNOWN[0].checksum)
    with pytest.raises(MigrationError, match="differs"):
        plan_migrations(KNOWN, [renamed])


# --- constraint_literals -----------------------------------------------------


@pytest.mark.parametrize(
    "definition, expected",
    [
        ("CHECK (((excluded_until IS NULL) OR (excluded_at <= excluded_until)))", set()),
        ("CHECK ((operation = ANY (ARRAY['CREATE'::text, 'EDIT'::text])))", {"CREATE", "EDIT"}),
        ("CHECK ((operation = ANY ('{CREATE,EDIT}'::text[])))", {"CREATE", "EDIT"}),
        ("CHECK (((operation = 'BACKFILL'::text) = (source = 'UNKNOWN'::text)))",
         {"BACKFILL", "UNKNOWN"}),
        ("CHECK ((note <> 'it''s'::text))", {"it's"}),
    ],
)
def test_constraint_literals(definition, expected):
    assert migrations.constraint_literals(definition) == frozenset(expected)


# --- compare_schema ----------------------------------------------------------

from job_hunter.migrations import (  # noqa: E402 - grouped with the tests that use them
    CheckSpec,
    ForeignKeySpec,
    IndexSpec,
    SchemaDescription,
    TriggerSpec,
)

_FK = ForeignKeySpec(("parent_id",), "parent", ("id",))
_CHECK = CheckSpec(frozenset({"kind"}), frozenset({"A", "B"}))
_INDEX = IndexSpec("t_note_idx", ("note",))
_TRIGGER = TriggerSpec("t_guard", 27, "t_reject")

EXPECTED = SchemaDescription(
    columns={"t": {"id": ("bigint", False), "note": ("text", True)}},
    primary_keys={"t": ("id",)},
    unique_keys={"t": frozenset({("id",)})},
    indexes={"t": frozenset({_INDEX})},
    foreign_keys={"t": frozenset({_FK})},
    checks={"t": (_CHECK,)},
    triggers={"t": frozenset({_TRIGGER})},
)


def actual_with(**changes) -> SchemaDescription:
    return dataclasses.replace(EXPECTED, **changes)


def test_compare_identical_schema_has_no_problems():
    assert compare_schema(EXPECTED, actual_with()) == []


def test_packaged_expected_schema_is_self_consistent():
    expected = migrations.EXPECTED_SCHEMA
    assert compare_schema(expected, expected) == []
    tables = set(expected.columns)
    for mapping in (expected.primary_keys, expected.unique_keys, expected.foreign_keys,
                    expected.checks, expected.triggers):
        assert set(mapping) == tables
    for table, key in expected.primary_keys.items():
        assert key in expected.unique_keys[table]
    for table, specs in expected.checks.items():
        for spec in specs:
            assert spec.columns <= set(expected.columns[table]), (table, spec)


@pytest.mark.parametrize(
    "changes, fragment",
    [
        ({"columns": {}}, "table t is missing"),
        ({"columns": {"t": {"id": ("bigint", False)}}}, "t.note is missing"),
        ({"columns": {"t": {"id": ("integer", False), "note": ("text", True)}}}, "t.id is"),
        ({"columns": {"t": {"id": ("bigint", True), "note": ("text", True)}}}, "t.id is"),
        ({"columns": {"t": {"id": ("bigint", False), "note": ("text", True),
                            "x": ("text", True)}}}, "t.x is unexpected"),
        ({"primary_keys": {}}, "primary key"),
        ({"primary_keys": {"t": ("id", "note")}}, "primary key"),
        ({"unique_keys": {}}, "unique key ('id',) is missing"),
        ({"unique_keys": {"t": frozenset({("id",), ("note",)})}}, "unique key ('note',) is unexpected"),
        ({"indexes": {}}, "index"),
        ({"indexes": {"t": frozenset({IndexSpec("t_note_idx", ("id",))})}}, "index"),
        ({"indexes": {"t": frozenset({IndexSpec("t_note_idx", ("note",), usable=False)})}}, "index"),
        ({"foreign_keys": {}}, "foreign key"),
        ({"foreign_keys": {"t": frozenset({ForeignKeySpec(("parent_id",), "public.parent", ("id",))})}},
         "foreign key"),
        ({"foreign_keys": {"t": frozenset({ForeignKeySpec(("parent_id",), "parent", ("id",), on_delete="c")})}},
         "foreign key"),
        ({"foreign_keys": {"t": frozenset({ForeignKeySpec(("parent_id",), "parent", ("id",), validated=False)})}},
         "foreign key"),
        ({"foreign_keys": {"t": frozenset({_FK, ForeignKeySpec(("x",), "y", ("z",))})}}, "is unexpected"),
        ({"checks": {}}, "CHECK"),
        ({"checks": {"t": (CheckSpec(frozenset({"kind"}), frozenset({"A"})),)}}, "CHECK"),
        ({"checks": {"t": (CheckSpec(frozenset({"kind"}), frozenset({"A", "B"}), validated=False),)}}, "CHECK"),
        ({"checks": {"t": (_CHECK, _CHECK)}}, "is unexpected"),
        ({"triggers": {}}, "trigger"),
        ({"triggers": {"t": frozenset({TriggerSpec("t_guard", 27, "t_reject", enabled=False)})}}, "trigger"),
        ({"triggers": {"t": frozenset({TriggerSpec("t_guard", 26, "t_reject")})}}, "trigger"),
        ({"triggers": {"t": frozenset({TriggerSpec("t_guard", 27, "t_reject", unconditional=False)})}}, "trigger"),
        ({"triggers": {"t": frozenset({TriggerSpec("t_guard", 27, "t_reject", function_raises=False)})}}, "trigger"),
        ({"triggers": {"t": frozenset({TriggerSpec("t_guard", 27, "other.t_reject")})}}, "trigger"),
        ({"triggers": {"t": frozenset({_TRIGGER, TriggerSpec("extra", 5, "f")})}}, "is unexpected"),
    ],
)
def test_compare_reports_each_kind_of_difference(changes, fragment):
    problems = compare_schema(EXPECTED, actual_with(**changes))
    assert any(fragment in problem for problem in problems), problems


def test_extra_plain_indexes_are_allowed():
    extra = frozenset({_INDEX, IndexSpec("t_extra_idx", ("id", "note"))})
    assert compare_schema(EXPECTED, actual_with(indexes={"t": extra})) == []


def test_missing_table_is_reported_once():
    assert compare_schema(EXPECTED, SchemaDescription(columns={})) == ["table t is missing"]


# --- read_schema: catalog rows to descriptions -------------------------------


class CatalogConnection:
    """Answers read_schema's catalog queries with scripted rows."""

    def __init__(self, rows_by_query):
        self.rows_by_query = rows_by_query
        self.params = []

    def execute(self, query, params=None):
        self.params.append(params)
        cursor = mock.MagicMock()
        cursor.fetchall.return_value = self.rows_by_query.get(query, [])
        return cursor


def test_read_schema_maps_catalog_rows():
    conn = CatalogConnection({
        migrations._COLUMNS_QUERY: [("t", "id", "bigint", "NO"), ("t", "note", "text", "YES")],
        migrations._INDEXES_QUERY: [
            ("t", "t_pkey", True, True, True, ["id"]),
            ("t", "t_note_idx", False, False, True, ["note"]),
            ("t", "t_partial_key", False, True, False, ["note"]),
        ],
        migrations._FOREIGN_KEYS_QUERY: [
            ("t", ["parent_id"], "s", "parent", ["id"], "a", "a", True, False),
            ("t", ["other_id"], "public", "other", ["id"], "a", "a", True, False),
        ],
        migrations._CHECKS_QUERY: [
            ("t", ["kind"], "CHECK ((kind = ANY (ARRAY['A'::text, 'B'::text])))", True),
        ],
        migrations._TRIGGERS_QUERY: [
            ("t", "t_guard", 27, True, True, "s", "t_reject", True),
            ("t", "t_foreign", 34, True, True, "public", "t_reject", True),
        ],
    })

    description = migrations.read_schema(conn, "s", ["t"])

    assert description.columns == {"t": {"id": ("bigint", False), "note": ("text", True)}}
    assert description.primary_keys == {"t": ("id",)}
    # The partial unique index is described so that it can never match a key.
    assert description.unique_keys == {"t": frozenset({("id",), ("<unusable t_partial_key>",)})}
    assert description.indexes == {"t": frozenset({_INDEX})}
    assert description.foreign_keys == {"t": frozenset({
        _FK, ForeignKeySpec(("other_id",), "public.other", ("id",)),
    })}
    assert description.checks == {"t": (_CHECK,)}
    assert description.triggers == {"t": frozenset({
        _TRIGGER, TriggerSpec("t_foreign", 34, "public.t_reject"),
    })}
    assert all(p == {"schema": "s", "tables": ["t"]} for p in conn.params)


def test_catalog_queries_are_restricted_to_one_schema_and_parameterized():
    for query in (migrations._COLUMNS_QUERY, migrations._INDEXES_QUERY,
                  migrations._FOREIGN_KEYS_QUERY, migrations._CHECKS_QUERY,
                  migrations._TRIGGERS_QUERY):
        assert "%(schema)s" in query and "%(tables)s" in query
    assert "NOT tg.tgisinternal" in migrations._TRIGGERS_QUERY
    assert "c.contype = 'c'" in migrations._CHECKS_QUERY  # not PostgreSQL 18 NOT NULL rows


# --- apply_migrations with a fake connection ---------------------------------


class FakeTransaction:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append("begin")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.events.append("rollback" if exc_type else "commit")
        return False


CALLER_SEARCH_PATH = '"$user", public'


class FakeConnection:
    """Records statements; answers the runner's own queries with scripted data."""

    def __init__(self, applied_rows=(), fail_on=None, isolation="read committed",
                 schema="synthetic_schema"):
        self.events: list[str] = []
        self.statements: list[tuple[str, object]] = []
        self.applied_rows = list(applied_rows)
        self.fail_on = fail_on
        self.isolation = isolation
        self.schema = schema

    def transaction(self):
        return FakeTransaction(self.events)

    def execute(self, query, params=None):
        self.events.append("execute")
        self.statements.append((query, params))
        if self.fail_on is not None and self.fail_on in query:
            raise psycopg.errors.SyntaxError("synthetic failure")
        cursor = mock.MagicMock()
        cursor.fetchall.return_value = []
        if query.strip() == "SELECT current_schema()":
            cursor.fetchone.return_value = (self.schema,)
        elif "current_setting('transaction_isolation')" in query:
            cursor.fetchone.return_value = (self.isolation,)
        elif "current_setting('search_path')" in query:
            cursor.fetchone.return_value = (CALLER_SEARCH_PATH,)
        elif "FROM schema_migrations" in query:
            cursor.fetchall.return_value = self.applied_rows
        return cursor

    def queries(self) -> list[str]:
        return [query for query, _params in self.statements]

    def index_of(self, fragment: str) -> int:
        return next(i for i, q in enumerate(self.queries()) if fragment in q)


def recorded(conn: FakeConnection) -> list:
    return [p for q, p in conn.statements if q.startswith("INSERT INTO schema_migrations")]


def test_apply_runs_everything_in_one_transaction_in_order():
    conn = FakeConnection()
    assert migrations.apply_migrations(conn, migrations=KNOWN) == [1, 2, 3]

    assert conn.events[0] == "begin" and conn.events[-1] == "commit"
    assert conn.events.count("begin") == 1
    isolation = conn.index_of("transaction_isolation")
    pin = conn.index_of("quote_ident(%s) || ', pg_temp'")
    lock = conn.index_of("pg_advisory_xact_lock")
    create = conn.index_of("CREATE TABLE IF NOT EXISTS schema_migrations")
    assert isolation < pin < lock < create
    executed_scripts = [q for q in conn.queries() if q in {m.sql for m in KNOWN}]
    assert executed_scripts == [m.sql for m in KNOWN]
    assert recorded(conn) == [(m.version, m.name, m.checksum) for m in KNOWN]


def test_apply_pins_search_path_to_target_schema_and_restores_it():
    conn = FakeConnection(schema="Target Schema")
    migrations.apply_migrations(conn, migrations=KNOWN)

    pin = conn.statements[conn.index_of("quote_ident(%s)")]
    assert pin[1] == ("Target Schema",)  # quoted by PostgreSQL, never interpolated
    lock = conn.statements[conn.index_of("pg_advisory_xact_lock")]
    assert lock[1][1] == "Target Schema"
    last_query, last_params = conn.statements[-1]
    assert "set_config('search_path', %s, true)" in last_query
    assert last_params == (CALLER_SEARCH_PATH,)


@pytest.mark.parametrize("isolation", ["repeatable read", "serializable"])
def test_apply_refuses_isolation_above_read_committed(isolation):
    conn = FakeConnection(isolation=isolation)
    with pytest.raises(MigrationError, match="READ COMMITTED"):
        migrations.apply_migrations(conn, migrations=KNOWN)
    assert conn.events[-1] == "rollback"
    assert recorded(conn) == []


def test_apply_executes_only_pending_migrations():
    conn = FakeConnection(applied_rows=[(1, "initial", KNOWN[0].checksum)])
    assert migrations.apply_migrations(conn, migrations=KNOWN) == [2, 3]
    assert KNOWN[0].sql not in conn.queries()


def test_apply_up_to_date_database_executes_no_migration():
    rows = [(m.version, m.name, m.checksum) for m in KNOWN]
    conn = FakeConnection(applied_rows=rows)
    assert migrations.apply_migrations(conn, migrations=KNOWN) == []
    assert not any(q in {m.sql for m in KNOWN} for q in conn.queries())


def test_apply_rolls_back_and_stops_at_first_failure():
    conn = FakeConnection(fail_on="CREATE TABLE b")
    with pytest.raises(psycopg.errors.SyntaxError):
        migrations.apply_migrations(conn, migrations=KNOWN)
    assert conn.events[-1] == "rollback"
    assert KNOWN[2].sql not in conn.queries()
    assert recorded(conn) == [(1, "initial", KNOWN[0].checksum)]  # discarded by the rollback


def test_apply_rejects_inconsistent_recorded_state_inside_the_transaction():
    conn = FakeConnection(applied_rows=[(1, "initial", "0" * 64)])
    with pytest.raises(MigrationError):
        migrations.apply_migrations(conn, migrations=KNOWN)
    assert conn.events[-1] == "rollback"
    assert not any(q in {m.sql for m in KNOWN} for q in conn.queries())


def test_apply_invalid_sequence_fails_before_touching_the_database():
    conn = FakeConnection()
    with pytest.raises(MigrationError):
        migrations.apply_migrations(conn, migrations=[KNOWN[1]])
    assert conn.events == []


def test_apply_verifies_schema_and_rolls_back_on_mismatch():
    mismatched = SchemaDescription(columns={"a": {"id": ("text", True)}})
    conn = FakeConnection()
    with mock.patch.object(migrations, "read_schema", return_value=mismatched):
        with pytest.raises(SchemaMismatchError, match="a.id"):
            migrations.apply_migrations(conn, migrations=KNOWN[:1], expected_schema=EXPECTED_A)
    assert conn.events[-1] == "rollback"


EXPECTED_A = SchemaDescription(columns={"a": {"id": ("integer", False)}})


def test_apply_with_matching_schema_commits():
    conn = FakeConnection()
    with mock.patch.object(migrations, "read_schema", return_value=EXPECTED_A) as read:
        assert migrations.apply_migrations(
            conn, migrations=KNOWN[:1], expected_schema=EXPECTED_A
        ) == [1]
    read.assert_called_once_with(conn, "synthetic_schema", ["a"])
    assert conn.events[-1] == "commit"


def test_apply_default_uses_packaged_migrations_and_expected_schema():
    loaded = migrations.load_migrations()
    with mock.patch.object(migrations, "verify_schema") as verify:
        conn = FakeConnection()
        assert migrations.apply_migrations(conn) == [m.version for m in loaded]
    verify.assert_called_once_with(conn, migrations.EXPECTED_SCHEMA)


def test_apply_with_custom_migrations_skips_verification_unless_requested():
    with mock.patch.object(migrations, "verify_schema") as verify:
        migrations.apply_migrations(FakeConnection(), migrations=KNOWN)
    verify.assert_not_called()


def test_apply_without_current_schema_fails():
    conn = FakeConnection(schema=None)
    with pytest.raises(MigrationError, match="current schema"):
        migrations.apply_migrations(conn, migrations=KNOWN)
    assert conn.events[-1] == "rollback"


def test_db_connect_does_not_apply_migrations(monkeypatch):
    monkeypatch.setenv(db.DATABASE_URL_ENV_VAR, "postgresql://u@db.example.invalid/x")
    with mock.patch.object(db.psycopg, "connect", autospec=True) as connect, \
            mock.patch.object(migrations, "apply_migrations") as apply:
        db.connect()
    apply.assert_not_called()
    connect.return_value.execute.assert_not_called()
