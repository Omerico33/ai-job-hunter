"""Command line interface of the legacy exclusion import.

Usage::

    python -m job_hunter.import_legacy_exclusions FILE \\
        --start-date YYYY-MM-DD --end-date YYYY-MM-DD \\
        [--exclusion-months N] [--show-names] [--apply]

Without ``--apply`` this is a dry run that writes nothing. The database is
taken from ``DATABASE_URL`` and must already be migrated.

The exclusion list is private, so entries are reported by position only unless
``--show-names`` is given. Database errors are reported by type only, because
their messages can contain connection details or row contents.

Exit codes: 0 success, 1 conflicts or a failed import, 2 invalid input.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import psycopg

from job_hunter import db, legacy_import_service
from job_hunter.exclusion_service import DEFAULT_EXCLUSION_MONTHS
from job_hunter.legacy_import_service import ConflictKind, ImportPlan, LegacyImportError
from job_hunter.legacy_importer import prepare_legacy_exclusions, read_legacy_companies

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID_INPUT = 2

_CONFLICT_TEXT = {
    ConflictKind.DUPLICATE_NAME: "same normalized name in entries",
    ConflictKind.SAME_COMPANY: "same stored company for entries",
    ConflictKind.AMBIGUOUS_COMPANY: "several stored companies match entry",
    ConflictKind.EXISTING_EXCLUSION: "exclusion from another source exists for entry",
}


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD date") from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m job_hunter.import_legacy_exclusions",
        description="Import the legacy company exclusion list (dry run by default).",
    )
    parser.add_argument("file", type=Path, help="UTF-8 text file, one company per line")
    parser.add_argument("--start-date", type=_parse_date, required=True,
                        help="estimated exclusion date of the first company")
    parser.add_argument("--end-date", type=_parse_date, required=True,
                        help="estimated exclusion date of the last company")
    parser.add_argument("--exclusion-months", type=int, default=DEFAULT_EXCLUSION_MONTHS,
                        help="exclusion duration in calendar months (default: %(default)s)")
    parser.add_argument("--show-names", action="store_true",
                        help="include company names in the conflict report")
    parser.add_argument("--apply", action="store_true",
                        help="write the import (without it, nothing is written)")
    return parser


def format_plan(plan: ImportPlan, *, show_names: bool = False) -> str:
    """Return the counts and the conflicts of a plan as text."""
    lines = [
        f"Entries read:         {len(plan.entries)}",
        f"New companies:        {plan.new_companies}",
        f"New exclusions:       {plan.new_exclusions}",
        f"Previously imported:  {plan.previously_imported}",
        f"Conflicting entries:  {plan.conflicting_entries}",
    ]
    dates_differ = sum(entry.dates_differ for entry in plan.entries)
    if dates_differ:
        lines.append(
            f"Note: {dates_differ} entries were imported before with different dates; "
            "the stored dates are kept."
        )
    # A conflict between several entries is attached to each of them; list it once.
    conflicts = dict.fromkeys(c for entry in plan.entries for c in entry.conflicts)
    if conflicts:
        lines.append("Conflicts to review (entry = position among non-blank lines):")
    for conflict in conflicts:
        text = f"  {_CONFLICT_TEXT[conflict.kind]} {', '.join(map(str, conflict.positions))}"
        if conflict.company_ids:
            text += f"; company_id {', '.join(map(str, conflict.company_ids))}"
        if show_names:
            names = (repr(plan.entries[p - 1].exclusion.name) for p in conflict.positions)
            text += f"; {', '.join(names)}"
        lines.append(text)
    return "\n".join(lines)


def _fail(message: str, exit_code: int) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command and return its exit code."""
    args = _build_parser().parse_args(argv)
    try:
        companies = read_legacy_companies(args.file)
    except UnicodeDecodeError:
        return _fail("the input file is not valid UTF-8.", EXIT_INVALID_INPUT)
    except OSError as exc:
        return _fail(f"cannot read the input file ({exc.strerror}).", EXIT_INVALID_INPUT)
    if args.end_date < args.start_date:
        return _fail("--end-date must not be before --start-date.", EXIT_INVALID_INPUT)
    if args.exclusion_months < 0:
        return _fail("--exclusion-months must not be negative.", EXIT_INVALID_INPUT)
    try:
        exclusions = prepare_legacy_exclusions(
            companies, args.start_date, args.end_date, args.exclusion_months
        )
    except (ValueError, OverflowError):
        # Not echoed: validation messages can contain company names.
        return _fail("the entries or dates are invalid.", EXIT_INVALID_INPUT)

    try:
        with db.connect() as conn:
            plan = legacy_import_service.plan_import(conn, exclusions)
            print("Mode: apply" if args.apply else "Mode: dry run")
            print(format_plan(plan, show_names=args.show_names))
            if plan.conflicting_entries:
                return _fail("resolve the conflicts first; nothing was written.", EXIT_FAILED)
            if args.apply:
                legacy_import_service.apply_import(conn, plan)
    except db.DatabaseConfigurationError as exc:
        return _fail(str(exc), EXIT_INVALID_INPUT)
    except LegacyImportError as exc:
        return _fail(f"{exc} Nothing was written.", EXIT_FAILED)
    except psycopg.errors.UndefinedTable:
        return _fail("the database is not migrated; nothing was written.", EXIT_FAILED)
    except psycopg.Error as exc:
        return _fail(f"database error ({type(exc).__name__}); the import did not complete.",
                     EXIT_FAILED)

    print("Import committed." if args.apply else "Nothing was written. Use --apply to import.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
