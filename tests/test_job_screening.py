"""Unit tests for the pre-screening rules and totals (no database)."""

from __future__ import annotations

from datetime import date
from unittest import mock

import pytest

from job_hunter.company_matching import CompanyDirectory, EmployerMatchKind
from job_hunter.job_repository import ScreeningJob
from job_hunter.job_screening import screen_active_jobs, screen_jobs
from job_hunter.role_screening import RoleRejection

TODAY = date(2030, 1, 15)
DIRECTORY = CompanyDirectory([("acme", 1), ("nimbus", 2), ("nimbus", 3), ("borealis", 4)])


def screen(*jobs, excluded=(1, 2)):
    return screen_jobs(jobs, DIRECTORY, excluded, as_of=TODAY)


def one(excluded=(1, 2), title="Developer", **values):
    return screen(ScreeningJob(1, title, **values), excluded=excluded).jobs[0]


def test_excluded_employer_by_name_and_by_resolution():
    assert not one(company_name="Acme Ltd.").is_retained
    assert not one(company_name="Whatever", company_id=2).is_retained
    assert one(company_name="Borealis").is_retained


def test_explicit_resolution_overrides_an_excluded_name():
    job = one(company_name="Acme", company_id=4)
    assert job.is_retained and job.employer.is_confirmed and not job.possibly_excluded


@pytest.mark.parametrize("values, kind", [
    ({"company_name": "Nimbus"}, EmployerMatchKind.AMBIGUOUS),
    ({"conflicting_company_names": ["Acme", "Borealis"]}, EmployerMatchKind.CONFLICTING),
    ({"conflicting_company_names": ["Acme", "Nowhere"]}, EmployerMatchKind.CONFLICTING),
])
def test_possible_exclusion_never_rejects(values, kind):
    # Not even if every known candidate is excluded.
    job = one(excluded=(1, 2, 3, 4), **values)
    assert job.employer.kind is kind
    assert job.is_retained and job.possibly_excluded and not job.employer_excluded
    assert not one(excluded=(), **values).possibly_excluded


def test_job_without_any_data_is_retained():
    job = one(title=None)
    assert job.is_retained and job.employer.kind is EmployerMatchKind.MISSING


def test_totals_with_overlapping_conditions():
    report = screen(
        ScreeningJob(1, "Developer", "Acme"),
        ScreeningJob(2, "Accountant", "Acme"),
        ScreeningJob(3, "Engineering Manager", "Nimbus"),
        ScreeningJob(4, "Developer", "Nimbus"),
        ScreeningJob(5, "Developer", "Nowhere"),
        ScreeningJob(6, None),
        ScreeningJob(7, "Developer", "Borealis"),
    )
    assert report.examined_jobs == 7
    assert report.excluded_employer_jobs == 2
    assert report.out_of_scope_jobs == 2
    assert report.overlapping_jobs == 1
    assert report.filtered_jobs == 2 + 2 - 1
    assert report.retained_jobs == 7 - 3
    assert report.role_rejection_counts() == {
        RoleRejection.NON_DEVELOPMENT: 1, RoleRejection.MANAGERIAL: 1}
    assert report.unresolved_employer_jobs() == 4
    assert report.unresolved_employer_jobs(retained_only=True) == 3
    assert report.possibly_excluded_retained_jobs == 1
    assert sum(report.employer_counts().values()) == report.examined_jobs
    assert sum(report.employer_counts(retained_only=True).values()) == report.retained_jobs


def test_invalid_source_is_refused_before_using_the_connection():
    conn = mock.Mock()
    with pytest.raises(ValueError, match="source"):
        screen_active_jobs(conn, "Bad Name", as_of=TODAY)
    assert conn.mock_calls == []
