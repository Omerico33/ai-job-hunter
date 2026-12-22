"""Application-level company exclusion operations.

This module enforces the exclusion business rules and keeps
``company_exclusion_history`` in step with ``company_exclusions``. The
low-level SQL lives in ``job_hunter.company_repository``; application code
should change exclusions only through the functions here.

Layers:

* ``plan_*`` functions are pure: given the current record (and ``as_of``),
  they return the resulting exclusion state, None for a no-op, or raise.
* ``create_exclusion``, ``reexclude_company``, ``edit_exclusion`` and
  ``cancel_exclusion`` run one plan inside a transaction: lock, read, plan,
  write the current record, append one history event.

Transactions: each operation runs inside ``conn.transaction()``. On an
autocommit connection that is its own transaction; inside a caller's open
transaction it is a savepoint, so the current record and its history event
are still written or discarded together, and the final commit stays with the
caller (the same convention as ``db.initialize_schema``).

Concurrency: the company row is locked with ``FOR NO KEY UPDATE`` before the
exclusion is read, and the exclusion row is read ``FOR UPDATE``. Concurrent
operations on the same company therefore run one after the other; under the
default READ COMMITTED isolation the second one sees the first one's result
and is planned against it. (Under REPEATABLE READ / SERIALIZABLE a conflicting
concurrent change raises a serialization failure or a unique violation
instead; the caller may retry.)

Idempotency: an operation whose result equals the current record writes
nothing and records no history; it returns ``ExclusionChange(changed=False)``.

Exclusion semantics: an exclusion is active during [excluded_at,
excluded_until); NULL excluded_until is indefinite. Natural expiration needs no
database update: activity is always evaluated against an explicit ``as_of``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

import psycopg

from job_hunter import company_repository as repo
from job_hunter.company_repository import (
    CompanyExclusion,
    ExclusionOperation,
    ExclusionSnapshot,
    ExclusionSource,
)


# Default duration of a new exclusion, in calendar months. Callers accept a
# configured value and fall back to this one.
DEFAULT_EXCLUSION_MONTHS = 4


class ExclusionError(Exception):
    """Base class for rejected exclusion operations."""


class CompanyNotFoundError(ExclusionError, LookupError):
    """The company does not exist."""


class ExclusionNotFoundError(ExclusionError, LookupError):
    """The operation requires an existing exclusion record, and there is none."""


class ExclusionConflictError(ExclusionError):
    """A different exclusion record already exists and must not be overwritten."""


class ActiveExclusionError(ExclusionConflictError):
    """The existing exclusion is active or future-dated and must not be overwritten."""


@dataclass(frozen=True)
class ExclusionChange:
    """The outcome of an exclusion operation.

    Attributes:
        changed: False for a no-op (nothing written, no history event).
        exclusion: the company's exclusion record after the operation.
        event_id: the new history event, or None for a no-op.
    """

    changed: bool
    exclusion: CompanyExclusion | None
    event_id: int | None


# --- pure planning -----------------------------------------------------------


def _blocks_new_exclusion(current: CompanyExclusion, as_of: date) -> bool:
    """True if ``current`` is active or will become active after ``as_of``.

    A zero-length record (excluded_at == excluded_until, e.g. a cancelled
    future-dated exclusion) is never active and blocks nothing.
    """
    is_empty = current.excluded_until == current.excluded_at
    return not is_empty and not current.is_expired(as_of)


def plan_create(
    current: CompanyExclusion | None, requested: ExclusionSnapshot
) -> ExclusionSnapshot | None:
    """Plan a first exclusion of a company.

    Returns ``requested``, or None if the identical record already exists.

    Raises:
        ExclusionConflictError: the company already has a different record
            (use ``reexclude_company`` or ``edit_exclusion``).
    """
    if current is None:
        return requested
    if current.snapshot() == requested:
        return None
    raise ExclusionConflictError(
        f"Company {current.company_id} already has an exclusion record."
    )


def plan_reexclude(
    current: CompanyExclusion | None, requested: ExclusionSnapshot, as_of: date
) -> ExclusionSnapshot | None:
    """Plan a new exclusion period replacing an expired record.

    Returns ``requested``, or None if the record already equals it.

    Raises:
        ExclusionNotFoundError: there is no record (use ``create_exclusion``).
        ActiveExclusionError: the current exclusion is active or future-dated
            on ``as_of``; it is never silently overwritten or extended.
        ValueError: the new period starts before the previous one ended.
    """
    if current is None:
        raise ExclusionNotFoundError("There is no exclusion record to replace.")
    if current.snapshot() == requested:
        return None
    if _blocks_new_exclusion(current, as_of):
        raise ActiveExclusionError(
            f"Company {current.company_id} has an exclusion that has not expired "
            f"on {as_of.isoformat()}."
        )
    is_empty = current.excluded_until == current.excluded_at
    if (
        not is_empty
        and current.excluded_until is not None
        and requested.excluded_at < current.excluded_until
    ):
        raise ValueError("A new exclusion must not start before the previous one ended.")
    return requested


def plan_edit(
    current: CompanyExclusion | None, requested: ExclusionSnapshot
) -> ExclusionSnapshot | None:
    """Plan an explicit edit (extension, shortening, correction) of a record.

    Returns ``requested``, or None if nothing would change.

    Raises:
        ExclusionNotFoundError: there is no record to edit.
    """
    if current is None:
        raise ExclusionNotFoundError("There is no exclusion record to edit.")
    if current.snapshot() == requested:
        return None
    return requested


def plan_cancel(
    current: CompanyExclusion | None, as_of: date
) -> ExclusionSnapshot | None:
    """Plan the cancellation of an active or future-dated exclusion on ``as_of``.

    The record is kept and ended on ``as_of`` (the company is eligible from
    ``as_of`` on). A future-dated exclusion is ended on its own start date,
    so it never becomes active. ``excluded_at``, the estimation flag, and the
    reason are preserved. Returns None if the exclusion has already ended.

    Raises:
        ExclusionNotFoundError: there is no record to cancel.
    """
    if current is None:
        raise ExclusionNotFoundError("There is no exclusion record to cancel.")
    if current.is_expired(as_of):
        return None
    resulting = dataclasses.replace(
        current.snapshot(), excluded_until=max(as_of, current.excluded_at)
    )
    if resulting == current.snapshot():
        return None
    return resulting


# --- transactional operations ------------------------------------------------


def _validate_source(source: ExclusionSource) -> ExclusionSource:
    source = ExclusionSource(source)
    if source is ExclusionSource.UNKNOWN:
        raise ValueError("UNKNOWN is reserved for backfilled history events.")
    return source


def _run(
    conn: psycopg.Connection,
    company_id: int,
    operation: ExclusionOperation,
    source: ExclusionSource,
    event_reason: str | None,
    plan: Callable[[CompanyExclusion | None], ExclusionSnapshot | None],
) -> ExclusionChange:
    source = _validate_source(source)
    with conn.transaction():
        if not repo.lock_company(conn, company_id):
            raise CompanyNotFoundError(f"Company {company_id} does not exist.")
        current = repo.get_company_exclusion(conn, company_id, for_update=True)
        resulting = plan(current)
        if resulting is None:
            return ExclusionChange(changed=False, exclusion=current, event_id=None)

        if current is None:
            repo.insert_company_exclusion(
                conn, company_id, resulting.excluded_at, resulting.excluded_until,
                excluded_at_is_estimated=resulting.excluded_at_is_estimated,
                reason=resulting.reason,
            )
        else:
            repo.update_company_exclusion(
                conn, company_id, resulting.excluded_at, resulting.excluded_until,
                excluded_at_is_estimated=resulting.excluded_at_is_estimated,
                reason=resulting.reason,
            )
        event_id = repo.insert_exclusion_history_event(
            conn, company_id, operation, source,
            previous=None if current is None else current.snapshot(),
            resulting=resulting,
            event_reason=event_reason,
        )
    exclusion = CompanyExclusion(
        company_id,
        resulting.excluded_at,
        resulting.excluded_until,
        resulting.excluded_at_is_estimated,
        resulting.reason,
    )
    return ExclusionChange(changed=True, exclusion=exclusion, event_id=event_id)


def create_exclusion(
    conn: psycopg.Connection,
    company_id: int,
    *,
    excluded_at: date,
    excluded_until: date | None,
    excluded_at_is_estimated: bool,
    reason: str | None = None,
    source: ExclusionSource,
    event_reason: str | None = None,
) -> ExclusionChange:
    """Create the first exclusion record of a company (history: CREATE).

    Raises:
        ValueError: invalid dates, or ``source`` is UNKNOWN (before any SQL).
        CompanyNotFoundError, ExclusionConflictError: see ``plan_create``.
    """
    requested = ExclusionSnapshot(excluded_at, excluded_until, excluded_at_is_estimated, reason)
    return _run(
        conn, company_id, ExclusionOperation.CREATE, source, event_reason,
        lambda current: plan_create(current, requested),
    )


def reexclude_company(
    conn: psycopg.Connection,
    company_id: int,
    *,
    as_of: date,
    excluded_at: date,
    excluded_until: date | None,
    excluded_at_is_estimated: bool,
    reason: str | None = None,
    source: ExclusionSource,
    event_reason: str | None = None,
) -> ExclusionChange:
    """Replace an exclusion that has expired by ``as_of`` (history: REEXCLUDE).

    Raises:
        ValueError: invalid dates, overlap, or ``source`` is UNKNOWN.
        CompanyNotFoundError, ExclusionNotFoundError, ActiveExclusionError:
            see ``plan_reexclude``.
    """
    requested = ExclusionSnapshot(excluded_at, excluded_until, excluded_at_is_estimated, reason)
    return _run(
        conn, company_id, ExclusionOperation.REEXCLUDE, source, event_reason,
        lambda current: plan_reexclude(current, requested, as_of),
    )


def edit_exclusion(
    conn: psycopg.Connection,
    company_id: int,
    *,
    excluded_at: date,
    excluded_until: date | None,
    excluded_at_is_estimated: bool,
    reason: str | None,
    source: ExclusionSource,
    event_reason: str | None = None,
) -> ExclusionChange:
    """Explicitly set every field of an existing record (history: EDIT).

    Use for manual extension, shortening, or correction. All fields are
    required so that nothing is changed implicitly.

    Raises:
        ValueError: invalid dates, or ``source`` is UNKNOWN.
        CompanyNotFoundError, ExclusionNotFoundError: see ``plan_edit``.
    """
    requested = ExclusionSnapshot(excluded_at, excluded_until, excluded_at_is_estimated, reason)
    return _run(
        conn, company_id, ExclusionOperation.EDIT, source, event_reason,
        lambda current: plan_edit(current, requested),
    )


def cancel_exclusion(
    conn: psycopg.Connection,
    company_id: int,
    *,
    as_of: date,
    source: ExclusionSource,
    event_reason: str | None = None,
) -> ExclusionChange:
    """End an active or future-dated exclusion on ``as_of`` (history: CANCEL).

    The previous state is preserved in the history event; see ``plan_cancel``.

    Raises:
        ValueError: ``source`` is UNKNOWN.
        CompanyNotFoundError, ExclusionNotFoundError: see ``plan_cancel``.
    """
    return _run(
        conn, company_id, ExclusionOperation.CANCEL, source, event_reason,
        lambda current: plan_cancel(current, as_of),
    )


def is_company_eligible(
    conn: psycopg.Connection, company_id: int, *, as_of: date
) -> bool:
    """Return True if the company has no exclusion active on ``as_of``.

    A point-in-time read without locks: callers re-check before acting on the
    result (e.g. before AI matching and again before publishing).

    Raises:
        CompanyNotFoundError: the company does not exist.
    """
    if repo.get_company(conn, company_id) is None:
        raise CompanyNotFoundError(f"Company {company_id} does not exist.")
    return repo.get_active_company_exclusion(conn, company_id, as_of) is None
