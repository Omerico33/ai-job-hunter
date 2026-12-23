"""PostgreSQL integration tests for the job pre-screening (synthetic data).

Skipped unless RUN_DB_INTEGRATION=1; see tests/integration/conftest.py for the
safety guards and isolation.
"""

from __future__ import annotations

import os
import time
from datetime import date, timedelta

import psycopg
import pytest
from job_csv_data import csv_bytes, linkedin_url, row

from job_hunter import company_repository as companies
from job_hunter import job_repository, manual_exclusion_service, prescreen_jobs
from job_hunter.company_matching import EmployerMatchKind
from job_hunter.company_utils import normalize_company_name
from job_hunter.csv_import_service import apply_import
from job_hunter.job_csv import parse_jobs_csv
from job_hunter.job_identity import identify_job_url
from job_hunter.job_screening import NoActiveDatasetError, screen_active_jobs
from job_hunter.manual_exclusion_service import CompanyRef, ExclusionEnd

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

TODAY = date(2030, 1, 15)
DAY = timedelta(days=1)
TABLES = ("companies", "company_aliases", "company_exclusions", "company_exclusion_history",
          "jobs", "job_identities", "csv_datasets", "csv_dataset_jobs", "csv_imports",
          "active_csv_datasets")


def load(conn, *rows, source="linsrael"):
    apply_import(conn, parse_jobs_csv(csv_bytes(rows)), source)


def add_company(conn, name, start=None, end=None, aliases=()):
    company_id = companies.insert_company(conn, name, normalize_company_name(name))
    for alias in aliases:
        companies.insert_company_alias(conn, company_id, alias, normalize_company_name(alias))
    if start is not None:
        companies.insert_company_exclusion(
            conn, company_id, start, end, excluded_at_is_estimated=False)
    return company_id


def screen(conn, as_of=TODAY, **options):
    """Return the report and its results by job number."""
    report = screen_active_jobs(conn, as_of=as_of, **options)
    by_id = {job.job_id: job for job in report.jobs}
    numbers = {
        number: by_id.get(job_repository.find_job_id(conn, identify_job_url(linkedin_url(number))))
        for number in range(1, 10)
    }
    return report, {number: job for number, job in numbers.items() if job is not None}


def dump(conn):
    # Table names come only from the constant above.
    return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t in TABLES}


def test_employer_matching(db_conn):
    acme = add_company(db_conn, "Acme Ltd.", TODAY, None, aliases=["Acme Labs"])
    add_company(db_conn, "Nimbus", TODAY, None)
    add_company(db_conn, "Other", aliases=["Nimbus Inc."])
    borealis = add_company(db_conn, "Borealis")
    load(
        db_conn,
        row(1, company_name="ACME"),
        row(2, company_name="acme labs, Inc."),
        row(3, company_name="Nimbus"),
        row(4, company_name="Unknown"),
        row(5, company_name=""),
        row(6, company_name="Acme"), row(6, company_name="Borealis"),
        row(7, company_name="Acme"),
        row(8, company_name="Acme"), row(8, company_name="Acme Labs"),
    )
    db_conn.execute(
        "UPDATE jobs SET company_id = %s WHERE job_url = %s", (borealis, linkedin_url(7)))

    report, jobs = screen(db_conn)

    kinds = EmployerMatchKind
    assert {n: (j.employer.kind, j.employer.company_id, j.is_retained)
            for n, j in jobs.items()} == {
        1: (kinds.NAME_MATCH, acme, False),
        2: (kinds.NAME_MATCH, acme, False),
        3: (kinds.AMBIGUOUS, None, True),
        4: (kinds.UNKNOWN, None, True),
        5: (kinds.MISSING, None, True),
        6: (kinds.CONFLICTING, None, True),
        7: (kinds.RESOLVED, borealis, True),
        8: (kinds.NAME_MATCH, acme, False),
    }
    assert (report.excluded_employer_jobs, report.possibly_excluded_retained_jobs) == (3, 2)


def test_exclusion_periods(db_conn):
    add_company(db_conn, "Active", TODAY, TODAY + DAY)
    add_company(db_conn, "Indefinite", TODAY - DAY, None)
    add_company(db_conn, "Expired", TODAY - DAY, TODAY)
    add_company(db_conn, "Future", TODAY + DAY, None)
    add_company(db_conn, "Never")
    names = ["Active", "Indefinite", "Expired", "Future", "Never"]
    load(db_conn, *(row(n, company_name=name) for n, name in enumerate(names, 1)))

    def filtered(as_of):
        return {n for n, job in screen(db_conn, as_of)[1].items() if not job.is_retained}

    assert filtered(TODAY - DAY) == {2, 3}
    assert filtered(TODAY) == {1, 2}
    assert filtered(TODAY + DAY) == {2, 4}


def test_manual_exclusion_and_cancellation_take_effect_on_the_next_run(db_conn):
    load(db_conn, row(1, company_name="Acme"))
    assert screen(db_conn)[1][1].is_retained
    ref = CompanyRef(name="Acme Ltd.")
    manual_exclusion_service.add(db_conn, ref, as_of=TODAY, end=ExclusionEnd(indefinite=True))
    assert not screen(db_conn)[1][1].is_retained
    manual_exclusion_service.remove(db_conn, ref, as_of=TODAY)
    assert screen(db_conn)[1][1].is_retained


def test_roles_and_incomplete_jobs(db_conn):
    load(
        db_conn,
        row(1, title="Software Engineering Manager"),
        row(2, title="Sales Representative", job_classification="Engineering"),
        # The classification of the source does not decide.
        row(3, title="Firmware Engineer", job_classification="Sales"),
        row(4, title="", company_name="", location="", experience_level="", work_type="",
            job_classification="", applications_count="", apply_url="", description=""),
    )
    _report, jobs = screen(db_conn)
    assert {n for n, job in jobs.items() if job.is_retained} == {3, 4}


def test_only_the_active_dataset_of_the_source_is_screened(db_conn):
    load(db_conn, row(1), row(2))
    load(db_conn, row(2), row(3))
    load(db_conn, row(4), source="other")
    assert screen(db_conn)[1].keys() == {2, 3}
    assert screen(db_conn, source="other")[1].keys() == {4}
    with pytest.raises(NoActiveDatasetError):
        screen(db_conn, source="missing")


def test_screening_writes_nothing_and_cannot_write(db_conn, monkeypatch):
    add_company(db_conn, "Acme", TODAY, None)
    load(db_conn, row(1, company_name="Acme"), row(2, title="Accountant"))
    before = dump(db_conn)
    assert screen(db_conn)[0] == screen(db_conn)[0]
    assert dump(db_conn) == before

    def write(conn):
        add_company(conn, "Written")

    monkeypatch.setattr(companies, "list_normalized_names", write)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        screen(db_conn)
    assert dump(db_conn) == before


def test_idle_connection_uses_one_snapshot(committed_schema, monkeypatch):
    writer, reader = committed_schema(), committed_schema()
    load(writer, row(1, company_name="Acme"))
    original = companies.list_normalized_names

    def exclude_meanwhile(conn):
        add_company(writer, "Acme", TODAY, None)
        return original(conn)

    with monkeypatch.context() as patch:
        patch.setattr(companies, "list_normalized_names", exclude_meanwhile)
        assert screen(reader)[1][1].employer.kind is EmployerMatchKind.UNKNOWN
    assert not screen(reader)[1][1].is_retained


def test_command_line(committed_schema, monkeypatch, capsys):
    load(committed_schema(), row(1, title="Accountant"), row(2))
    monkeypatch.setattr("job_hunter.db.connect", committed_schema)
    assert prescreen_jobs.main([], today=lambda: TODAY) == 0
    out = capsys.readouterr().out
    assert "Retained for further examination:      1\n" in out
    assert "Synthetic Company" not in out


def test_large_dataset(db_conn, monkeypatch):
    count = 16_000
    for number in range(400):
        add_company(db_conn, f"Synthetic Company {number}", TODAY, TODAY + DAY)
    titles = ["Firmware Engineer", "Backend Developer", "Accountant", "Technical Lead"]
    load(db_conn, *(row(n, title=titles[n % 4], company_name=f"Synthetic Company {n % 1600}")
                    for n in range(count)))

    statements = []
    original = psycopg.Cursor.execute

    def execute(cursor, query, *args, **kwargs):
        statements.append(query)
        return original(cursor, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    started = time.perf_counter()
    report = screen_active_jobs(db_conn, as_of=TODAY)
    elapsed = time.perf_counter() - started

    assert report.examined_jobs == count
    assert report.excluded_employer_jobs == count // 4
    assert report.out_of_scope_jobs == count // 4
    assert report.overlapping_jobs == count // 16
    assert report.retained_jobs == count - count // 4 - count // 4 + count // 16
    assert len(statements) == 4  # READ ONLY, jobs, names, exclusions
    assert elapsed < 10  # generous; typically well below one second
    print(f"screened {count} jobs in {elapsed:.2f} s")
