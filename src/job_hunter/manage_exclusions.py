"""Command line interface of manual company exclusion management.

Usage::

    python -m job_hunter.manage_exclusions add --name "Acme Ltd."
    python -m job_hunter.manage_exclusions --help

See docs/manual_exclusions.md. The database is taken from ``DATABASE_URL`` and
must already be migrated. The current date always comes from the operational
clock (Asia/Jerusalem); there is deliberately no option to override it.

The output contains company names, which are private: do not run this where
logs are public. Database errors are reported by type only, because their
messages can contain connection details or row contents.

Exit codes: 0 success (including "nothing to change"), 1 the request was
refused or failed, 2 invalid input.
"""

from __future__ import annotations

import argparse
import io
import sys
from collections.abc import Callable, Sequence
from datetime import date

import psycopg

from job_hunter import config, db
from job_hunter import manual_exclusion_service as service
from job_hunter.clock import operational_today
from job_hunter.company_repository import Company, CompanyExclusion
from job_hunter.exclusion_service import ExclusionError
from job_hunter.manual_exclusion_service import (
    AliasConflictError,
    AmbiguousCompanyError,
    CompanyRef,
    ExclusionEnd,
    ManualChange,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID_INPUT = 2


# --- arguments ---------------------------------------------------------------


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD date") from None


def _add_company_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--name", help="company name or alias")
    group.add_argument("--company-id", type=int, help="ID of an existing company")


def _add_period_options(parser: argparse.ArgumentParser, *, default_end: str) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--months", type=int,
                       help=f"duration in calendar months from the application date ({default_end})")
    group.add_argument("--until", type=_parse_date, metavar="YYYY-MM-DD",
                       help="first day on which the company is eligible again")
    group.add_argument("--indefinite", action="store_true", help="never expires")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m job_hunter.manage_exclusions",
        description="Manage company exclusions.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=text, description=text, allow_abbrev=False)

    add = command("add", "Exclude a company; an unknown name creates the company.")
    _add_company_options(add)
    add.add_argument("--applied-on", type=_parse_date, metavar="YYYY-MM-DD",
                     help="actual application date (default: today)")
    _add_period_options(
        add, default_end=f"default: ${config.EXCLUSION_MONTHS_ENV_VAR}, or "
                         f"{config.DEFAULT_EXCLUSION_MONTHS}")
    add.add_argument("--reason", help="reason stored with the exclusion")

    remove = command("remove", "End an exclusion today; its record and history are kept.")
    _add_company_options(remove)

    edit = command("edit", "Change an existing exclusion; other fields keep their values.")
    _add_company_options(edit)
    edit.add_argument("--applied-on", type=_parse_date, metavar="YYYY-MM-DD",
                      help="corrected application date (does not move the end date)")
    _add_period_options(edit, default_end="default: keep the end date")
    reason = edit.add_mutually_exclusive_group()
    reason.add_argument("--reason", help="new reason")
    reason.add_argument("--clear-reason", action="store_true", help="delete the reason")

    for changing in (add, remove, edit):
        changing.add_argument("--note", help="explanation stored in the history only")

    listing = command("list", "List active exclusions.")
    listing.add_argument("--include-expired", action="store_true",
                         help="list every record, whether or not it is active")

    find = command("find", "Find companies by exact normalized name or alias, or by ID.")
    _add_company_options(find)

    alias = command("add-alias", "Register an alternative name for an existing company.")
    _add_company_options(alias)
    alias.add_argument("--alias", required=True, help="the alternative name")
    alias.add_argument("--allow-shared", action="store_true",
                       help="accept an alias that also identifies another company")
    return parser


def _exclusion_end(args: argparse.Namespace) -> ExclusionEnd | None:
    if args.months is None and args.until is None and not args.indefinite:
        return None
    return ExclusionEnd(months=args.months, until=args.until, indefinite=args.indefinite)


# --- output ------------------------------------------------------------------


def _make_output_encoding_safe() -> None:
    """Escape characters that the terminal cannot encode instead of raising.

    Results are printed after the commit, so a failing print would report a
    saved change as an error.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def _format_company(company: Company) -> str:
    return f"[{company.company_id}] {company.name}"


def _format_exclusion(exclusion: CompanyExclusion | None, today: date) -> str:
    if exclusion is None:
        return "never excluded"
    if exclusion.is_active(today):
        state = "excluded"
    elif exclusion.is_expired(today) or exclusion.excluded_until == exclusion.excluded_at:
        state = "ended"
    else:
        state = "scheduled"
    text = f"{state}: {exclusion.excluded_at.isoformat()}"
    if exclusion.excluded_at_is_estimated:
        text += " (estimated)"
    if exclusion.excluded_until is None:
        text += ", indefinite"
    else:
        text += f" until {exclusion.excluded_until.isoformat()}"
    if exclusion.reason is not None:
        text += f"; reason: {' '.join(exclusion.reason.split())}"
    return text


def _print_change(result: ManualChange, done: str, unchanged: str, today: date) -> None:
    print(done if result.change.changed else unchanged)
    note = " (new company)" if result.company_created else ""
    print(f"{_format_company(result.company)}{note}")
    print(f"  {_format_exclusion(result.change.exclusion, today)}")


def _warn_if_expired(result: ManualChange, today: date) -> None:
    exclusion = result.change.exclusion
    if exclusion is not None and exclusion.is_expired(today):
        print("Warning: this exclusion has already expired; the company is currently "
              "eligible.", file=sys.stderr)


# --- commands ----------------------------------------------------------------


def _run(
    conn: psycopg.Connection, args: argparse.Namespace, ref: CompanyRef | None,
    today: date, default_months: int,
) -> None:
    if ref is None:  # only "list" has no company options
        records = service.list_exclusions(
            conn, as_of=today, include_inactive=args.include_expired)
        for company, exclusion in records:
            print(f"{_format_company(company)}  {_format_exclusion(exclusion, today)}")
        print(f"Total: {len(records)}")
    elif args.command == "add":
        result = service.add(
            conn, ref, as_of=today, excluded_at=args.applied_on, end=_exclusion_end(args),
            default_months=default_months, reason=args.reason, note=args.note)
        _print_change(result, "Exclusion added.",
                      "This exclusion already exists; nothing was changed.", today)
        _warn_if_expired(result, today)
    elif args.command == "remove":
        result = service.remove(conn, ref, as_of=today, note=args.note)
        _print_change(result, "Exclusion removed.",
                      "The exclusion had already ended; nothing was changed.", today)
    elif args.command == "edit":
        result = service.edit(
            conn, ref, as_of=today, excluded_at=args.applied_on, end=_exclusion_end(args),
            reason=args.reason, clear_reason=args.clear_reason, note=args.note)
        _print_change(result, "Exclusion edited.",
                      "The exclusion already has these values; nothing was changed.", today)
        _warn_if_expired(result, today)
    elif args.command == "add-alias":
        alias = service.add_alias(conn, ref, args.alias, allow_shared=args.allow_shared)
        print("Alias added." if alias.added
              else "The company already has this name; nothing was changed.")
        print(_format_company(alias.company))
    else:
        found = service.find(conn, ref)
        for details in found:
            print(_format_company(details.company))
            if details.aliases:
                print(f"  aliases: {', '.join(a.alias for a in details.aliases)}")
            print(f"  {_format_exclusion(details.exclusion, today)}")
        if not found:
            print("No matching company.")


def _fail(message: str, exit_code: int) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return exit_code


def main(
    argv: Sequence[str] | None = None, *, today: Callable[[], date] = operational_today
) -> int:
    """Run the command and return its exit code. ``today`` is replaced in tests."""
    _make_output_encoding_safe()
    args = _build_parser().parse_args(argv)
    try:
        ref = None
        if args.command != "list":
            ref = CompanyRef(name=args.name, company_id=args.company_id)
        # Only "add" uses the setting; a bad value must not block the others.
        default_months = (config.get_default_exclusion_months() if args.command == "add"
                          else config.DEFAULT_EXCLUSION_MONTHS)
        with db.connect() as conn:
            _run(conn, args, ref, today(), default_months)
    except (AmbiguousCompanyError, AliasConflictError) as exc:
        _fail(str(exc), EXIT_FAILED)
        for company in exc.companies:
            print(f"  {_format_company(company)}", file=sys.stderr)
        return EXIT_FAILED
    except ExclusionError as exc:
        return _fail(str(exc), EXIT_FAILED)
    except (ValueError, db.DatabaseConfigurationError) as exc:
        return _fail(str(exc), EXIT_INVALID_INPUT)
    except psycopg.errors.UndefinedTable:
        return _fail("the database is not migrated.", EXIT_FAILED)
    except psycopg.Error as exc:
        return _fail(f"database error ({type(exc).__name__}); check the state with find "
                     "before trying again.", EXIT_FAILED)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
