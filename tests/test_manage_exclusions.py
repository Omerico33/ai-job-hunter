"""Unit tests for the exclusion command line (no database, synthetic data)."""

from __future__ import annotations

import io
import sys
from datetime import date
from unittest import mock

import psycopg
import pytest

from job_hunter import config, db
from job_hunter import manage_exclusions as cli
from job_hunter.company_repository import Company, CompanyAlias, CompanyExclusion
from job_hunter.exclusion_service import ActiveExclusionError, ExclusionChange
from job_hunter.manual_exclusion_service import (
    AliasChange,
    AmbiguousCompanyError,
    CompanyDetails,
    CompanyRef,
    ExclusionEnd,
    ManualChange,
)

TODAY = date(2030, 1, 15)
COMPANY = Company(7, "Acme", "acme")
RECORD = CompanyExclusion(7, TODAY, date(2030, 5, 15), False, None)
ACME = CompanyRef(name="Acme")


@pytest.fixture
def service(monkeypatch):
    monkeypatch.delenv(config.EXCLUSION_MONTHS_ENV_VAR, raising=False)
    fake = mock.Mock()
    changed = ManualChange(COMPANY, ExclusionChange(True, RECORD, 1))
    fake.add.return_value = fake.edit.return_value = fake.remove.return_value = changed
    fake.add_alias.return_value = AliasChange(COMPANY, True)
    fake.find.return_value = []
    fake.list_exclusions.return_value = [(COMPANY, RECORD)]
    for name in ("add", "edit", "remove", "add_alias", "find", "list_exclusions"):
        monkeypatch.setattr(cli.service, name, getattr(fake, name))
    fake.connect.return_value = mock.MagicMock()
    fake.connect.return_value.__exit__.return_value = False
    monkeypatch.setattr(db, "connect", fake.connect)
    return fake


def run(*argv):
    return cli.main(argv, today=lambda: TODAY)


def test_add_defaults_and_configured_duration(service, monkeypatch, capsys):
    monkeypatch.setenv(config.EXCLUSION_MONTHS_ENV_VAR, "6")
    assert run("add", "--name", "Acme") == 0
    service.add.assert_called_once_with(
        mock.ANY, ACME, as_of=TODAY, excluded_at=None, end=None,
        default_months=6, reason=None, note=None)
    out = capsys.readouterr().out
    assert "Exclusion added." in out
    assert "[7] Acme" in out and "excluded: 2030-01-15 until 2030-05-15" in out


def test_add_options(service):
    assert run("add", "--company-id", "7", "--applied-on", "2030-01-02", "--until",
               "2030-03-01", "--reason", "r", "--note", "n") == 0
    service.add.assert_called_once_with(
        mock.ANY, CompanyRef(company_id=7), as_of=TODAY, excluded_at=date(2030, 1, 2),
        end=ExclusionEnd(until=date(2030, 3, 1)), default_months=4, reason="r", note="n")


def test_edit_remove_and_alias_options(service):
    assert run("edit", "--name", "Acme", "--indefinite", "--clear-reason") == 0
    service.edit.assert_called_once_with(
        mock.ANY, ACME, as_of=TODAY, excluded_at=None, end=ExclusionEnd(indefinite=True),
        reason=None, clear_reason=True, note=None)
    assert run("remove", "--name", "Acme", "--note", "n") == 0
    service.remove.assert_called_once_with(mock.ANY, ACME, as_of=TODAY, note="n")
    assert run("add-alias", "--name", "Acme", "--alias", "ACM", "--allow-shared") == 0
    service.add_alias.assert_called_once_with(mock.ANY, ACME, "ACM", allow_shared=True)


def test_no_change_is_reported_as_success(service, capsys):
    service.add.return_value = ManualChange(COMPANY, ExclusionChange(False, RECORD, None))
    assert run("add", "--name", "Acme") == 0
    out = capsys.readouterr().out
    assert "nothing was changed" in out and "Exclusion added." not in out


@pytest.mark.parametrize("flags, include", [([], False), (["--include-expired"], True)])
def test_list(service, capsys, flags, include):
    assert run("list", *flags) == 0
    service.list_exclusions.assert_called_once_with(
        mock.ANY, as_of=TODAY, include_inactive=include)
    assert "Total: 1" in capsys.readouterr().out


def test_find(service, capsys):
    assert run("find", "--name", "Acme") == 0
    assert "No matching company." in capsys.readouterr().out
    service.find.return_value = [
        CompanyDetails(COMPANY, (CompanyAlias(1, 7, "ACM", "acm"),), None)]
    assert run("find", "--name", "ACM") == 0
    out = capsys.readouterr().out
    assert "aliases: ACM" in out and "never excluded" in out


@pytest.mark.parametrize("excluded_at, excluded_until, state", [
    (TODAY, None, "excluded: 2030-01-15, indefinite"),
    (date(2029, 9, 15), TODAY, "ended: 2029-09-15 until 2030-01-15"),
    (date(2030, 2, 1), date(2030, 6, 1), "scheduled: 2030-02-01 until 2030-06-01"),
    (date(2030, 2, 1), date(2030, 2, 1), "ended: 2030-02-01 until 2030-02-01"),
])
def test_exclusion_states(excluded_at, excluded_until, state):
    record = CompanyExclusion(7, excluded_at, excluded_until, False, None)
    assert cli._format_exclusion(record, TODAY) == state


def test_ambiguity_lists_the_candidates(service, capsys):
    service.add.side_effect = AmbiguousCompanyError([COMPANY, Company(8, "Acme Inc.", "acme")])
    assert run("add", "--name", "Acme") == 1
    err = capsys.readouterr().err
    assert "company ID" in err and "[7] Acme\n" in err and "[8] Acme Inc." in err


@pytest.mark.parametrize("error, code, text", [
    (ActiveExclusionError("use edit"), 1, "use edit"),
    (ValueError("bad period"), 2, "bad period"),
    (psycopg.errors.UndefinedTable("secret"), 1, "not migrated"),
    (psycopg.OperationalError("host=secret"), 1, "database error (OperationalError)"),
])
def test_errors(service, capsys, error, code, text):
    service.add.side_effect = error
    assert run("add", "--name", "Acme") == code
    err = capsys.readouterr().err
    assert text in err and "secret" not in err


@pytest.mark.parametrize("argv", [
    [],
    ["add"],
    ["add", "--name", "Acme", "--company-id", "7"],
    ["add", "--name", "Acme", "--months", "4", "--indefinite"],
    ["add", "--name", "Acme", "--applied-on", "15/01/2030"],
    ["add", "--name", "Acme", "--as-of", "2030-01-01"],  # the clock is not an option
    ["edit", "--name", "Acme", "--reason", "x", "--clear-reason"],
    ["add-alias", "--name", "Acme"],
])
def test_invalid_command_lines(service, argv):
    with pytest.raises(SystemExit) as error:
        run(*argv)
    assert error.value.code == 2
    service.connect.assert_not_called()


def test_invalid_values_never_reach_the_database(service, monkeypatch):
    assert run("add", "--name", " ") == 2
    assert run("add", "--name", "Acme\u200f") == 2
    monkeypatch.setenv(config.EXCLUSION_MONTHS_ENV_VAR, "0")
    assert run("add", "--name", "Acme") == 2
    service.connect.assert_not_called()
    assert run("remove", "--name", "Acme") == 0  # does not use the setting


@pytest.mark.parametrize("command", [
    ("add", "--name", "Acme"), ("edit", "--name", "Acme", "--months", "4")])
@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("excluded_until, warns", [
    (date(2030, 1, 14), True),
    (TODAY, True),  # eligible again on the end date itself
    (date(2030, 1, 16), False),
    (None, False),
])
def test_warning_about_an_expired_exclusion(
    service, capsys, command, changed, excluded_until, warns
):
    record = CompanyExclusion(7, date(2029, 9, 1), excluded_until, False, None)
    result = ManualChange(COMPANY, ExclusionChange(changed, record, None))
    service.add.return_value = service.edit.return_value = result
    assert run(*command) == 0
    assert ("currently eligible" in capsys.readouterr().err) is warns


def test_removal_does_not_warn(service, capsys):
    record = CompanyExclusion(7, date(2029, 9, 1), TODAY, False, None)
    service.remove.return_value = ManualChange(COMPANY, ExclusionChange(True, record, 1))
    assert run("remove", "--name", "Acme") == 0
    assert capsys.readouterr().err == ""


def test_unencodable_names_do_not_turn_success_into_an_error(service, monkeypatch):
    company = Company(7, "\u05d0\u05d1", "\u05d0\u05d1")
    service.add.return_value = ManualChange(company, ExclusionChange(True, RECORD, 1))
    out, err = (io.TextIOWrapper(io.BytesIO(), encoding="ascii") for _ in range(2))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    assert run("add", "--name", "\u05d0\u05d1") == 0
    service.add.side_effect = AmbiguousCompanyError([company])
    assert run("add", "--name", "\u05d0\u05d1") == 1
    for stream in (out, err):
        stream.flush()
        assert b"[7] \\u05d0\\u05d1" in stream.buffer.getvalue()


def test_operational_clock_is_the_default():
    assert cli.main.__kwdefaults__ == {"today": cli.operational_today}
