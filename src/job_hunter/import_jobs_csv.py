"""Command line interface of the jobs CSV import.

Usage::

    python -m job_hunter.import_jobs_csv FILE [--source NAME] [--max-listed N] [--apply]

Without ``--apply`` this is a dry run that writes nothing. The database is
taken from ``DATABASE_URL`` and must already be migrated.

The output contains counts, row numbers, and column names, never cell contents.
Database errors are reported by type only, because their messages can contain
connection details or row contents.

If the connection is lost during the commit, the outcome is unknown and reported
as such; see ``docs/csv_import.md`` for the recovery.

Exit codes: 0 success, 1 a refused or failed import (or an unknown outcome),
2 invalid input.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg

from job_hunter import csv_import_service, db
from job_hunter.csv_import_service import DEFAULT_SOURCE, CsvImportError, ImportSummary
from job_hunter.job_csv import (
    CsvProblem,
    CsvValidationError,
    JobDataset,
    ProblemKind,
    parse_jobs_csv,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID_INPUT = 2

_PROBLEM_TEXT = {
    ProblemKind.FILE_TOO_LARGE: "the file is too large",
    ProblemKind.NOT_UTF8: "the file is not valid UTF-8",
    ProblemKind.MALFORMED_CSV: "malformed CSV; the rest of the file was not read",
    ProblemKind.DUPLICATE_COLUMN: "the column occurs more than once",
    ProblemKind.MISSING_COLUMN: "the column is missing",
    ProblemKind.NO_ROWS: "the file contains no jobs",
    ProblemKind.WRONG_FIELD_COUNT: "the number of fields differs from the header",
    ProblemKind.NUL_CHARACTER: "the value contains a NUL character",
    ProblemKind.MISSING_VALUE: "the value is missing",
    ProblemKind.INVALID_URL: "the value is not an http(s) URL",
}


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise ValueError
    return number


def _source_name(value: str) -> str:
    csv_import_service.validate_source(value)
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m job_hunter.import_jobs_csv",
        description="Import a jobs CSV file (dry run by default).",
    )
    parser.add_argument("file", type=Path, help="UTF-8 CSV file with a header row")
    parser.add_argument("--source", type=_source_name, default=DEFAULT_SOURCE,
                        help="CSV source whose active dataset is replaced (default: %(default)s)")
    parser.add_argument("--max-listed", type=_non_negative, default=20, metavar="N",
                        help="list at most N problems or conflicts (default: %(default)s)")
    parser.add_argument("--apply", action="store_true",
                        help="write the import (without it, nothing is written)")
    return parser


def _limited(lines: Sequence[str], limit: int) -> list[str]:
    shown = list(lines[:limit])
    if len(lines) > limit:
        shown.append(f"  ... and {len(lines) - limit} more (see --max-listed)")
    return shown


def _problem_line(problem: CsvProblem) -> str:
    place = [f"row {problem.row}"] if problem.row is not None else []
    if problem.column is not None:
        place.append(f"column {problem.column}")
    return f"  {', '.join(place) or 'file'}: {_PROBLEM_TEXT[problem.kind]}"


def format_problems(error: CsvValidationError, limit: int) -> str:
    """Return the validation problems as text."""
    lines = [f"Validation problems: {len(error.problems)}"]
    return "\n".join(lines + _limited([_problem_line(p) for p in error.problems], limit))


def format_dataset(dataset: JobDataset, limit: int) -> str:
    """Return the file statistics and the duplicate conflicts as text."""
    lines = [
        f"File SHA-256:            {dataset.file_sha256}",
        f"Rows read:               {dataset.row_count}",
        f"Distinct jobs:           {len(dataset.jobs)}",
        f"Duplicate rows:          {dataset.duplicate_row_count}",
        f"Jobs without company:    {dataset.missing_count('company_name')}",
        f"Jobs without title:      {dataset.missing_count('title')}",
        f"Jobs without apply URL:  {dataset.missing_count('apply_url')}",
        f"Conflicting duplicates:  {len(dataset.conflicts)}"
        f" ({dataset.employer_conflict_count} name different employers)",
    ]
    if dataset.invalid_apply_url_count:
        lines.append(
            f"Note: {dataset.invalid_apply_url_count} apply URLs are not http(s) URLs."
        )
    if dataset.ignored_column_count:
        lines.append(f"Note: {dataset.ignored_column_count} unknown columns are ignored.")
    # Employer conflicts first: they need a decision, the others are informative.
    ordered = sorted(dataset.conflicts, key=lambda c: not c.employer_conflict)
    lines += _limited(
        [f"  rows {', '.join(map(str, c.rows))} differ in {', '.join(c.columns)}"
         for c in ordered],
        limit,
    )
    return "\n".join(lines)


def format_summary(summary: ImportSummary) -> str:
    """Return the effect of the import as text."""
    if summary.already_active:
        return "This file is already the active dataset; there is nothing to do."
    lines = [
        f"New jobs:                {summary.new_jobs}",
        f"Changed content:         {summary.changed_jobs}",
        f"Changed metadata only:   {summary.metadata_only_jobs}",
        f"Unchanged jobs:          {summary.unchanged_jobs}",
        f"Returning jobs:          {summary.returning_jobs}",
        f"No longer active:        {summary.deactivated_jobs}",
        f"Employer changed:        {summary.employer_changed_jobs}",
    ]
    if summary.reactivated:
        lines.append("Note: this file was imported before; its dataset is reactivated.")
    return "\n".join(lines)


def _fail(message: str, exit_code: int) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command and return its exit code."""
    args = _build_parser().parse_args(argv)
    try:
        data = args.file.read_bytes()
    except OSError as exc:
        return _fail(f"cannot read the input file ({exc.strerror}).", EXIT_INVALID_INPUT)
    try:
        dataset = parse_jobs_csv(data)
    except CsvValidationError as exc:
        print(format_problems(exc, args.max_listed), file=sys.stderr)
        return _fail("the file is invalid; nothing was written.", EXIT_INVALID_INPUT)

    print("Mode: apply" if args.apply else "Mode: dry run")
    print(format_dataset(dataset, args.max_listed))
    summary = None
    try:
        with db.connect() as conn:
            if args.apply:
                # This block commits, not apply_import: an error with a summary
                # is an error of the commit.
                with conn.transaction():
                    summary = csv_import_service.apply_import(conn, dataset, args.source)
            else:
                summary = csv_import_service.plan_import(conn, dataset, args.source)
    except db.DatabaseConfigurationError as exc:
        return _fail(str(exc), EXIT_INVALID_INPUT)
    except CsvImportError as exc:
        return _fail(f"{exc} Nothing was written.", EXIT_FAILED)
    except psycopg.errors.UndefinedTable:
        return _fail("the database is not migrated; nothing was written.", EXIT_FAILED)
    except psycopg.Error as exc:
        error = f"database error ({type(exc).__name__})"
        if args.apply and summary is not None and not summary.already_active:
            return _fail(
                f"{error} during the commit; it is unknown whether the import was saved. "
                "It was saved either completely or not at all. Run the same command "
                "without --apply to check; repeating it with --apply is safe.",
                EXIT_FAILED,
            )
        return _fail(f"{error}; nothing was written.", EXIT_FAILED)

    print(format_summary(summary))  # after the commit
    if not args.apply:
        print("Nothing was written. Use --apply to import.")
    elif not summary.already_active:
        print("Import committed.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
