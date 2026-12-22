"""Unit tests for job_hunter.manual_exclusion_service.

The real ``exclusion_service`` runs against an in-memory fake of the
repository. Locking and rollback need PostgreSQL and are covered by the
integration tests. All data is synthetic.
"""

from __future__ import annotations

from datetime import date
from unittest import mock

import psycopg
import pytest

from job_hunter import company_repository as repo
from job_hunter import manual_exclusion_service as svc
from job_hunter.company_repository import (
    Company,
    CompanyExclusion,
    ExclusionOperation,
    ExclusionSource,
)
from job_hunter.exclusion_service import (
    ActiveExclusionError,
    CompanyNotFoundError,
    ExclusionError,
    ExclusionNotFoundError,
)
from job_hunter.manual_exclusion_service import CompanyRef, ExclusionEnd

TODAY = date(2030, 1, 15)
ACME = CompanyRef(name="Acme")


class FakeRepository:
    def __init__(self):
        self.companies: list[Company] = []
        self.aliases: list[tuple[int, str, str]] = []
        self.exclusions: dict[int, CompanyExclusion] = {}
        self.history: list[tuple] = []
        self.locks: list[str] = []

    def insert_company(self, conn, name, normalized_name):
        company = Company(len(self.companies) + 1, name, normalized_name)
        self.companies.append(company)
        return company.company_id

    def get_company(self, conn, company_id):
        return next((c for c in self.companies if c.company_id == company_id), None)

    def find_companies_by_normalized_name(self, conn, name):
        ids = {cid for cid, _, normalized in self.aliases if normalized == name}
        return [c for c in self.companies if c.normalized_name == name or c.company_id in ids]

    def insert_company_alias(self, conn, company_id, alias, normalized):
        self.aliases.append((company_id, alias, normalized))

    def lock_company(self, conn, company_id):
        self.locks.append("company")
        return self.get_company(conn, company_id) is not None

    def lock_company_identities(self, conn):
        self.locks.append("identities")

    def get_company_exclusion(self, conn, company_id, *, for_update=False):
        return self.exclusions.get(company_id)

    def insert_company_exclusion(self, conn, company_id, excluded_at, excluded_until, *,
                                 excluded_at_is_estimated, reason=None):
        self.exclusions[company_id] = CompanyExclusion(
            company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason)

    update_company_exclusion = insert_company_exclusion

    def insert_exclusion_history_event(self, conn, company_id, operation, source, *,
                                       previous, resulting, event_reason=None):
        self.history.append((operation, source, event_reason))
        return len(self.history)


@pytest.fixture
def store(monkeypatch):
    fake = FakeRepository()
    for name in dir(fake):
        if not name.startswith("_") and callable(getattr(fake, name)):
            monkeypatch.setattr(repo, name, getattr(fake, name))
    return fake


@pytest.fixture
def conn(store):
    connection = mock.MagicMock(spec=psycopg.Connection)
    connection.transaction.return_value.__exit__.return_value = False
    connection.execute.return_value.fetchone.return_value = ("read committed",)
    return connection


def add(conn, ref=ACME, as_of=TODAY, **kwargs):
    return svc.add(conn, ref, as_of=as_of, **kwargs)


def period(store, company_id=1):
    exclusion = store.exclusions[company_id]
    return exclusion.excluded_at, exclusion.excluded_until


# --- values ------------------------------------------------------------------


@pytest.mark.parametrize("arguments", [
    {}, {"name": "Acme", "company_id": 1}, {"name": "  "}, {"name": "Ac\x00me"},
    {"company_id": 0},
    {"name": "Acme\u200f"}, {"name": "\u200eAcme"}, {"name": "Ac\u200bme"},
    {"name": "Ac\u00adme"}, {"name": "\ufeffAcme"}, {"name": "\u200b"},
])
def test_invalid_company_selection(arguments):
    with pytest.raises(ValueError):
        CompanyRef(**arguments)


@pytest.mark.parametrize("arguments", [
    {}, {"months": 0}, {"months": -1}, {"months": 4, "indefinite": True},
    {"months": 4, "until": TODAY}, {"until": TODAY, "indefinite": True},
])
def test_invalid_exclusion_end(arguments):
    with pytest.raises(ValueError):
        ExclusionEnd(**arguments)


def test_exclusion_end_resolution():
    assert ExclusionEnd(months=1).resolve(date(2030, 1, 31)) == date(2030, 2, 28)
    assert ExclusionEnd(until=TODAY).resolve(date(2029, 1, 1)) == TODAY
    assert ExclusionEnd(indefinite=True).resolve(TODAY) is None
    for months in (12 * 9000, 10**30):
        with pytest.raises(ValueError):
            ExclusionEnd(months=months).resolve(TODAY)


def test_invisible_characters_are_named_in_the_error():
    with pytest.raises(ValueError, match=r"\(U\+200B, U\+200F\)"):
        CompanyRef(name="\u200fAc\u200bme\u200f")


def test_visible_hebrew_names_are_accepted(conn, store):
    name = "\u05d0\u05d1\u05d2 \u05d1\u05e2\u05f4\u05de"
    assert add(conn, CompanyRef(name=name)).company.name == name


# --- add ---------------------------------------------------------------------


def test_add_unknown_company_with_defaults(conn, store):
    result = add(conn, CompanyRef(name="  Acme \n Ltd. "), reason="applied", note="by phone")

    assert result.company_created and result.change.changed
    assert result.company == Company(1, "Acme Ltd.", "acme")
    assert store.exclusions[1] == CompanyExclusion(
        1, TODAY, date(2030, 5, 15), False, "applied")
    assert store.history == [(ExclusionOperation.CREATE, ExclusionSource.MANUAL, "by phone")]
    assert store.locks[0] == "identities"


@pytest.mark.parametrize("arguments, expected", [
    ({"excluded_at": date(2030, 1, 2)}, (date(2030, 1, 2), date(2030, 5, 2))),
    ({"default_months": 6}, (TODAY, date(2030, 7, 15))),
    ({"end": ExclusionEnd(months=1), "default_months": 6}, (TODAY, date(2030, 2, 15))),
    ({"end": ExclusionEnd(until=date(2030, 3, 1))}, (TODAY, date(2030, 3, 1))),
    ({"end": ExclusionEnd(indefinite=True)}, (TODAY, None)),
])
def test_add_dates(conn, store, arguments, expected):
    add(conn, **arguments)
    assert period(store) == expected


@pytest.mark.parametrize("arguments", [
    {"excluded_at": date(2030, 1, 16)},
    {"end": ExclusionEnd(until=TODAY)},
    {"default_months": 0},
    {"reason": " "},
    {"note": ""},
])
def test_invalid_add_never_reaches_the_database(conn, store, arguments):
    with pytest.raises(ValueError):
        add(conn, **arguments)
    conn.transaction.assert_not_called()


def test_add_uses_the_existing_company_found_by_alias_or_id(conn, store):
    store.insert_company(conn, "Acme Holdings", "acme holdings")
    store.insert_company_alias(conn, 1, "Acme", "acme")
    result = add(conn)
    assert (result.company.name, result.company_created) == ("Acme Holdings", False)
    assert not add(conn, CompanyRef(company_id=1)).change.changed
    assert len(store.companies) == 1


def test_add_with_unknown_id_creates_nothing(conn, store):
    with pytest.raises(CompanyNotFoundError):
        add(conn, CompanyRef(company_id=9))
    assert store.companies == []


def test_repeated_add_never_extends(conn, store):
    request = dict(end=ExclusionEnd(months=6), reason="applied")
    add(conn, **request)
    before = store.exclusions[1]
    for arguments in ({}, request, {"default_months": 12}):
        result = add(conn, as_of=date(2030, 3, 1), **arguments)
        assert not result.change.changed and result.change.exclusion == before
    assert store.exclusions[1] == before and len(store.history) == 1


@pytest.mark.parametrize("arguments", [
    {"excluded_at": date(2030, 1, 20)},
    {"end": ExclusionEnd(months=5)},
    {"end": ExclusionEnd(until=date(2030, 9, 1))},
    {"end": ExclusionEnd(indefinite=True)},
    {"reason": "other"},
])
def test_add_with_other_terms_requires_edit(conn, store, arguments):
    add(conn)
    before = store.exclusions[1]
    with pytest.raises(ActiveExclusionError, match="use edit"):
        add(conn, as_of=date(2030, 2, 1), **arguments)
    assert store.exclusions[1] == before and len(store.history) == 1


def test_expired_exclusion_is_renewed_on_the_expiration_date(conn, store):
    add(conn)
    assert not add(conn, as_of=date(2030, 5, 14)).change.changed
    assert add(conn, as_of=date(2030, 5, 15)).change.changed
    assert period(store) == (date(2030, 5, 15), date(2030, 9, 15))
    assert store.history[-1][:2] == (ExclusionOperation.REEXCLUDE, ExclusionSource.MANUAL)


def test_renewal_must_not_overlap_the_previous_period(conn, store):
    add(conn)
    with pytest.raises(ValueError):
        add(conn, as_of=date(2030, 6, 1), excluded_at=date(2030, 5, 1))


def test_ambiguous_name_is_refused_with_candidates_by_every_write(conn, store):
    store.insert_company(conn, "Acme Ltd.", "acme")
    store.insert_company(conn, "Acme Inc.", "acme")
    for call in (
        lambda: add(conn),
        lambda: svc.remove(conn, ACME, as_of=TODAY),
        lambda: svc.edit(conn, ACME, as_of=TODAY, reason="x"),
        lambda: svc.add_alias(conn, ACME, "Other"),
    ):
        with pytest.raises(svc.AmbiguousCompanyError) as error:
            call()
        assert [c.company_id for c in error.value.companies] == [1, 2]
    assert store.exclusions == {} and store.aliases == []

    add(conn, CompanyRef(company_id=2))
    assert set(store.exclusions) == {2}


def test_name_based_writes_require_read_committed(conn, store):
    conn.execute.return_value.fetchone.return_value = ("repeatable read",)
    with pytest.raises(ExclusionError):
        add(conn)
    assert store.companies == []


# --- remove ------------------------------------------------------------------


def test_remove_then_repeat_then_add_again_on_the_same_day(conn, store):
    add(conn)
    assert svc.remove(conn, ACME, as_of=TODAY, note="mistake").change.changed
    assert period(store) == (TODAY, TODAY)
    assert store.history[-1] == (ExclusionOperation.CANCEL, ExclusionSource.MANUAL, "mistake")
    assert not svc.remove(conn, ACME, as_of=TODAY).change.changed
    assert add(conn).change.changed
    assert period(store) == (TODAY, date(2030, 5, 15))


def test_remove_and_edit_need_a_known_excluded_company(conn, store):
    calls = (lambda: svc.remove(conn, ACME, as_of=TODAY),
             lambda: svc.edit(conn, ACME, as_of=TODAY, reason="x"))
    for call in calls:
        with pytest.raises(CompanyNotFoundError):
            call()
    store.insert_company(conn, "Acme", "acme")
    for call in calls:
        with pytest.raises(ExclusionNotFoundError):
            call()


# --- edit --------------------------------------------------------------------


@pytest.fixture
def estimated(conn, store):
    store.insert_company(conn, "Acme", "acme")
    store.insert_company_exclusion(
        conn, 1, date(2030, 1, 1), date(2030, 5, 1),
        excluded_at_is_estimated=True, reason="legacy")


@pytest.mark.parametrize("arguments, expected", [
    ({"excluded_at": date(2030, 1, 10)}, (date(2030, 1, 10), date(2030, 5, 1), False, "legacy")),
    ({"excluded_at": date(2030, 1, 1)}, (date(2030, 1, 1), date(2030, 5, 1), False, "legacy")),
    ({"excluded_at": date(2030, 1, 10), "end": ExclusionEnd(months=2)},
     (date(2030, 1, 10), date(2030, 3, 10), False, "legacy")),
    ({"end": ExclusionEnd(months=6)}, (date(2030, 1, 1), date(2030, 7, 1), True, "legacy")),
    ({"end": ExclusionEnd(indefinite=True)}, (date(2030, 1, 1), None, True, "legacy")),
    ({"reason": "new"}, (date(2030, 1, 1), date(2030, 5, 1), True, "new")),
    ({"clear_reason": True}, (date(2030, 1, 1), date(2030, 5, 1), True, None)),
])
def test_edit_changes_only_the_given_fields(conn, store, estimated, arguments, expected):
    assert svc.edit(conn, ACME, as_of=TODAY, **arguments).change.changed
    assert store.exclusions[1] == CompanyExclusion(1, *expected)
    assert store.history == [(ExclusionOperation.EDIT, ExclusionSource.MANUAL, None)]
    if "excluded_at" not in arguments:
        assert not svc.edit(conn, ACME, as_of=TODAY, **arguments).change.changed


@pytest.mark.parametrize("arguments", [
    {}, {"note": "only a note"}, {"reason": "x", "clear_reason": True}, {"reason": ""},
    {"excluded_at": date(2030, 1, 16)}, {"end": ExclusionEnd(until=date(2030, 1, 1))},
])
def test_invalid_edit(conn, store, estimated, arguments):
    before = store.exclusions[1]
    with pytest.raises(ValueError):
        svc.edit(conn, ACME, as_of=TODAY, **arguments)
    assert store.exclusions[1] == before and store.history == []


def test_reason_of_a_cancelled_empty_record_can_be_edited(conn, store):
    add(conn)
    svc.remove(conn, ACME, as_of=TODAY)
    svc.edit(conn, ACME, as_of=TODAY, reason="mistake")
    assert period(store) == (TODAY, TODAY)


# --- aliases and queries -----------------------------------------------------


def test_add_alias_and_repeat(conn, store):
    store.insert_company(conn, "Acme", "acme")
    assert svc.add_alias(conn, CompanyRef(company_id=1), " Acme  Labs Ltd.").added
    assert store.aliases == [(1, "Acme Labs Ltd.", "acme labs")]
    assert store.locks[0] == "identities"  # before the row lock, even by ID
    for known in ("ACME LABS", "Acme Inc."):
        assert not svc.add_alias(conn, ACME, known).added
    assert len(store.aliases) == 1


def test_alias_of_another_company_must_be_allowed_explicitly(conn, store):
    store.insert_company(conn, "Acme", "acme")
    store.insert_company(conn, "Nimbus", "nimbus")
    with pytest.raises(svc.AliasConflictError) as error:
        svc.add_alias(conn, ACME, "Nimbus")
    assert [c.company_id for c in error.value.companies] == [2]
    assert store.aliases == []
    assert svc.add_alias(conn, ACME, "Nimbus", allow_shared=True).added


def test_add_alias_needs_a_known_company_and_a_name(conn, store):
    with pytest.raises(CompanyNotFoundError):
        svc.add_alias(conn, ACME, "Other")
    with pytest.raises(ValueError):
        svc.add_alias(conn, ACME, "  ")


def test_alias_with_invisible_characters_never_reaches_the_database(conn, store):
    store.insert_company(conn, "Acme", "acme")
    with pytest.raises(ValueError, match="invisible"):
        svc.add_alias(conn, ACME, "Acme Labs\u200f")
    conn.transaction.assert_not_called()
    assert store.aliases == []
