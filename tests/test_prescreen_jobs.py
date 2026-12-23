"""Unit tests for the pre-screening command line (no database)."""

from __future__ import annotations

from datetime import date
from unittest import mock

import psycopg
import pytest

from job_hunter import db, job_screening
from job_hunter import prescreen_jobs as cli
from job_hunter.company_matching import CompanyDirectory
from job_hunter.job_repository import ScreeningJob
from job_hunter.role_screening import DEFAULT_ROLE_POLICY

TODAY = date(2030, 1, 15)


@pytest.fixture
def screen(monkeypatch):
    jobs = [
        ScreeningJob(1, "Hidden Developer", "Hidden Acme"),
        ScreeningJob(2, "Accountant", "Hidden Acme"),
        ScreeningJob(3, "Hidden Developer", "Hidden Other"),
    ]
    report = job_screening.screen_jobs(
        jobs, CompanyDirectory([("hidden acme", 1)]), {1}, as_of=TODAY)
    fake = mock.Mock(return_value=report)
    monkeypatch.setattr(job_screening, "screen_active_jobs", fake)
    connection = mock.MagicMock()
    connection.__exit__.return_value = False
    fake.connect = mock.Mock(return_value=connection)
    monkeypatch.setattr(db, "connect", fake.connect)
    return fake


def run(*argv):
    return cli.main(argv, today=lambda: TODAY)


def test_report_contains_only_counts(screen, capsys):
    assert run() == 0
    assert screen.call_args.args[1] == "linsrael"
    assert screen.call_args.kwargs == {"as_of": TODAY, "role_policy": DEFAULT_ROLE_POLICY}
    output = capsys.readouterr()
    lines = [" ".join(line.split()) for line in output.out.splitlines()]
    for line in (
        "Active jobs examined: 3",
        "Filtered by active company exclusions: 2",
        "Clearly out-of-scope roles: 1 (1 non-development, 0 managerial)",
        "Counted in both lines above: 1",
        "Filtered in total: 2",
        "Retained for further examination: 1",
        "Unique name match (provisional) 2 0",
        "Unresolved: unknown company 1 1",
        "Unresolved in total 1 1",
    ):
        assert line in lines
    assert "Execution time: " in output.out
    assert "hidden" not in (output.out + output.err).casefold()


def test_role_policy_file_and_source(screen, tmp_path):
    path = tmp_path / "policy.json"
    path.write_text('{"managerial_phrases": ["group manager"]}', encoding="utf-8")
    assert run("--source", "other", "--role-policy", str(path)) == 0
    assert screen.call_args.args[1] == "other"
    assert screen.call_args.kwargs["role_policy"].managerial_phrases == ("group manager",)


@pytest.mark.parametrize("text", ['{"unknown": []}', '{"managerial_phrases": [""]}', "secret"])
def test_invalid_role_policy(screen, tmp_path, capsys, text):
    path = tmp_path / "policy.json"
    path.write_text(text, encoding="utf-8")
    assert run("--role-policy", str(path)) == 2
    screen.connect.assert_not_called()
    err = capsys.readouterr().err
    assert "invalid role policy" in err and "secret" not in err


def test_missing_role_policy(screen, tmp_path):
    assert run("--role-policy", str(tmp_path / "missing.json")) == 2
    screen.connect.assert_not_called()


# The date comes from the operational clock only, as for all exclusion commands.
@pytest.mark.parametrize("options", [["--source", "Bad Name"], ["--as-of", "2030-01-01"]])
def test_invalid_options(screen, options):
    with pytest.raises(SystemExit) as caught:
        run(*options)
    assert caught.value.code == 2


@pytest.mark.parametrize("error, code, text", [
    (job_screening.NoActiveDatasetError("No active dataset."), 1, "No active dataset."),
    (psycopg.errors.UndefinedTable("secret"), 1, "not migrated"),
    (psycopg.OperationalError("secret"), 1, "OperationalError"),
    (db.DatabaseConfigurationError("DATABASE_URL is not set."), 2, "DATABASE_URL"),
])
def test_failures_are_reported_without_details(screen, capsys, error, code, text):
    screen.side_effect = error
    assert run() == code
    output = capsys.readouterr()
    assert text in output.err and "secret" not in output.err
    assert output.out == ""
