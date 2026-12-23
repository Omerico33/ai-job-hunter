"""Command line interface of the job pre-screening.

Usage::

    python -m job_hunter.prescreen_jobs [--source NAME] [--role-policy FILE]

Reads the active CSV dataset and reports how many jobs the deterministic rules
filter. It never writes to the database, which is taken from ``DATABASE_URL``.

The output contains only counts, never company names or job titles. Database
errors are reported by type only, because their messages can contain connection
details.

Exit codes: 0 success, 1 failed, 2 invalid input.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path

import psycopg
from pydantic import ValidationError

from job_hunter import csv_import_service, db, job_screening
from job_hunter.clock import operational_today
from job_hunter.company_matching import EmployerMatchKind
from job_hunter.csv_import_service import DEFAULT_SOURCE
from job_hunter.job_screening import NoActiveDatasetError, ScreeningReport
from job_hunter.role_screening import DEFAULT_ROLE_POLICY, RoleRejection, RoleScreeningPolicy

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID_INPUT = 2

_EMPLOYER_TEXT = {
    EmployerMatchKind.RESOLVED: "Explicitly resolved",
    EmployerMatchKind.NAME_MATCH: "Unique name match (provisional)",
    EmployerMatchKind.UNKNOWN: "Unresolved: unknown company",
    EmployerMatchKind.MISSING: "Unresolved: no employer name",
    EmployerMatchKind.AMBIGUOUS: "Unresolved: several companies match",
    EmployerMatchKind.CONFLICTING: "Unresolved: conflicting names",
}


def _source_name(value: str) -> str:
    csv_import_service.validate_source(value)
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m job_hunter.prescreen_jobs",
        description="Report the deterministic pre-screening of the active jobs (read-only).",
    )
    parser.add_argument("--source", type=_source_name, default=DEFAULT_SOURCE,
                        help="CSV source whose active dataset is screened (default: %(default)s)")
    parser.add_argument("--role-policy", type=Path, metavar="FILE",
                        help="JSON file that replaces lists of the default title policy")
    return parser


def format_report(report: ScreeningReport, source: str) -> str:
    """Return the totals as text."""
    roles = report.role_rejection_counts()
    lines = [
        f"Source:                                {source}",
        f"Exclusions evaluated on:               {report.as_of.isoformat()}",
        "",
        f"Active jobs examined:                  {report.examined_jobs}",
        f"Filtered by active company exclusions: {report.excluded_employer_jobs}",
        f"Clearly out-of-scope roles:            {report.out_of_scope_jobs}"
        f" ({roles[RoleRejection.NON_DEVELOPMENT]} non-development,"
        f" {roles[RoleRejection.MANAGERIAL]} managerial)",
        f"Counted in both lines above:           {report.overlapping_jobs}",
        f"Filtered in total:                     {report.filtered_jobs}",
        f"Retained for further examination:      {report.retained_jobs}",
        "",
        f"{'Employer identity':<38} {'examined':>8} {'retained':>8}",
    ]
    examined = report.employer_counts()
    retained = report.employer_counts(retained_only=True)
    lines += [f"{text:<38} {examined[kind]:>8} {retained[kind]:>8}"
              for kind, text in _EMPLOYER_TEXT.items()]
    lines += [
        f"{'Unresolved in total':<38} {report.unresolved_employer_jobs():>8}"
        f" {report.unresolved_employer_jobs(retained_only=True):>8}",
        "Unresolved, retained, and possibly an excluded company: "
        f"{report.possibly_excluded_retained_jobs}",
    ]
    return "\n".join(lines)


def _fail(message: str, exit_code: int) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return exit_code


def main(
    argv: Sequence[str] | None = None, *, today: Callable[[], date] = operational_today
) -> int:
    """Run the command and return its exit code. ``today`` is replaced in tests."""
    args = _build_parser().parse_args(argv)
    policy = DEFAULT_ROLE_POLICY
    if args.role_policy is not None:
        try:
            policy = RoleScreeningPolicy.model_validate_json(args.role_policy.read_bytes())
        except OSError as exc:
            return _fail(f"cannot read the role policy ({exc.strerror}).", EXIT_INVALID_INPUT)
        except ValidationError as exc:
            problems = "; ".join(
                ": ".join(filter(None, [".".join(map(str, error["loc"])), error["msg"]]))
                for error in exc.errors(include_input=False, include_url=False)
            )
            return _fail(f"invalid role policy: {problems}", EXIT_INVALID_INPUT)

    started = time.perf_counter()
    try:
        with db.connect() as conn:
            report = job_screening.screen_active_jobs(
                conn, args.source, as_of=today(), role_policy=policy)
    except db.DatabaseConfigurationError as exc:
        return _fail(str(exc), EXIT_INVALID_INPUT)
    except NoActiveDatasetError as exc:
        return _fail(str(exc), EXIT_FAILED)
    except psycopg.errors.UndefinedTable:
        return _fail("the database is not migrated.", EXIT_FAILED)
    except psycopg.Error as exc:
        return _fail(f"database error ({type(exc).__name__}).", EXIT_FAILED)
    elapsed = time.perf_counter() - started

    print(format_report(report, args.source))
    print(f"\nExecution time: {elapsed:.2f} s, including the database connection")
    print("Nothing was written.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
