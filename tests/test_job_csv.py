"""Unit tests for job_hunter.job_csv (synthetic data, no database)."""

from __future__ import annotations

import hashlib
import itertools

import pytest
from job_csv_data import HEADERS, csv_bytes, linkedin_url, row
from pydantic import ValidationError

from job_hunter import job_csv
from job_hunter.job_csv import (
    CsvProblem,
    CsvValidationError,
    DuplicateConflict,
    JobRecord,
    ProblemKind,
    content_hash,
    parse_jobs_csv,
)
from job_hunter.job_identity import JobIdentity


def problems(data: bytes) -> list[CsvProblem]:
    with pytest.raises(CsvValidationError) as caught:
        parse_jobs_csv(data)
    return list(caught.value.problems)


# --- valid files -------------------------------------------------------------


def test_complete_row():
    data = csv_bytes([row(1)])
    dataset = parse_jobs_csv(data)

    assert dataset.file_sha256 == hashlib.sha256(data).hexdigest()
    assert dataset.file_size_bytes == len(data)
    assert (dataset.row_count, dataset.duplicate_row_count, dataset.conflicts) == (1, 0, ())
    job = dataset.jobs[0]
    assert job.identity == JobIdentity("linkedin", "4000000001")
    assert job.row_number == 1
    assert job.record == JobRecord(
        job_url=linkedin_url(1), title="Engineer 1", company_name="Synthetic Company 1",
        location="Example City", experience_level="Associate", work_type="Full-time",
        job_classification="Engineering", applications_count="25",
        apply_url="https://jobs.example.com/1",
        description_preview="Build synthetic systems, part 1.",
    )


def test_poster_data_never_reaches_the_dataset():
    assert "Poster" not in repr(parse_jobs_csv(csv_bytes([row(1)])))
    assert "poster" not in repr(JobRecord.model_fields)


def test_poster_columns_are_optional_and_not_counted_as_unknown():
    headers = [h for h in HEADERS if not h.startswith("poster_")]
    assert parse_jobs_csv(csv_bytes([row(1)], headers)).ignored_column_count == 0
    assert parse_jobs_csv(csv_bytes([row(1)])).ignored_column_count == 0


def test_bom_and_column_order_do_not_matter():
    plain = parse_jobs_csv(csv_bytes([row(1)]))
    assert parse_jobs_csv(csv_bytes([row(1)], encoding="utf-8-sig")).jobs == plain.jobs
    assert parse_jobs_csv(csv_bytes([row(1)], HEADERS[::-1])).jobs == plain.jobs


def test_unicode_quotes_and_newlines_survive():
    text = 'שלום, "עולם"\nline two'
    record = parse_jobs_csv(csv_bytes([row(1, description=text)])).jobs[0].record
    assert record.description_preview == text


def test_only_the_job_url_is_mandatory():
    blank = {name: " " for name in HEADERS if name != "job_url"}
    dataset = parse_jobs_csv(csv_bytes([row(1, **blank)]))
    record = dataset.jobs[0].record
    assert record == JobRecord(job_url=linkedin_url(1))
    assert record.company_name is None
    assert dataset.missing_count("company_name") == 1


def test_no_job_is_filtered_by_its_contents():
    rows = [row(1, title="VP Sales", experience_level="Executive"),
            row(2, description="", company_name="", apply_url=""),
            row(3, applications_count="Over 200", apply_url="not a url")]
    dataset = parse_jobs_csv(csv_bytes(rows))
    assert len(dataset.jobs) == 3
    assert dataset.jobs[2].record.applications_count == "Over 200"
    assert dataset.jobs[2].record.apply_url == "not a url"
    assert dataset.invalid_apply_url_count == 1


def test_unknown_columns_are_counted_and_blank_lines_skipped():
    lines = csv_bytes([row(1), row(2)], [*HEADERS[:8], "surprise", *HEADERS[8:]]).split(b"\r\n")
    data = b"\r\n".join([b"", lines[0], b"", *lines[1:]])
    dataset = parse_jobs_csv(data)
    assert dataset.ignored_column_count == 1
    assert [job.row_number for job in dataset.jobs] == [1, 2]


def test_same_company_and_title_are_different_jobs():
    same = {"title": "Engineer", "company_name": "Acme", "description": "Same."}
    assert len(parse_jobs_csv(csv_bytes([row(1, **same), row(2, **same)])).jobs) == 2


# --- invalid files -----------------------------------------------------------


@pytest.mark.parametrize("data, kind", [
    (b"", ProblemKind.NO_ROWS),
    (csv_bytes([]), ProblemKind.NO_ROWS),
    (csv_bytes([row(1, title="שלום")], encoding="utf-16"), ProblemKind.NOT_UTF8),
    (csv_bytes([row(1)]) + b'"unterminated', ProblemKind.MALFORMED_CSV),
    (csv_bytes([row(1)]) + b'"a"b,c\r\n', ProblemKind.MALFORMED_CSV),
])
def test_unusable_files(data, kind):
    assert problems(data)[-1].kind is kind


def test_file_size_limit(monkeypatch):
    monkeypatch.setattr(job_csv, "MAX_FILE_BYTES", 10)
    assert problems(b"x" * 11) == [CsvProblem(ProblemKind.FILE_TOO_LARGE)]


def test_header_problems():
    assert problems(csv_bytes([row(1)], [h for h in HEADERS if h != "location"])) == [
        CsvProblem(ProblemKind.MISSING_COLUMN, column="location")]
    assert problems(csv_bytes([row(1)], [*HEADERS, "title"])) == [
        CsvProblem(ProblemKind.DUPLICATE_COLUMN, column="title")]


def test_every_row_problem_is_reported_without_contents():
    data = csv_bytes([
        row(1), row(2, job_url=" "), row(3, job_url="private-value"),
        row(4, title="private\x00value"),
    ]) + b"private,value\r\n"
    with pytest.raises(CsvValidationError) as caught:
        parse_jobs_csv(data)
    assert list(caught.value.problems) == [
        CsvProblem(ProblemKind.MISSING_VALUE, 2, "job_url"),
        CsvProblem(ProblemKind.INVALID_URL, 3, "job_url"),
        CsvProblem(ProblemKind.NUL_CHARACTER, 4, "title"),
        CsvProblem(ProblemKind.WRONG_FIELD_COUNT, 5),
    ]
    assert "private" not in f"{caught.value!r} {caught.value} {caught.value.problems}"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_record_errors_do_not_show_the_input():
    with pytest.raises(ValidationError) as caught:
        JobRecord(job_url="private-value")
    assert "private-value" not in str(caught.value)


# --- duplicate rows ----------------------------------------------------------


def test_identical_duplicates_become_one_job_without_a_conflict():
    dataset = parse_jobs_csv(csv_bytes([row(1), row(2), row(1)]))
    assert (dataset.row_count, len(dataset.jobs), dataset.duplicate_row_count) == (3, 2, 1)
    assert dataset.conflicts == ()
    assert [job.row_number for job in dataset.jobs] == [1, 2]


def test_tracking_urls_and_application_counts_are_not_conflicts():
    rows = [row(1), row(1, job_url=linkedin_url(1) + "?trackingId=x", applications_count="26")]
    dataset = parse_jobs_csv(csv_bytes(rows))
    assert len(dataset.jobs) == 1 and dataset.conflicts == ()


def test_missing_values_are_completed_from_duplicates():
    rows = [row(1, company_name="", location=""), row(1, description="", location="")]
    dataset = parse_jobs_csv(csv_bytes(rows))
    record = dataset.jobs[0].record
    assert record.company_name == "Synthetic Company 1"
    assert record.description_preview == "Build synthetic systems, part 1."
    assert dataset.conflicts == ()


def test_conflicting_content_is_reported_and_independent_of_row_order():
    rows = [row(1, title="Zeta"), row(1, title="Alpha", location=""),
            row(1, title="Beta", description="Other.")]
    results = [parse_jobs_csv(csv_bytes(order)) for order in itertools.permutations(rows)]
    assert len({job.content_hash for result in results for job in result.jobs}) == 1
    assert results[0].jobs[0].record.title == "Beta"  # complete, and before "Zeta"
    assert results[0].conflicts == (
        DuplicateConflict((1, 2, 3), ("title", "description"), employer_conflict=False),)
    assert results[0].employer_conflict_count == 0


def test_spellings_of_one_employer_are_compatible():
    dataset = parse_jobs_csv(csv_bytes([row(1, company_name="Acme Ltd."),
                                        row(1, company_name="ACME")]))
    assert dataset.conflicts == ()
    assert dataset.jobs[0].record.company_name == "ACME"


def test_different_employers_are_never_merged():
    rows = [row(1, company_name="Nimbus"), row(1, company_name="Acme"),
            row(1, company_name="")]
    results = [parse_jobs_csv(csv_bytes(order)) for order in (rows, rows[::-1])]
    for dataset in results:
        job = dataset.jobs[0]
        assert job.record.company_name is None
        assert job.conflicting_company_names == ("Acme", "Nimbus")
        assert dataset.conflicts == (DuplicateConflict((1, 2, 3), ("company_name",), True),)
        assert dataset.employer_conflict_count == 1
    assert results[0].jobs[0].content_hash == results[1].jobs[0].content_hash


# --- content hash ------------------------------------------------------------


@pytest.mark.parametrize("change, same", [
    ({"applications_count": "99"}, True),
    ({"job_url": linkedin_url(1) + "/?trk=x"}, True),
    ({"apply_url": ""}, True),
    ({"poster_full_name": "Someone Else"}, True),
    ({"title": " Engineer 1 "}, True),
    ({"title": "Engineer"}, False),
    ({"company_name": ""}, False),
    ({"location": "Elsewhere"}, False),
    ({"experience_level": ""}, False),
    ({"work_type": "Contract"}, False),
    ({"job_classification": "Other"}, False),
    ({"description": "Changed."}, False),
])
def test_content_hash_covers_exactly_the_evaluation_relevant_fields(change, same):
    before, after = (parse_jobs_csv(csv_bytes([r])).jobs[0].content_hash
                     for r in (row(1), row(1, **change)))
    assert (before == after) is same


def test_content_hash_separates_fields_and_missing_values():
    url = linkedin_url(1)
    records = [JobRecord(job_url=url, title="a"), JobRecord(job_url=url, location="a"),
               JobRecord(job_url=url)]
    assert len({content_hash(record) for record in records}) == 3
    assert content_hash(records[2]) != content_hash(records[2], ["A", "B"])
