"""Parsing and validation of a jobs CSV file into a deduplicated dataset.

``parse_jobs_csv`` takes the bytes of a file, so it does not matter whether they
came from a local file, an upload, or a download. It uses no database.

A file is accepted as a whole or not at all: ``CsvValidationError`` lists every
problem found. Problems and conflicts are described by row number and column
name only, never by cell contents. Rows are numbered from 1, excluding the
header and blank lines; a quoted value may span lines, so this is not
necessarily the line number.

Only the job URL is mandatory. No job is judged here: missing or unusual
values are kept as they are for later stages.

Duplicate rows are rows with the same job identity (see
``job_hunter.job_identity``), never rows that merely look alike. They become
one job:

* The most complete row wins (ties: the smallest by text, so the order of rows
  in the file does not matter); values it lacks are taken from the next ones.
* If the rows name different employers (compared after normalization), none is
  chosen: ``company_name`` is empty and ``conflicting_company_names`` lists all.
* Every job whose rows disagree is listed in ``JobDataset.conflicts``.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum
from functools import cached_property

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from job_hunter.company_utils import normalize_company_name
from job_hunter.job_identity import (
    InvalidJobUrlError,
    JobIdentity,
    canonicalize_url,
    identify_job_url,
)

# Increase when a change to parsing, identity, or duplicate rules can change
# the result for an unchanged file. The file can then be imported again.
INGESTION_VERSION = 1

# Part of every content hash. Increasing it marks all jobs as changed. Increase
# INGESTION_VERSION as well: otherwise importing the active file again is a
# no-op, and its jobs keep hashes of the old version.
CONTENT_HASH_VERSION = 1

MAX_FILE_BYTES = 100 * 1024 * 1024

# CSV column -> JobRecord field.
COLUMNS = {
    "title": "title",
    "company_name": "company_name",
    "location": "location",
    "experience_level": "experience_level",
    "work_type": "work_type",
    "job_classification": "job_classification",
    "applications_count": "applications_count",
    "job_url": "job_url",
    "apply_url": "apply_url",
    "description": "description_preview",
}
_COLUMN_OF_FIELD = {field: column for column, field in COLUMNS.items()}

# Personal data about recruiters: recognized, never read into a record.
IGNORED_COLUMNS = frozenset({"poster_full_name", "poster_profile_url"})

# A change to one of these makes a job's content "changed". The number of
# applications and the URLs vary without the job itself changing.
CONTENT_FIELDS = (
    "title",
    "company_name",
    "location",
    "experience_level",
    "work_type",
    "job_classification",
    "description_preview",
)
VOLATILE_FIELDS = ("applications_count", "job_url", "apply_url")


class ProblemKind(str, Enum):
    """Why a file is not acceptable."""

    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    NOT_UTF8 = "NOT_UTF8"
    MALFORMED_CSV = "MALFORMED_CSV"
    DUPLICATE_COLUMN = "DUPLICATE_COLUMN"
    MISSING_COLUMN = "MISSING_COLUMN"
    NO_ROWS = "NO_ROWS"
    WRONG_FIELD_COUNT = "WRONG_FIELD_COUNT"
    NUL_CHARACTER = "NUL_CHARACTER"
    MISSING_VALUE = "MISSING_VALUE"
    INVALID_URL = "INVALID_URL"


@dataclass(frozen=True)
class CsvProblem:
    """One problem; ``row`` and ``column`` are None if they do not apply."""

    kind: ProblemKind
    row: int | None = None
    column: str | None = None


class CsvValidationError(ValueError):
    """The file is not acceptable. Contains no cell contents."""

    def __init__(self, problems: Sequence[CsvProblem]) -> None:
        self.problems = tuple(problems)
        super().__init__(f"The CSV file has {len(self.problems)} validation problem(s).")


class JobRecord(BaseModel):
    """The validated data of one job. Blank values are None."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    job_url: str
    title: str | None = None
    company_name: str | None = None
    location: str | None = None
    experience_level: str | None = None
    work_type: str | None = None
    job_classification: str | None = None
    applications_count: str | None = None
    apply_url: str | None = None
    description_preview: str | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _clean(cls, value: object) -> object:
        if isinstance(value, str):
            if "\x00" in value:  # PostgreSQL cannot store it
                raise PydanticCustomError(ProblemKind.NUL_CHARACTER.value, "NUL character")
            return value.strip() or None
        return value

    @field_validator("job_url", mode="before")
    @classmethod
    def _check_job_url(cls, value: object) -> object:
        # "before" validators run last to first: _clean has not run yet.
        if value is None or (isinstance(value, str) and not value.strip()):
            raise PydanticCustomError(ProblemKind.MISSING_VALUE.value, "missing value")
        return value

    @field_validator("job_url")
    @classmethod
    def _check_job_url_format(cls, value: str) -> str:
        try:
            canonicalize_url(value)
        except InvalidJobUrlError:
            raise PydanticCustomError(ProblemKind.INVALID_URL.value, "invalid URL") from None
        return value


@dataclass(frozen=True)
class DatasetJob:
    """One job of a dataset, after combining its duplicate rows."""

    identity: JobIdentity
    record: JobRecord
    row_number: int  # the first row describing the job
    conflicting_company_names: tuple[str, ...] | None = None

    @cached_property
    def content_hash(self) -> str:
        return content_hash(self.record, self.conflicting_company_names)


@dataclass(frozen=True)
class DuplicateConflict:
    """Rows with the same identity but different data."""

    rows: tuple[int, ...]
    columns: tuple[str, ...]
    employer_conflict: bool


@dataclass(frozen=True)
class JobDataset:
    """The validated, deduplicated contents of a CSV file, in file order."""

    file_sha256: str
    file_size_bytes: int
    row_count: int
    jobs: tuple[DatasetJob, ...]
    conflicts: tuple[DuplicateConflict, ...] = ()
    ignored_column_count: int = 0  # neither used nor known (see IGNORED_COLUMNS)
    invalid_apply_url_count: int = 0  # stored unchanged

    @property
    def duplicate_row_count(self) -> int:
        return self.row_count - len(self.jobs)

    @property
    def employer_conflict_count(self) -> int:
        return sum(conflict.employer_conflict for conflict in self.conflicts)

    def missing_count(self, field: str) -> int:
        """Return the number of jobs without a value for a ``JobRecord`` field."""
        return sum(getattr(job.record, field) is None for job in self.jobs)


def content_hash(
    record: JobRecord, conflicting_company_names: Iterable[str] | None = None
) -> str:
    """Return the SHA-256 that identifies the evaluation-relevant content of a job."""
    names = None if conflicting_company_names is None else list(conflicting_company_names)
    values = [CONTENT_HASH_VERSION, names, *(getattr(record, f) for f in CONTENT_FIELDS)]
    return hashlib.sha256(json.dumps(values).encode("ascii")).hexdigest()


# --- duplicates --------------------------------------------------------------


def _preference_key(record: JobRecord) -> tuple:
    values = [getattr(record, field) or "" for field in (*CONTENT_FIELDS, *VOLATILE_FIELDS)]
    return (-sum(map(bool, values)), values)


def _combine(
    identity: JobIdentity, rows: Sequence[tuple[int, JobRecord]]
) -> tuple[DatasetJob, DuplicateConflict | None]:
    first_row = rows[0][0]
    if len(rows) == 1:
        return DatasetJob(identity, rows[0][1], first_row), None

    records = sorted((record for _row, record in rows), key=_preference_key)
    combined: dict[str, str | None] = {}
    differing = []
    for field in _COLUMN_OF_FIELD:
        values = list(dict.fromkeys(
            value for record in records if (value := getattr(record, field)) is not None
        ))
        combined[field] = values[0] if values else None
        # job_url and applications_count vary between sightings of one job.
        if len(values) > 1 and field not in ("company_name", "job_url", "applications_count"):
            differing.append(field)

    # Different spellings of one employer are not a conflict.
    employers: dict[str, str] = {}
    for record in records:
        if record.company_name is not None:
            employers.setdefault(normalize_company_name(record.company_name), record.company_name)
    conflicting_names = None
    if len(employers) > 1:
        differing.append("company_name")
        combined["company_name"] = None
        conflicting_names = tuple(name for _key, name in sorted(employers.items()))

    job = DatasetJob(identity, JobRecord(**combined), first_row, conflicting_names)
    if not differing:
        return job, None
    return job, DuplicateConflict(
        rows=tuple(row for row, _record in rows),
        columns=tuple(column for column, field in COLUMNS.items() if field in differing),
        employer_conflict=conflicting_names is not None,
    )


# --- parsing -----------------------------------------------------------------


def _decode(data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise CsvValidationError([CsvProblem(ProblemKind.FILE_TOO_LARGE)])
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Not chained: the original error holds the file contents.
        pass
    raise CsvValidationError([CsvProblem(ProblemKind.NOT_UTF8)])


def _column_positions(header: Sequence[str]) -> tuple[dict[str, int], int]:
    """Return the position of each used column and the number of unknown columns."""
    names = [name.strip() for name in header]
    known = COLUMNS.keys() | IGNORED_COLUMNS
    problems = [CsvProblem(ProblemKind.DUPLICATE_COLUMN, column=name)
                for name in sorted(known) if names.count(name) > 1]
    problems += [CsvProblem(ProblemKind.MISSING_COLUMN, column=name)
                 for name in COLUMNS if name not in names]
    if problems:
        raise CsvValidationError(problems)
    return {name: names.index(name) for name in COLUMNS}, sum(n not in known for n in names)


def _is_http_url(url: str) -> bool:
    try:
        canonicalize_url(url)
    except InvalidJobUrlError:
        return False
    return True


def parse_jobs_csv(data: bytes) -> JobDataset:
    """Validate a UTF-8 CSV file (with or without BOM) and combine duplicate rows.

    Columns are found by name, in any order. Unknown columns are ignored but
    counted.

    Raises:
        CsvValidationError: with every problem that could be found.
    """
    reader = csv.reader(io.StringIO(_decode(data), newline=""), strict=True)
    problems: list[CsvProblem] = []
    records: list[tuple[int, JobRecord]] = []
    row_number = 0
    unknown_columns = 0
    try:
        header = next((row for row in reader if row), None)
        if header is None:
            raise CsvValidationError([CsvProblem(ProblemKind.NO_ROWS)])
        positions, unknown_columns = _column_positions(header)
        for row in reader:
            if not row:  # a blank line
                continue
            row_number += 1
            if len(row) != len(header):
                problems.append(CsvProblem(ProblemKind.WRONG_FIELD_COUNT, row_number))
                continue
            values = {COLUMNS[name]: row[index] for name, index in positions.items()}
            try:
                records.append((row_number, JobRecord(**values)))
            except ValidationError as exc:
                problems += [
                    CsvProblem(ProblemKind(error["type"]), row_number,
                               _COLUMN_OF_FIELD[str(error["loc"][0])])
                    for error in exc.errors(include_input=False, include_url=False)
                ]
    except csv.Error:
        # E.g. an unterminated quote in a truncated file. Parsing cannot go on.
        problems.append(CsvProblem(ProblemKind.MALFORMED_CSV, row_number + 1))
    if not problems and not records:
        problems.append(CsvProblem(ProblemKind.NO_ROWS))
    if problems:
        raise CsvValidationError(problems)

    rows_by_identity: dict[JobIdentity, list[tuple[int, JobRecord]]] = {}
    for number, record in records:
        rows_by_identity.setdefault(identify_job_url(record.job_url), []).append((number, record))
    combined = [_combine(identity, rows) for identity, rows in rows_by_identity.items()]
    return JobDataset(
        file_sha256=hashlib.sha256(data).hexdigest(),
        file_size_bytes=len(data),
        row_count=len(records),
        jobs=tuple(job for job, _conflict in combined),
        conflicts=tuple(conflict for _job, conflict in combined if conflict is not None),
        ignored_column_count=unknown_columns,
        invalid_apply_url_count=sum(
            job.record.apply_url is not None and not _is_http_url(job.record.apply_url)
            for job, _conflict in combined
        ),
    )
