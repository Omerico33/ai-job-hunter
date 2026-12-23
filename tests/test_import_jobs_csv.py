"""Unit tests for the CSV import service arguments and command line (no database)."""

from __future__ import annotations

from datetime import datetime
from unittest import mock

import psycopg
import pytest
from job_csv_data import csv_bytes, row

from job_hunter import csv_import_service, db
from job_hunter import import_jobs_csv as cli
from job_hunter.csv_import_service import CsvImportError, ImportSummary
from job_hunter.job_csv import parse_jobs_csv


@pytest.fixture
def source_file(tmp_path):
    path = tmp_path / "synthetic.csv"
    path.write_bytes(csv_bytes([row(1), row(2, company_name="Hidden A"),
                                row(2, company_name="Hidden B")]))
    return path


@pytest.fixture
def service(monkeypatch):
    fake = mock.Mock()
    fake.plan_import.return_value = ImportSummary(new_jobs=2)
    fake.apply_import.return_value = ImportSummary(new_jobs=2)
    monkeypatch.setattr(csv_import_service, "plan_import", fake.plan_import)
    monkeypatch.setattr(csv_import_service, "apply_import", fake.apply_import)
    fake.connect.return_value = mock.MagicMock()
    fake.connect.return_value.__exit__.return_value = False
    fake.transaction = fake.connect.return_value.__enter__.return_value.transaction.return_value
    fake.transaction.__exit__.return_value = False
    monkeypatch.setattr(db, "connect", fake.connect)
    return fake


def test_dry_run_is_the_default(source_file, service, capsys):
    assert cli.main([str(source_file)]) == 0
    service.apply_import.assert_not_called()
    assert service.plan_import.call_args.args[2] == "linsrael"
    out = capsys.readouterr().out
    assert "Mode: dry run" in out and "Nothing was written" in out
    assert "New jobs:                2" in out


def test_apply_with_source(source_file, service, capsys):
    assert cli.main([str(source_file), "--source", "other", "--apply"]) == 0
    service.plan_import.assert_not_called()
    assert service.apply_import.call_args.args[2] == "other"
    assert "Import committed." in capsys.readouterr().out


def test_already_active_file(source_file, service, capsys):
    service.apply_import.return_value = ImportSummary(already_active=True)
    assert cli.main([str(source_file), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "already the active dataset" in out and "Import committed" not in out


def test_conflicts_are_reported_by_row_without_contents(source_file, service, capsys):
    cli.main([str(source_file)])
    output = capsys.readouterr()
    assert "1 (1 name different employers)" in output.out
    assert "rows 2, 3 differ in company_name" in output.out
    for text in ("Hidden", "Synthetic", "linkedin.com"):
        assert text not in output.out + output.err


def test_invalid_file_never_reaches_the_database(tmp_path, service, capsys):
    path = tmp_path / "bad.csv"
    path.write_bytes(csv_bytes([row(n, job_url="private-value") for n in range(5)]))
    assert cli.main([str(path), "--apply", "--max-listed", "2"]) == 2
    service.connect.assert_not_called()
    err = capsys.readouterr().err
    assert "Validation problems: 5" in err
    assert "row 2, column job_url: the value is not an http(s) URL" in err
    assert "row 3" not in err and "... and 3 more" in err
    assert "private-value" not in err


@pytest.mark.parametrize("options", [[], ["--apply"]])
@pytest.mark.parametrize("data", [b"", csv_bytes([]), csv_bytes([]) + b"\r\n\r\n"],
                         ids=["empty", "header-only", "header-and-blank-lines"])
def test_file_without_jobs_is_refused_in_both_modes(tmp_path, service, capsys, data, options):
    path = tmp_path / "empty.csv"
    path.write_bytes(data)
    assert cli.main([str(path), *options]) == 2
    service.connect.assert_not_called()
    assert "the file contains no jobs" in capsys.readouterr().err


def test_missing_file(tmp_path, service):
    assert cli.main([str(tmp_path / "missing.csv")]) == 2
    service.connect.assert_not_called()


@pytest.mark.parametrize("options", [["--source", "Bad Name"], ["--max-listed", "-1"]])
def test_invalid_options(source_file, service, options):
    with pytest.raises(SystemExit) as caught:
        cli.main([str(source_file), *options])
    assert caught.value.code == 2


@pytest.mark.parametrize("error, code, text", [
    (CsvImportError("Refused."), 1, "Refused."),
    (psycopg.errors.UndefinedTable("secret"), 1, "not migrated"),
    (psycopg.OperationalError("secret"), 1, "OperationalError"),
    (db.DatabaseConfigurationError("DATABASE_URL is not set."), 2, "DATABASE_URL"),
])
def test_failures_are_reported_without_details(source_file, service, capsys, error, code, text):
    service.apply_import.side_effect = error
    assert cli.main([str(source_file), "--apply"]) == code
    output = capsys.readouterr()
    assert text in output.err and "secret" not in output.err
    assert "Import committed" not in output.out


@pytest.mark.parametrize("commit", ["transaction", "connection"])
def test_failed_commit_has_an_unknown_outcome(source_file, service, capsys, commit):
    block = service.transaction if commit == "transaction" else service.connect.return_value
    block.__exit__.side_effect = psycopg.OperationalError("secret")
    assert cli.main([str(source_file), "--apply"]) == 1
    output = capsys.readouterr()
    assert "New jobs" not in output.out and "Import committed" not in output.out
    assert "unknown whether the import was saved" in output.err
    assert "nothing was written" not in output.err and "secret" not in output.err


def test_failure_before_the_commit_wrote_nothing(source_file, service, capsys):
    service.apply_import.side_effect = psycopg.OperationalError("secret")
    assert cli.main([str(source_file), "--apply"]) == 1
    err = capsys.readouterr().err
    assert "nothing was written" in err and "unknown" not in err


@pytest.mark.parametrize("options", [[], ["--apply"]])
def test_lost_connection_without_changes_is_not_an_unknown_outcome(
    source_file, service, capsys, options
):
    service.apply_import.return_value = ImportSummary(already_active=True)
    service.connect.return_value.__exit__.side_effect = psycopg.OperationalError("secret")
    assert cli.main([str(source_file), *options]) == 1
    err = capsys.readouterr().err
    assert "nothing was written" in err and "unknown" not in err


def test_service_rejects_bad_arguments_before_using_the_connection():
    dataset = parse_jobs_csv(csv_bytes([row(1)]))
    conn = mock.Mock()
    with pytest.raises(ValueError, match="source"):
        csv_import_service.plan_import(conn, dataset, "Bad Name")
    with pytest.raises(ValueError, match="time zone"):
        csv_import_service.apply_import(conn, dataset, imported_at=datetime(2030, 1, 1))
    assert conn.mock_calls == []
