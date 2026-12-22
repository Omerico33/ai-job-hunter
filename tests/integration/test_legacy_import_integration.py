"""PostgreSQL integration tests for the legacy exclusion import.

Skipped unless RUN_DB_INTEGRATION=1. All data is synthetic.
"""

from __future__ import annotations

import datetime as dt
import os

import psycopg
import pytest

from job_hunter import company_repository as repo
from job_hunter import db, exclusion_service
from job_hunter import import_legacy_exclusions as cli
from job_hunter import legacy_import_service as service
from job_hunter.company_repository import (
    ExclusionOperation,
    ExclusionSnapshot,
    ExclusionSource,
)
from job_hunter.legacy_import_service import (
    ConflictKind,
    ImportConflictError,
    LegacyImportError,
    StalePlanError,
    apply_import,
    plan_import,
)
from job_hunter.legacy_importer import prepare_legacy_exclusions

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

START = dt.date(2030, 1, 1)
END = dt.date(2030, 1, 11)
TABLES = ("companies", "company_aliases", "company_exclusions", "company_exclusion_history")


def prepare(*names):
    return prepare_legacy_exclusions(list(names), START, END, 4)


def run_import(conn, *names):
    plan = plan_import(conn, prepare(*names))
    apply_import(conn, plan)
    return plan


def contents(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES}


def sequences(conn):
    return conn.execute(
        "SELECT sequencename, last_value FROM pg_sequences "
        "WHERE schemaname = current_schema() ORDER BY 1"
    ).fetchall()


def company_id(conn, normalized_name):
    [company] = repo.find_companies_by_normalized_name(conn, normalized_name)
    return company.company_id


def test_import_persists_estimated_exclusions_and_history(db_conn):
    existing = repo.insert_company(db_conn, "Nimbus Labs", "nimbus labs")
    repo.insert_company_alias(db_conn, existing, "Nimbus", "nimbus")

    plan = run_import(db_conn, "Acme Ltd.", "Nimbus", "Zeta")

    assert (plan.new_companies, plan.new_exclusions) == (2, 3)
    for name, day in (("acme", 1), ("nimbus", 6), ("zeta", 11)):
        cid = company_id(db_conn, name)
        expected = ExclusionSnapshot(
            dt.date(2030, 1, day), dt.date(2030, 5, day), True, None)
        assert repo.get_company_exclusion(db_conn, cid).snapshot() == expected
        [event] = repo.get_exclusion_history(db_conn, cid)
        assert (event.operation, event.source, event.previous, event.resulting) == (
            ExclusionOperation.CREATE, ExclusionSource.LEGACY_IMPORT, None, expected)
    assert company_id(db_conn, "nimbus") == existing
    assert len(contents(db_conn)["companies"]) == 3


def test_repeated_import_changes_nothing_even_after_edit_and_cancel(db_conn):
    names = ("Acme", "Nimbus", "Zeta")
    run_import(db_conn, *names)
    exclusion_service.edit_exclusion(
        db_conn, company_id(db_conn, "acme"), excluded_at=START, excluded_until=None,
        excluded_at_is_estimated=False, reason="edited", source=ExclusionSource.MANUAL)
    exclusion_service.cancel_exclusion(
        db_conn, company_id(db_conn, "nimbus"), as_of=dt.date(2030, 2, 1),
        source=ExclusionSource.MANUAL)
    before = contents(db_conn), sequences(db_conn)

    plan = run_import(db_conn, *names)

    assert plan.previously_imported == 3
    assert (contents(db_conn), sequences(db_conn)) == before


def test_dry_run_writes_nothing_and_keeps_sequences(db_conn):
    repo.insert_company(db_conn, "Acme", "acme")
    before = contents(db_conn), sequences(db_conn)

    plan = plan_import(db_conn, prepare("Acme", "Nimbus", "Zeta", "ZETA"))

    assert (plan.new_exclusions, plan.conflicting_entries) == (2, 2)
    assert (contents(db_conn), sequences(db_conn)) == before
    repo.insert_company(db_conn, "Beta", "beta")  # the connection is writable again


def test_dry_run_transaction_rejects_writes(db_conn, monkeypatch):
    before = contents(db_conn), sequences(db_conn)
    monkeypatch.setattr(
        service, "_build_plan", lambda conn, _: repo.insert_company(conn, "Acme", "acme"))
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        plan_import(db_conn, prepare("Acme"))
    assert (contents(db_conn), sequences(db_conn)) == before


def test_conflicts_block_the_whole_import(db_conn):
    for name in ("Acme Ltd.", "Acme Inc."):
        repo.insert_company(db_conn, name, "acme")
    excluded = repo.insert_company(db_conn, "Nimbus", "nimbus")
    exclusion_service.create_exclusion(
        db_conn, excluded, excluded_at=START, excluded_until=None,
        excluded_at_is_estimated=False, source=ExclusionSource.APPLY_FEEDBACK)
    before = contents(db_conn), sequences(db_conn)

    plan = plan_import(db_conn, prepare("Beta", "Acme", "Nimbus", "Zeta", "Zeta Ltd."))
    with pytest.raises(ImportConflictError):
        apply_import(db_conn, plan)

    assert [[c.kind for c in entry.conflicts] for entry in plan.entries] == [
        [], [ConflictKind.AMBIGUOUS_COMPANY], [ConflictKind.EXISTING_EXCLUSION],
        [ConflictKind.DUPLICATE_NAME], [ConflictKind.DUPLICATE_NAME]]
    assert (contents(db_conn), sequences(db_conn)) == before


def test_stale_plan_is_rejected_before_writing(db_conn):
    plan = plan_import(db_conn, prepare("Beta", "Acme"))
    repo.insert_company(db_conn, "Acme", "acme")
    before = contents(db_conn), sequences(db_conn)
    with pytest.raises(StalePlanError):
        apply_import(db_conn, plan)
    assert (contents(db_conn), sequences(db_conn)) == before


def test_database_error_in_the_middle_rolls_back_everything(db_conn):
    plan = plan_import(db_conn, prepare("Acme", "Nimbus", "Zeta"))
    db_conn.execute("ALTER TABLE companies ADD CHECK (normalized_name <> 'zeta')")
    before = contents(db_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        apply_import(db_conn, plan)
    assert contents(db_conn) == before


def test_repeatable_read_is_rejected(committed_schema):
    conn = committed_schema()
    plan = plan_import(conn, prepare("Acme"))
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with pytest.raises(LegacyImportError):
        apply_import(conn, plan)
    assert contents(conn)["companies"] == []


# --- concurrency (committed schema, several connections) ---------------------


@pytest.mark.parametrize("first_writer", ["import", "company"])
def test_concurrent_identity_change_makes_the_plan_stale(
    committed_schema, background, wait_until_blocked, server_pid, first_writer
):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)
    plan = plan_import(second, prepare("Acme", "Nimbus"))

    with first.transaction():
        if first_writer == "import":
            apply_import(first, plan)
        else:
            repo.insert_company(first, "Nimbus", "nimbus")
        call = background(lambda: apply_import(second, plan))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)

    assert isinstance(call.outcome(), StalePlanError)
    stored = contents(observer)
    assert len(stored["companies"]) == (2 if first_writer == "import" else 1)
    assert len(stored["company_exclusion_history"]) == (2 if first_writer == "import" else 0)


def test_concurrent_exclusion_rolls_back_the_import(
    committed_schema, background, wait_until_blocked, server_pid
):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)
    nimbus = repo.insert_company(observer, "Nimbus", "nimbus")
    plan = plan_import(second, prepare("Acme", "Nimbus"))

    with first.transaction():
        exclusion_service.create_exclusion(
            first, nimbus, excluded_at=START, excluded_until=None,
            excluded_at_is_estimated=False, source=ExclusionSource.APPLY_FEEDBACK)
        call = background(lambda: apply_import(second, plan))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)

    assert isinstance(call.outcome(), StalePlanError)
    assert [row[0] for row in contents(observer)["companies"]] == [nimbus]
    assert repo.get_company_exclusion(observer, nimbus).excluded_until is None


# --- command line ------------------------------------------------------------


def test_cli_dry_run_then_apply_then_repeat(committed_schema, monkeypatch, tmp_path, capsys):
    observer = committed_schema()

    def connect():
        conn = committed_schema()
        conn.autocommit = False  # as returned by db.connect()
        return conn

    monkeypatch.setattr(db, "connect", connect)
    source = tmp_path / "synthetic.txt"
    source.write_text("Acme\nNimbus\n", encoding="utf-8")
    arguments = [str(source), "--start-date", "2030-01-01", "--end-date", "2030-01-11"]
    empty = contents(observer), sequences(observer)

    assert cli.main(arguments) == 0
    assert (contents(observer), sequences(observer)) == empty

    assert cli.main([*arguments, "--apply"]) == 0
    imported = contents(observer), sequences(observer)
    assert len(imported[0]["company_exclusions"]) == 2

    capsys.readouterr()
    assert cli.main([*arguments, "--apply"]) == 0
    assert "Previously imported:  2" in capsys.readouterr().out
    assert (contents(observer), sequences(observer)) == imported
