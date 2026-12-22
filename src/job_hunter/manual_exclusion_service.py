"""Manual company exclusion management, independent of any user interface.

This layer turns a person's request ("exclude Acme, I applied on ...") into
operations of ``job_hunter.exclusion_service``. It adds what those operations
do not cover: finding or creating the company, default dates, partial edits,
and deciding what a repeated request means. Every change is recorded with
source MANUAL.

Company selection (``CompanyRef``): by ID, or by a name that is compared with
normalized names and aliases. A name matching several companies is never
resolved here; ``AmbiguousCompanyError`` lists the candidates and the caller
selects one by ID.

Transactions: each operation runs in ``conn.transaction()``, so creating a
company, its exclusion, and the history event succeed or fail together. Inside
a caller's open transaction this is a savepoint, and the final commit is the
caller's decision (as in ``exclusion_service``).

Concurrency: a write that selects by name first locks company names and
aliases, so two sessions cannot both create the same unknown company. The
company row is then locked before its exclusion is read. This is the lock order
of the legacy import, so the two cannot deadlock each other.

Time: ``as_of`` is always passed in. Production callers pass
``clock.operational_today()``.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import date

import psycopg

from job_hunter import company_repository as repo
from job_hunter import exclusion_service
from job_hunter.company_repository import (
    Company,
    CompanyAlias,
    CompanyExclusion,
    ExclusionSource,
)
from job_hunter.company_utils import normalize_company_name
from job_hunter.date_utils import add_calendar_months
from job_hunter.exclusion_service import (
    DEFAULT_EXCLUSION_MONTHS,
    ActiveExclusionError,
    CompanyNotFoundError,
    ExclusionChange,
    ExclusionError,
    ExclusionNotFoundError,
)


class AmbiguousCompanyError(ExclusionError):
    """Several companies match the name; one must be selected by ID."""

    def __init__(self, companies: list[Company]) -> None:
        super().__init__("Several companies match this name; select one by company ID.")
        self.companies = tuple(companies)


class AliasConflictError(ExclusionError):
    """The alias already identifies other companies."""

    def __init__(self, companies: list[Company]) -> None:
        super().__init__("This alias already identifies another company.")
        self.companies = tuple(companies)


@dataclass(frozen=True)
class CompanyRef:
    """How a person selects a company: exactly one of a name and an ID.

    Raises:
        ValueError: neither or both are given, or the value is unusable.
    """

    name: str | None = None
    company_id: int | None = None

    def __post_init__(self) -> None:
        if (self.name is None) == (self.company_id is None):
            raise ValueError("Select a company by either name or company ID.")
        if self.name is not None:
            _clean_name(self.name)
        elif self.company_id is not None and self.company_id < 1:
            raise ValueError("A company ID must be positive.")


@dataclass(frozen=True)
class ExclusionEnd:
    """When an exclusion ends: after ``months``, on ``until``, or never.

    Exactly one of the three must be given. ``until`` is the first day on which
    the company is eligible again.
    """

    months: int | None = None
    until: date | None = None
    indefinite: bool = False

    def __post_init__(self) -> None:
        if (self.months is not None) + (self.until is not None) + self.indefinite != 1:
            raise ValueError("Specify exactly one of months, an end date, and indefinite.")
        if self.months is not None and self.months < 1:
            raise ValueError("The exclusion duration must be at least one month.")

    def resolve(self, excluded_at: date) -> date | None:
        """Return ``excluded_until`` for a start date (None if indefinite)."""
        if self.months is None:
            return self.until
        try:
            return add_calendar_months(excluded_at, self.months)
        except (ValueError, OverflowError):
            raise ValueError("The exclusion duration is too long.") from None


@dataclass(frozen=True)
class ManualChange:
    """The outcome of ``add``, ``remove`` or ``edit``.

    Attributes:
        company_created: the company was unknown and has been created.
        change: ``change.changed`` is False if nothing had to be written.
    """

    company: Company
    change: ExclusionChange
    company_created: bool = False


@dataclass(frozen=True)
class AliasChange:
    """The outcome of ``add_alias``; ``added`` is False if it was already known."""

    company: Company
    added: bool


@dataclass(frozen=True)
class CompanyDetails:
    """A company with its aliases and its current (or most recent) exclusion."""

    company: Company
    aliases: tuple[CompanyAlias, ...]
    exclusion: CompanyExclusion | None


# --- input checks ------------------------------------------------------------


def _clean_name(name: str) -> str:
    """Return ``name`` with whitespace collapsed; reject empty and invisible content.

    Formatting characters (category Cf), such as the direction marks that come
    with pasted Hebrew text, are invisible but make a name differ from the
    stored one, so the wrong company would be created or excluded.
    """
    cleaned = " ".join(name.split())
    if not cleaned:
        raise ValueError("A company name must not be empty.")
    if any(unicodedata.category(char) == "Cc" for char in cleaned):
        raise ValueError("A company name must not contain control characters.")
    hidden = sorted({f"U+{ord(char):04X}" for char in cleaned
                     if unicodedata.category(char) == "Cf"})
    if hidden:
        raise ValueError(
            f"A company name must not contain invisible characters ({', '.join(hidden)}); "
            "type it instead of pasting it."
        )
    return cleaned


def _check_text(text: str | None, description: str) -> None:
    if text is not None and not text.strip():
        raise ValueError(f"The {description} must not be blank.")


def _check_excluded_at(excluded_at: date | None, as_of: date) -> None:
    # A mistyped future date would leave the company eligible until then.
    if excluded_at is not None and excluded_at > as_of:
        raise ValueError("The application date must not be in the future.")


def _check_period(excluded_at: date, excluded_until: date | None) -> None:
    if excluded_until is not None and excluded_until <= excluded_at:
        raise ValueError("The exclusion must end after it starts.")


# --- company resolution ------------------------------------------------------


def _match(conn: psycopg.Connection, ref: CompanyRef) -> list[Company]:
    if ref.company_id is not None:
        company = repo.get_company(conn, ref.company_id)
        return [] if company is None else [company]
    assert ref.name is not None  # guaranteed by CompanyRef
    return repo.find_companies_by_normalized_name(conn, normalize_company_name(ref.name))


def _lock_identities(conn: psycopg.Connection) -> None:
    row = conn.execute("SELECT current_setting('transaction_isolation')").fetchone()
    if row is None or row[0] != "read committed":
        # Otherwise the snapshot could predate the lock and hide a new company.
        raise ExclusionError("Manual changes must run at READ COMMITTED isolation.")
    repo.lock_company_identities(conn)


def _resolve_for_write(conn: psycopg.Connection, ref: CompanyRef) -> Company | None:
    """Return the one matching company with its row locked, or None if there is none."""
    if ref.name is not None:
        _lock_identities(conn)
    companies = _match(conn, ref)
    if len(companies) > 1:
        raise AmbiguousCompanyError(companies)
    if not companies or not repo.lock_company(conn, companies[0].company_id):
        return None
    return companies[0]


def _require_company(conn: psycopg.Connection, ref: CompanyRef) -> Company:
    company = _resolve_for_write(conn, ref)
    if company is None:
        raise CompanyNotFoundError("No such company.")
    return company


# --- changes -----------------------------------------------------------------


def _contradicts(
    current: CompanyExclusion,
    excluded_at: date | None,
    end: ExclusionEnd | None,
    reason: str | None,
) -> bool:
    """True if an explicitly requested value differs from the current record.

    A duration is measured from the stored start date, so repeating a request
    on a later day does not contradict the record it created.
    """
    return (
        (excluded_at is not None and excluded_at != current.excluded_at)
        or (end is not None and end.resolve(current.excluded_at) != current.excluded_until)
        or (reason is not None and reason != current.reason)
    )


def add(
    conn: psycopg.Connection,
    ref: CompanyRef,
    *,
    as_of: date,
    excluded_at: date | None = None,
    end: ExclusionEnd | None = None,
    default_months: int = DEFAULT_EXCLUSION_MONTHS,
    reason: str | None = None,
    note: str | None = None,
) -> ManualChange:
    """Exclude a company, creating it if the name is unknown.

    A company without a record gets one (history: CREATE); an exclusion that
    has ended is renewed (REEXCLUDE). An exclusion that has not ended is never
    changed: the request is a no-op, or an error if it explicitly asks for
    other dates or another reason.

    Args:
        excluded_at: the actual application date; default ``as_of``.
        end: default ``default_months`` after ``excluded_at``.
        reason: stored with the exclusion.
        note: explains this operation; stored in the history event only.

    Raises:
        ValueError: invalid values, or a renewal starting before the previous
            exclusion ended.
        CompanyNotFoundError: no company has the given ID.
        AmbiguousCompanyError: several companies match the name.
        ActiveExclusionError: see above; use ``edit``.
    """
    _check_text(reason, "reason")
    _check_text(note, "note")
    _check_excluded_at(excluded_at, as_of)
    start = as_of if excluded_at is None else excluded_at
    until = (end or ExclusionEnd(months=default_months)).resolve(start)
    _check_period(start, until)

    with conn.transaction():
        company = _resolve_for_write(conn, ref)
        created = company is None
        if company is None:
            if ref.name is None:
                raise CompanyNotFoundError("No such company.")
            name = _clean_name(ref.name)
            normalized = normalize_company_name(name)
            company = Company(repo.insert_company(conn, name, normalized), name, normalized)

        current = repo.get_company_exclusion(conn, company.company_id, for_update=True)
        if current is None:
            change = exclusion_service.create_exclusion(
                conn, company.company_id, excluded_at=start, excluded_until=until,
                excluded_at_is_estimated=False, reason=reason,
                source=ExclusionSource.MANUAL, event_reason=note,
            )
        else:
            try:
                change = exclusion_service.reexclude_company(
                    conn, company.company_id, as_of=as_of, excluded_at=start,
                    excluded_until=until, excluded_at_is_estimated=False, reason=reason,
                    source=ExclusionSource.MANUAL, event_reason=note,
                )
            except ActiveExclusionError:
                if _contradicts(current, excluded_at, end, reason):
                    raise ActiveExclusionError(
                        f"Company {company.company_id} is already excluded on other terms; "
                        "use edit to change them."
                    ) from None
                change = ExclusionChange(changed=False, exclusion=current, event_id=None)
    return ManualChange(company, change, created)


def remove(
    conn: psycopg.Connection, ref: CompanyRef, *, as_of: date, note: str | None = None
) -> ManualChange:
    """End an exclusion on ``as_of``, keeping its record and history (CANCEL).

    A no-op if the exclusion has already ended.

    Raises:
        ValueError: the note is blank.
        CompanyNotFoundError, AmbiguousCompanyError: the company is not resolved.
        ExclusionNotFoundError: the company was never excluded.
    """
    _check_text(note, "note")
    with conn.transaction():
        company = _require_company(conn, ref)
        change = exclusion_service.cancel_exclusion(
            conn, company.company_id, as_of=as_of,
            source=ExclusionSource.MANUAL, event_reason=note,
        )
    return ManualChange(company, change)


def edit(
    conn: psycopg.Connection,
    ref: CompanyRef,
    *,
    as_of: date,
    excluded_at: date | None = None,
    end: ExclusionEnd | None = None,
    reason: str | None = None,
    clear_reason: bool = False,
    note: str | None = None,
) -> ManualChange:
    """Change the given fields of an existing exclusion, ended or not (EDIT).

    Fields that are not given keep their values. In particular, a new
    ``excluded_at`` does not move the end date unless ``end`` is given too. A
    given ``excluded_at`` is an actual date, so it is no longer marked as
    estimated. ``ExclusionEnd.months`` counts from the resulting start date.

    Raises:
        ValueError: nothing to change, or invalid values.
        CompanyNotFoundError, AmbiguousCompanyError: the company is not resolved.
        ExclusionNotFoundError: the company was never excluded.
    """
    if excluded_at is None and end is None and reason is None and not clear_reason:
        raise ValueError("Specify at least one field to edit.")
    if reason is not None and clear_reason:
        raise ValueError("A reason cannot be set and cleared at the same time.")
    _check_text(reason, "reason")
    _check_text(note, "note")
    _check_excluded_at(excluded_at, as_of)

    with conn.transaction():
        company = _require_company(conn, ref)
        current = repo.get_company_exclusion(conn, company.company_id, for_update=True)
        if current is None:
            raise ExclusionNotFoundError("There is no exclusion record to edit.")
        start = current.excluded_at if excluded_at is None else excluded_at
        until = current.excluded_until if end is None else end.resolve(start)
        if excluded_at is not None or end is not None:
            # Not otherwise: a cancelled record can be legitimately empty.
            _check_period(start, until)
        change = exclusion_service.edit_exclusion(
            conn, company.company_id, excluded_at=start, excluded_until=until,
            excluded_at_is_estimated=current.excluded_at_is_estimated and excluded_at is None,
            reason=None if clear_reason else current.reason if reason is None else reason,
            source=ExclusionSource.MANUAL, event_reason=note,
        )
    return ManualChange(company, change)


def add_alias(
    conn: psycopg.Connection, ref: CompanyRef, alias: str, *, allow_shared: bool = False
) -> AliasChange:
    """Register an alternative name for an existing company.

    A no-op if the company is already found by this name.

    Args:
        allow_shared: accept an alias that also identifies another company.
            The name is ambiguous from then on and needs selection by ID.

    Raises:
        ValueError: the alias is empty or contains control or invisible
            formatting characters.
        CompanyNotFoundError, AmbiguousCompanyError: the company is not resolved.
        AliasConflictError: another company has this name or alias.
    """
    alias = _clean_name(alias)
    normalized = normalize_company_name(alias)
    with conn.transaction():
        # Before any row lock, also when selecting by ID: the alias is a name too.
        _lock_identities(conn)
        company = _require_company(conn, ref)
        matches = repo.find_companies_by_normalized_name(conn, normalized)
        if company in matches:
            return AliasChange(company, added=False)
        if matches and not allow_shared:
            raise AliasConflictError(matches)
        repo.insert_company_alias(conn, company.company_id, alias, normalized)
    return AliasChange(company, added=True)


# --- queries -----------------------------------------------------------------


def find(conn: psycopg.Connection, ref: CompanyRef) -> list[CompanyDetails]:
    """Return every company matching a name (or the one with an ID), by ID order.

    Names are compared exactly after normalization; this is not a text search.
    """
    with conn.transaction():
        return [
            CompanyDetails(
                company,
                tuple(repo.get_company_aliases(conn, company.company_id)),
                repo.get_company_exclusion(conn, company.company_id),
            )
            for company in _match(conn, ref)
        ]


def list_exclusions(
    conn: psycopg.Connection, *, as_of: date, include_inactive: bool = False
) -> list[tuple[Company, CompanyExclusion]]:
    """Return the exclusions active on ``as_of``, ordered by company name.

    ``include_inactive`` adds expired, cancelled and future-dated records.
    """
    with conn.transaction():
        return repo.list_company_exclusions(
            conn, active_on=None if include_inactive else as_of
        )
