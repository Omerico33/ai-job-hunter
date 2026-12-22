"""Unit tests for job_hunter.legacy_import_service.

No database is used: the service runs against an in-memory fake of the
repository primitives, whose transactions restore the previous state on error.
All data is synthetic.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from job_hunter import company_repository as repo
from job_hunter import legacy_import_service as service
from job_hunter.company_repository import (
    Company,
    CompanyExclusion,
    ExclusionHistoryEvent,
    ExclusionOperation,
    ExclusionSnapshot,
    ExclusionSource,
)
from job_hunter.company_utils import normalize_company_name
from job_hunter.legacy_import_service import (
    ConflictKind,
    EntryStatus,
    ImportConflict,
    ImportConflictError,
    LegacyImportError,
    StalePlanError,
    apply_import,
    plan_import,
)
from job_hunter.legacy_importer import prepare_legacy_exclusions

START = date(2030, 1, 1)
END = date(2030, 1, 11)


def prepare(*names, start=START, end=END, months=4):
    return prepare_legacy_exclusions(list(names), start, end, months)


class FakeDatabase:
    """Stands in for both the connection and the repository functions."""

    def __init__(self):
        self.state = SimpleNamespace(companies=[], aliases=[], exclusions={}, history=[])
        self.isolation = "read committed"
        self.statements = []
        self.writes = 0
        self.on_lock = None
        self.fail_on_history = None  # raise when this many events exist

    # connection
    def transaction(self):
        database = self

        class Transaction:
            def __enter__(self):
                self.saved = copy.deepcopy(database.state)

            def __exit__(self, exc_type, exc, tb):
                if exc_type is not None:
                    database.state = self.saved
                return False

        return Transaction()

    def execute(self, query, params=None):
        self.statements.append(query)
        return SimpleNamespace(fetchone=lambda: (self.isolation,))

    # repository
    def lock_company_identities(self, conn):
        self.statements.append("lock identities")
        if self.on_lock is not None:
            self.on_lock()

    def lock_company(self, conn, company_id):
        return any(c.company_id == company_id for c in self.state.companies)

    def find_companies_by_normalized_name(self, conn, normalized_name):
        aliased = {cid for cid, alias in self.state.aliases if alias == normalized_name}
        return [c for c in self.state.companies
                if c.normalized_name == normalized_name or c.company_id in aliased]

    def insert_company(self, conn, name, normalized_name):
        self.writes += 1
        company_id = len(self.state.companies) + 1
        self.state.companies.append(Company(company_id, name, normalized_name))
        return company_id

    def get_company_exclusion(self, conn, company_id, *, for_update=False):
        return self.state.exclusions.get(company_id)

    def insert_company_exclusion(self, conn, company_id, excluded_at, excluded_until, *,
                                 excluded_at_is_estimated, reason=None):
        self.writes += 1
        self.state.exclusions[company_id] = CompanyExclusion(
            company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason)

    def insert_exclusion_history_event(self, conn, company_id, operation, source, *,
                                       previous, resulting, event_reason=None):
        self.writes += 1
        if self.fail_on_history == len(self.state.history):
            raise RuntimeError("synthetic failure")
        event_id = len(self.state.history) + 1
        self.state.history.append(ExclusionHistoryEvent(
            event_id, company_id, operation, source, datetime.now(timezone.utc),
            previous, resulting, event_reason))
        return event_id

    def get_exclusion_history(self, conn, company_id):
        return [e for e in self.state.history if e.company_id == company_id]

    # test helpers
    def add_company(self, name):
        return self.insert_company(None, name, normalize_company_name(name))

    def exclude(self, company_id, source=ExclusionSource.MANUAL,
                operation=ExclusionOperation.CREATE, start=date(2029, 1, 1),
                until=date(2029, 2, 1)):
        previous = self.state.exclusions.get(company_id)
        self.insert_company_exclusion(None, company_id, start, until,
                                      excluded_at_is_estimated=False)
        self.insert_exclusion_history_event(
            None, company_id, operation, source,
            previous=previous and previous.snapshot(),
            resulting=self.state.exclusions[company_id].snapshot())


@pytest.fixture
def database(monkeypatch):
    fake = FakeDatabase()
    for name in ("lock_company_identities", "lock_company", "insert_company",
                 "find_companies_by_normalized_name", "get_company_exclusion",
                 "insert_company_exclusion", "insert_exclusion_history_event",
                 "get_exclusion_history"):
        monkeypatch.setattr(repo, name, getattr(fake, name))
    return fake


def statuses(plan):
    return [entry.status for entry in plan.entries]


def conflicts(plan):
    return [conflict for entry in plan.entries for conflict in entry.conflicts]


# --- planning ----------------------------------------------------------------


def test_plan_classifies_new_and_existing_companies_without_writing(database):
    acme = database.add_company("Acme Ltd.")
    database.state.aliases.append((acme, "acme global"))
    database.writes = 0

    plan = plan_import(database, prepare("ACME Global", "Nimbus"))

    assert statuses(plan) == [EntryStatus.EXISTING_COMPANY, EntryStatus.NEW_COMPANY]
    assert [entry.company_id for entry in plan.entries] == [acme, None]
    assert (plan.new_companies, plan.new_exclusions) == (1, 2)
    assert (plan.previously_imported, plan.conflicting_entries) == (0, 0)
    assert database.statements == ["SET TRANSACTION READ ONLY"]
    assert database.writes == 0


def test_plan_keeps_input_order_and_dates_when_an_entry_conflicts(database):
    exclusions = prepare("Zeta", "Acme Ltd.", "ACME Inc.", "Beta")

    plan = plan_import(database, exclusions)

    assert [entry.exclusion for entry in plan.entries] == exclusions
    assert [entry.position for entry in plan.entries] == [1, 2, 3, 4]
    assert [entry.exclusion.excluded_at.day for entry in plan.entries] == [1, 4, 7, 11]


def test_duplicate_names_conflict_on_every_occurrence(database):
    plan = plan_import(database, prepare("Acme Ltd.", "Nimbus", "ACME"))

    assert statuses(plan) == [
        EntryStatus.CONFLICT, EntryStatus.NEW_COMPANY, EntryStatus.CONFLICT]
    assert conflicts(plan) == [ImportConflict(ConflictKind.DUPLICATE_NAME, (1, 3))] * 2


def test_different_names_of_one_company_conflict(database):
    acme = database.add_company("Acme")
    database.state.aliases.append((acme, "apex"))

    plan = plan_import(database, prepare("Acme", "Apex"))

    assert conflicts(plan) == [ImportConflict(ConflictKind.SAME_COMPANY, (1, 2), (acme,))] * 2


def test_ambiguous_company_conflicts(database):
    ids = (database.add_company("Acme Ltd."), database.add_company("Acme Inc."))

    plan = plan_import(database, prepare("Acme"))

    assert conflicts(plan) == [ImportConflict(ConflictKind.AMBIGUOUS_COMPANY, (1,), ids)]


@pytest.mark.parametrize("source", [ExclusionSource.MANUAL, ExclusionSource.APPLY_FEEDBACK])
def test_exclusion_from_another_source_conflicts_even_if_expired(database, source):
    acme = database.add_company("Acme")
    database.exclude(acme, source)

    plan = plan_import(database, prepare("Acme"))

    assert conflicts(plan) == [ImportConflict(ConflictKind.EXISTING_EXCLUSION, (1,), (acme,))]


def test_exclusion_without_history_conflicts(database):
    acme = database.add_company("Acme")
    database.insert_company_exclusion(None, acme, START, None, excluded_at_is_estimated=True)

    plan = plan_import(database, prepare("Acme"))

    assert [c.kind for c in conflicts(plan)] == [ConflictKind.EXISTING_EXCLUSION]


def test_empty_list(database):
    plan = plan_import(database, [])
    apply_import(database, plan)
    assert plan.entries == () and database.writes == 0


# --- applying ----------------------------------------------------------------


def test_apply_writes_estimated_exclusions_with_legacy_source(database):
    apply_import(database, plan_import(database, prepare("Acme Ltd.", "Nimbus", "Zeta")))

    assert [(c.name, c.normalized_name) for c in database.state.companies] == [
        ("Acme Ltd.", "acme"), ("Nimbus", "nimbus"), ("Zeta", "zeta")]
    assert [e.snapshot() for e in database.state.exclusions.values()] == [
        ExclusionSnapshot(date(2030, 1, 1), date(2030, 5, 1), True, None),
        ExclusionSnapshot(date(2030, 1, 6), date(2030, 5, 6), True, None),
        ExclusionSnapshot(date(2030, 1, 11), date(2030, 5, 11), True, None),
    ]
    assert {(e.operation, e.source) for e in database.state.history} == {
        (ExclusionOperation.CREATE, ExclusionSource.LEGACY_IMPORT)}


def test_repeated_import_writes_nothing(database):
    exclusions = prepare("Acme", "Nimbus")
    apply_import(database, plan_import(database, exclusions))
    database.writes = 0

    plan = plan_import(database, exclusions)
    apply_import(database, plan)

    assert plan.previously_imported == 2 and plan.new_exclusions == 0
    assert not any(entry.dates_differ for entry in plan.entries)
    assert database.writes == 0


@pytest.mark.parametrize("operation", [
    ExclusionOperation.EDIT, ExclusionOperation.CANCEL, ExclusionOperation.REEXCLUDE])
def test_later_changes_survive_a_repeated_import(database, operation):
    exclusions = prepare("Acme")
    apply_import(database, plan_import(database, exclusions))
    database.exclude(1, ExclusionSource.MANUAL, operation)
    changed = database.state.exclusions[1]

    plan = plan_import(database, exclusions)
    apply_import(database, plan)

    assert statuses(plan) == [EntryStatus.PREVIOUSLY_IMPORTED]
    assert not plan.entries[0].dates_differ  # compared with the import, not the edit
    assert database.state.exclusions[1] == changed


def test_extended_list_imports_only_the_new_entry_and_reports_shifted_dates(database):
    apply_import(database, plan_import(database, prepare("Acme", "Nimbus")))
    before = dict(database.state.exclusions)

    plan = plan_import(database, prepare("Acme", "Nimbus", "Zeta"))
    apply_import(database, plan)

    assert statuses(plan) == [EntryStatus.PREVIOUSLY_IMPORTED] * 2 + [EntryStatus.NEW_COMPANY]
    assert [entry.dates_differ for entry in plan.entries] == [False, True, False]
    assert {k: database.state.exclusions[k] for k in before} == before


def test_one_conflict_blocks_every_entry(database):
    plan = plan_import(database, prepare("Nimbus", "Acme", "ACME"))
    with pytest.raises(ImportConflictError):
        apply_import(database, plan)
    assert database.writes == 0 and "lock identities" not in database.statements


def test_plan_is_revalidated_after_locking(database):
    plan = plan_import(database, prepare("Acme", "Nimbus"))
    database.on_lock = lambda: database.add_company("Nimbus")

    with pytest.raises(StalePlanError):
        apply_import(database, plan)

    assert database.state.exclusions == {}
    assert database.writes == 1  # only the simulated concurrent insert


def test_failure_in_the_middle_rolls_everything_back(database):
    plan = plan_import(database, prepare("Acme", "Nimbus", "Zeta"))
    database.fail_on_history = 1

    with pytest.raises(RuntimeError):
        apply_import(database, plan)

    assert database.state == SimpleNamespace(
        companies=[], aliases=[], exclusions={}, history=[])


@pytest.mark.parametrize("identical", [True, False])
def test_exclusion_created_during_the_import_aborts_it(database, monkeypatch, identical):
    database.add_company("Nimbus")
    exclusions = prepare("Acme", "Nimbus")
    plan = plan_import(database, exclusions)
    concurrent = CompanyExclusion(
        1, exclusions[1].excluded_at, exclusions[1].excluded_until, True,
        None if identical else "other")
    # The locked read inside create_exclusion sees a record the plan did not.
    monkeypatch.setattr(
        repo, "get_company_exclusion",
        lambda conn, company_id, *, for_update=False:
            concurrent if for_update and company_id == 1 else None)

    with pytest.raises(StalePlanError):
        apply_import(database, plan)

    assert len(database.state.companies) == 1 and database.state.exclusions == {}


def test_other_isolation_levels_are_rejected(database):
    plan = plan_import(database, prepare("Acme"))
    database.isolation = "repeatable read"
    with pytest.raises(LegacyImportError, match="READ COMMITTED"):
        apply_import(database, plan)
    assert database.writes == 0
