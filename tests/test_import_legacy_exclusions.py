"""Unit tests for the legacy import command line (no database, synthetic data)."""

from __future__ import annotations

from datetime import date
from unittest import mock

import psycopg
import pytest

from job_hunter import db
from job_hunter import import_legacy_exclusions as cli
from job_hunter.legacy_import_service import (
    ConflictKind,
    EntryStatus,
    ImportConflict,
    ImportPlan,
    PlannedEntry,
    StalePlanError,
)

DATES = ["--start-date", "2030-01-01", "--end-date", "2030-01-11"]


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "synthetic.txt"
    path.write_text("Acme\nNimbus\n", encoding="utf-8")
    return path


@pytest.fixture
def service(monkeypatch):
    """Replace the database: every entry is new; writing only records the call."""
    fake = mock.Mock()
    fake.plan_import.side_effect = lambda conn, exclusions: ImportPlan(tuple(
        PlannedEntry(i, e, EntryStatus.NEW_COMPANY) for i, e in enumerate(exclusions, 1)))
    monkeypatch.setattr(cli.legacy_import_service, "plan_import", fake.plan_import)
    monkeypatch.setattr(cli.legacy_import_service, "apply_import", fake.apply_import)
    fake.connect.return_value = mock.MagicMock()
    fake.connect.return_value.__exit__.return_value = False
    monkeypatch.setattr(db, "connect", fake.connect)
    return fake


def conflicting_plan(conn, exclusions):
    conflict = ImportConflict(ConflictKind.DUPLICATE_NAME, (1, 2), (7,))
    return ImportPlan(tuple(
        PlannedEntry(i, e, EntryStatus.CONFLICT, 7, (conflict,))
        for i, e in enumerate(exclusions, 1)))


def test_dry_run_is_the_default(source, service, capsys):
    assert cli.main([str(source), *DATES]) == 0

    service.apply_import.assert_not_called()
    exclusions = service.plan_import.call_args.args[1]
    assert [(e.excluded_at, e.excluded_until) for e in exclusions] == [
        (date(2030, 1, 1), date(2030, 5, 1)), (date(2030, 1, 11), date(2030, 5, 11))]
    out = capsys.readouterr().out
    assert "Mode: dry run" in out and "Nothing was written" in out
    assert "New companies:        2" in out and "New exclusions:       2" in out


def test_apply_writes_the_reported_plan(source, service, capsys):
    assert cli.main([str(source), *DATES, "--exclusion-months", "6", "--apply"]) == 0

    plan = service.apply_import.call_args.args[1]
    assert plan.entries[0].exclusion.excluded_until == date(2030, 7, 1)
    assert "Import committed." in capsys.readouterr().out


@pytest.mark.parametrize("flags", [[], ["--apply"]])
def test_conflicts_fail_without_writing_and_hide_names(source, service, capsys, flags):
    service.plan_import.side_effect = conflicting_plan

    assert cli.main([str(source), *DATES, *flags]) == 1

    service.apply_import.assert_not_called()
    output = capsys.readouterr()
    assert output.out.count("same normalized name in entries 1, 2; company_id 7") == 1
    assert "Acme" not in output.out + output.err


def test_show_names_includes_names_in_conflicts(source, service, capsys):
    service.plan_import.side_effect = conflicting_plan
    cli.main([str(source), *DATES, "--show-names"])
    assert "'Acme', 'Nimbus'" in capsys.readouterr().out


@pytest.mark.parametrize("error, text", [
    (StalePlanError("The database changed."), "The database changed. Nothing was written."),
    (psycopg.errors.UndefinedTable("Acme"), "not migrated"),
    (psycopg.OperationalError("host=secret Acme"), "database error (OperationalError)"),
])
def test_failed_apply_is_reported_without_private_details(source, service, capsys, error, text):
    service.apply_import.side_effect = error

    assert cli.main([str(source), *DATES, "--apply"]) == 1

    output = capsys.readouterr()
    assert text in output.err
    assert "committed" not in output.out
    assert "secret" not in output.err and "Acme" not in output.err


@pytest.mark.parametrize("arguments", [
    ["--start-date", "2030-01-11", "--end-date", "2030-01-01"],
    [*DATES, "--exclusion-months", "-1"],
    ["--start-date", "9999-12-01", "--end-date", "9999-12-31"],
])
def test_invalid_values_never_reach_the_database(source, service, arguments):
    assert cli.main([str(source), *arguments]) == 2
    service.connect.assert_not_called()


@pytest.mark.parametrize("arguments", [[], ["--start-date", "2030-01-01"],
                                       ["--start-date", "01/01/2030", "--end-date", "2030-01-11"]])
def test_dates_are_required_and_must_be_iso(source, service, arguments):
    with pytest.raises(SystemExit) as error:
        cli.main([str(source), *arguments])
    assert error.value.code == 2


def test_unreadable_files(tmp_path, service):
    assert cli.main([str(tmp_path / "missing.txt"), *DATES]) == 2
    invalid = tmp_path / "invalid.txt"
    invalid.write_bytes(b"Acme \xff\n")
    assert cli.main([str(invalid), *DATES]) == 2
    service.connect.assert_not_called()


def test_missing_database_url(source, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main([str(source), *DATES]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err
