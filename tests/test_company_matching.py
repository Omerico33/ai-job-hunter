"""Unit tests for the employer matching (synthetic data, no database)."""

from __future__ import annotations

import pytest

from job_hunter.company_matching import CompanyDirectory, EmployerMatchKind, match_employer

# Company 1 has the alias "acme labs". "nimbus" is the name of company 2 and an
# alias of company 3.
DIRECTORY = CompanyDirectory([
    ("acme", 1), ("acme labs", 1), ("nimbus", 2), ("nimbus", 3), ("borealis", 4),
])


def match(name=None, conflicting=None, company_id=None):
    return match_employer(DIRECTORY, company_id=company_id, company_name=name,
                          conflicting_company_names=conflicting)


@pytest.mark.parametrize("name", ["Acme", " ACME  Ltd.", "Acme, Inc.", "ＡＣＭＥ", "acme LABS GmbH"])
def test_unique_name_or_alias_is_a_provisional_match(name):
    result = match(name)
    assert (result.kind, result.company_id) == (EmployerMatchKind.NAME_MATCH, 1)
    assert not result.is_confirmed and not result.is_unresolved


@pytest.mark.parametrize("name", ["Acm", "Acme2", "Acme Laboratories", "The Acme", "Akme"])
def test_similar_names_never_match(name):
    result = match(name)
    assert (result.kind, result.company_id, result.candidate_ids) == (
        EmployerMatchKind.UNKNOWN, None, frozenset())
    assert result.is_unresolved


@pytest.mark.parametrize("name", [None, "", "  "])
def test_missing_name(name):
    assert match(name).kind is EmployerMatchKind.MISSING


def test_ambiguous_name_is_not_decided():
    result = match("Nimbus")
    assert (result.kind, result.company_id, result.candidate_ids) == (
        EmployerMatchKind.AMBIGUOUS, None, {2, 3})


@pytest.mark.parametrize("names, candidates", [
    (["Acme", "Borealis"], {1, 4}),
    (["Acme", "Nowhere"], {1}),  # the unknown name may be the employer
    (["Acme", "Nimbus"], {1, 2, 3}),
    (["Nowhere", "Elsewhere"], set()),
])
def test_conflicting_names_are_not_decided(names, candidates):
    for order in (names, names[::-1]):
        result = match(conflicting=order)
        assert (result.kind, result.company_id, result.candidate_ids) == (
            EmployerMatchKind.CONFLICTING, None, candidates)


def test_conflicting_names_of_one_company_agree():
    result = match(conflicting=["Acme", "Acme Labs"])
    assert (result.kind, result.company_id) == (EmployerMatchKind.NAME_MATCH, 1)


@pytest.mark.parametrize("name, conflicting", [
    ("Acme", None), ("Borealis", None), ("Nimbus", None), (None, None),
    (None, ["Acme", "Borealis"]),
])
def test_explicit_resolution_wins(name, conflicting):
    result = match(name, conflicting, company_id=3)
    assert (result.kind, result.company_id, result.candidate_ids) == (
        EmployerMatchKind.RESOLVED, 3, {3})
    assert result.is_confirmed
