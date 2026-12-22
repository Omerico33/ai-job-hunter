"""PostgreSQL integration tests for manual exclusion management.

Skipped unless RUN_DB_INTEGRATION=1. All data is synthetic.
"""

from __future__ import annotations

import datetime as dt
import os

import psycopg
import pytest

from job_hunter import company_repository as repo
from job_hunter import db, exclusion_service
from job_hunter import legacy_import_service
from job_hunter import manage_exclusions as cli
from job_hunter import manual_exclusion_service as service
from job_hunter.company_repository import ExclusionOperation, ExclusionSource
from job_hunter.exclusion_service import ActiveExclusionError, ExclusionError
from job_hunter.legacy_importer import prepare_legacy_exclusions
from job_hunter.manual_exclusion_service import CompanyRef, ExclusionEnd

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

TODAY = dt.date(2030, 1, 15)
ACME = CompanyRef(name="Acme")
TABLES = ("companies", "company_aliases", "company_exclusions", "company_exclusion_history")


def contents(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES}


def events(conn, company_id):
    return [(e.operation, e.source) for e in repo.get_exclusion_history(conn, company_id)]


def test_lifecycle_keeps_a_linked_manual_history(db_conn):
    added = service.add(db_conn, CompanyRef(name="Acme Ltd."), as_of=TODAY, note="first")
    cid = added.company.company_id
    assert added.company_created
    assert repo.get_company(db_conn, cid) == added.company
    assert repo.get_company_exclusion(db_conn, cid) == added.change.exclusion

    before = contents(db_conn)
    assert not service.add(db_conn, ACME, as_of=dt.date(2030, 2, 1)).change.changed
    with pytest.raises(ActiveExclusionError):
        service.add(db_conn, ACME, as_of=TODAY, end=ExclusionEnd(indefinite=True))
    assert contents(db_conn) == before

    service.edit(db_conn, ACME, as_of=TODAY, end=ExclusionEnd(indefinite=True))
    service.remove(db_conn, ACME, as_of=dt.date(2030, 2, 1))
    service.add(db_conn, ACME, as_of=dt.date(2030, 2, 1))

    history = repo.get_exclusion_history(db_conn, cid)
    assert [e.operation for e in history] == [
        ExclusionOperation.CREATE, ExclusionOperation.EDIT,
        ExclusionOperation.CANCEL, ExclusionOperation.REEXCLUDE]
    assert {e.source for e in history} == {ExclusionSource.MANUAL}
    assert history[0].event_reason == "first"
    for earlier, later in zip(history, history[1:]):
        assert later.previous == earlier.resulting
    assert history[-1].resulting == repo.get_company_exclusion(db_conn, cid).snapshot()


def test_failed_history_write_also_discards_the_new_company(db_conn):
    db_conn.execute(
        "ALTER TABLE company_exclusion_history ADD CHECK (event_reason <> 'fail')")
    before = contents(db_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        service.add(db_conn, ACME, as_of=TODAY, note="fail")
    assert contents(db_conn) == before


def test_invisible_characters_write_nothing(db_conn):
    service.add(db_conn, ACME, as_of=TODAY)
    before = contents(db_conn)
    with pytest.raises(ValueError):
        service.add(db_conn, CompanyRef(name="Acme\u200f"), as_of=TODAY)
    with pytest.raises(ValueError):
        service.add_alias(db_conn, ACME, "Acme Labs\u200f")
    assert contents(db_conn) == before


def test_ambiguous_name_writes_nothing_and_id_selects(db_conn):
    first = repo.insert_company(db_conn, "Acme Ltd.", "acme")
    second = repo.insert_company(db_conn, "Nimbus", "nimbus")
    repo.insert_company_alias(db_conn, second, "Acme", "acme")
    before = contents(db_conn)
    with pytest.raises(service.AmbiguousCompanyError) as error:
        service.add(db_conn, ACME, as_of=TODAY)
    assert [c.company_id for c in error.value.companies] == [first, second]
    assert contents(db_conn) == before

    service.add(db_conn, CompanyRef(company_id=second), as_of=TODAY)
    assert events(db_conn, first) == []
    assert events(db_conn, second) == [(ExclusionOperation.CREATE, ExclusionSource.MANUAL)]


def test_alias_is_found_and_prevents_a_duplicate_company(db_conn):
    cid = service.add(db_conn, ACME, as_of=TODAY).company.company_id
    assert service.add_alias(db_conn, ACME, "Acme Labs").added
    assert not service.add_alias(db_conn, ACME, "ACME LABS Ltd.").added

    result = service.add(db_conn, CompanyRef(name="acme labs"), as_of=TODAY)
    assert (result.company.company_id, result.change.changed) == (cid, False)
    [details] = service.find(db_conn, CompanyRef(name="Acme Labs"))
    assert [a.alias for a in details.aliases] == ["Acme Labs"]
    assert details.exclusion == result.change.exclusion
    assert service.find(db_conn, CompanyRef(name="Unknown")) == []


def test_list_agrees_with_eligibility(db_conn):
    def company(name, start, end):
        cid = repo.insert_company(db_conn, name, name.casefold())
        repo.insert_company_exclusion(db_conn, cid, start, end, excluded_at_is_estimated=False)

    day = dt.timedelta(days=1)
    company("Zeta", TODAY, TODAY + day)
    company("Beta", TODAY - day, None)
    company("Expired", TODAY - day, TODAY)
    company("Future", TODAY + day, None)
    company("Cancelled", TODAY, TODAY)
    repo.insert_company(db_conn, "Never", "never")

    active = service.list_exclusions(db_conn, as_of=TODAY)
    everything = service.list_exclusions(db_conn, as_of=TODAY, include_inactive=True)

    assert [c.name for c, _ in active] == ["Beta", "Zeta"]
    assert [c.name for c, _ in everything] == ["Beta", "Cancelled", "Expired", "Future", "Zeta"]
    for listed, exclusion in everything:
        assert exclusion == repo.get_company_exclusion(db_conn, listed.company_id)
        eligible = exclusion_service.is_company_eligible(db_conn, listed.company_id, as_of=TODAY)
        assert eligible is ((listed, exclusion) not in active)


def test_repeatable_read_is_rejected_for_name_based_writes(committed_schema):
    conn = committed_schema()
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with pytest.raises(ExclusionError):
        service.add(conn, ACME, as_of=TODAY)
    assert contents(conn)["companies"] == []


# --- concurrency (committed schema, several connections) ---------------------


@pytest.mark.parametrize("first_writer", ["add", "import"])
def test_concurrent_writers_create_an_unknown_company_once(
    committed_schema, background, wait_until_blocked, server_pid, first_writer
):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)
    plan = legacy_import_service.plan_import(
        first, prepare_legacy_exclusions(["Acme"], TODAY, TODAY, 4))

    with first.transaction():
        if first_writer == "add":
            service.add(first, ACME, as_of=TODAY)
        else:
            legacy_import_service.apply_import(first, plan)
        call = background(lambda: service.add(second, ACME, as_of=TODAY))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)

    result = call.outcome()
    assert isinstance(result, service.ManualChange), result
    assert not result.company_created and not result.change.changed
    stored = contents(observer)
    assert len(stored["companies"]) == len(stored["company_exclusion_history"]) == 1


def test_partial_edit_does_not_lose_a_concurrent_edit(
    committed_schema, background, wait_until_blocked, server_pid
):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)
    ref = CompanyRef(company_id=service.add(observer, ACME, as_of=TODAY).company.company_id)

    with first.transaction():
        service.edit(first, ref, as_of=TODAY, end=ExclusionEnd(indefinite=True))
        call = background(lambda: service.edit(second, ref, as_of=TODAY, reason="new"))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)

    assert isinstance(call.outcome(), service.ManualChange), call.outcome()
    stored = repo.get_company_exclusion(observer, ref.company_id)
    assert (stored.excluded_until, stored.reason) == (None, "new")


# --- command line ------------------------------------------------------------


def test_cli_commits_each_command(committed_schema, monkeypatch, capsys):
    observer = committed_schema()

    def connect():
        conn = committed_schema()
        conn.autocommit = False  # as returned by db.connect()
        return conn

    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.delenv("JOB_HUNTER_EXCLUSION_MONTHS", raising=False)

    def run(*argv):
        code = cli.main(argv, today=lambda: TODAY)
        return code, capsys.readouterr().out

    assert run("add", "--name", "Acme", "--applied-on", "2030-01-02")[0] == 0
    [row] = contents(observer)["company_exclusions"]
    assert row[1:3] == (dt.date(2030, 1, 2), dt.date(2030, 5, 2))
    assert run("add-alias", "--name", "Acme", "--alias", "ACM")[0] == 0
    assert "[1] Acme" in run("find", "--name", "acm")[1]
    assert "Total: 1" in run("list")[1]
    assert run("add", "--name", "Acme", "--months", "9")[0] == 1
    assert run("edit", "--name", "Acme", "--months", "9")[0] == 0
    assert run("remove", "--company-id", "1")[0] == 0
    assert "Total: 0" in run("list")[1]
    assert "Total: 1" in run("list", "--include-expired")[1]
    assert [operation for operation, _ in events(observer, 1)] == [
        ExclusionOperation.CREATE, ExclusionOperation.EDIT, ExclusionOperation.CANCEL]
