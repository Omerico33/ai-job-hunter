"""Transactional import of the legacy company exclusion list.

The import has two steps:

* ``plan_import`` compares the prepared entries (see
  ``job_hunter.legacy_importer``) with the database and classifies each one.
  It runs in a READ ONLY transaction, so PostgreSQL itself rejects any write
  or identity sequence advance. This is the dry run.
* ``apply_import`` takes such a plan, locks company identities, plans again,
  and writes only if the new plan equals the given one and has no conflicts.
  Everything is written in one transaction: all of it or nothing.

Classification of an entry:

* NEW_COMPANY: no company has this normalized name or alias. A company and its
  exclusion are created.
* EXISTING_COMPANY: exactly one company matches, and it has never had an
  exclusion. Only the exclusion is created.
* PREVIOUSLY_IMPORTED: the matching company's history contains a
  LEGACY_IMPORT event. The entry is skipped whatever the current record looks
  like, so later edits and cancellations survive a repeated import.
* CONFLICT: a person has to decide (see ``ConflictKind``). One conflict blocks
  the whole import. Entries are never merged, dropped, or chosen between.

Dates are assigned from list positions before any of this happens, so the
classification of one entry never affects the dates of another.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

import psycopg

from job_hunter import company_repository as repo
from job_hunter import exclusion_service
from job_hunter.company_repository import ExclusionSource
from job_hunter.models import LegacyCompanyExclusion


class LegacyImportError(Exception):
    """The import was refused; nothing was written."""


class ImportConflictError(LegacyImportError):
    """The plan contains conflicts that need review."""


class StalePlanError(LegacyImportError):
    """The database changed after the plan was made."""


class EntryStatus(str, Enum):
    """What the import does with one entry."""

    NEW_COMPANY = "NEW_COMPANY"
    EXISTING_COMPANY = "EXISTING_COMPANY"
    PREVIOUSLY_IMPORTED = "PREVIOUSLY_IMPORTED"
    CONFLICT = "CONFLICT"


class ConflictKind(str, Enum):
    """Why an entry needs review."""

    # Several entries have the same normalized name.
    DUPLICATE_NAME = "DUPLICATE_NAME"
    # Differently named entries resolve to the same stored company.
    SAME_COMPANY = "SAME_COMPANY"
    # Several stored companies match the entry.
    AMBIGUOUS_COMPANY = "AMBIGUOUS_COMPANY"
    # The company has an exclusion that did not come from a legacy import.
    EXISTING_EXCLUSION = "EXISTING_EXCLUSION"


@dataclass(frozen=True)
class ImportConflict:
    """One reason for review.

    Attributes:
        positions: every entry involved (1-based), including this one.
        company_ids: the stored companies involved, if any.
    """

    kind: ConflictKind
    positions: tuple[int, ...]
    company_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class PlannedEntry:
    """The planned treatment of one input entry.

    Attributes:
        position: 1-based position among the non-blank lines of the input.
        company_id: the matching company, if exactly one matches.
        dates_differ: the entry was imported before with other dates than the
            ones calculated now (the stored dates are kept).
    """

    position: int
    exclusion: LegacyCompanyExclusion
    status: EntryStatus
    company_id: int | None = None
    conflicts: tuple[ImportConflict, ...] = ()
    dates_differ: bool = False


@dataclass(frozen=True)
class ImportPlan:
    """The planned treatment of every entry, in input order."""

    entries: tuple[PlannedEntry, ...]

    def count(self, status: EntryStatus) -> int:
        return sum(entry.status is status for entry in self.entries)

    @property
    def new_companies(self) -> int:
        return self.count(EntryStatus.NEW_COMPANY)

    @property
    def new_exclusions(self) -> int:
        return self.new_companies + self.count(EntryStatus.EXISTING_COMPANY)

    @property
    def previously_imported(self) -> int:
        return self.count(EntryStatus.PREVIOUSLY_IMPORTED)

    @property
    def conflicting_entries(self) -> int:
        return self.count(EntryStatus.CONFLICT)


# --- planning ----------------------------------------------------------------


def _build_plan(
    conn: psycopg.Connection, exclusions: Sequence[LegacyCompanyExclusion]
) -> ImportPlan:
    matches = [
        repo.find_companies_by_normalized_name(conn, exclusion.normalized_name)
        for exclusion in exclusions
    ]
    positions_by_name: dict[str, list[int]] = defaultdict(list)
    positions_by_company: dict[int, list[int]] = defaultdict(list)
    for position, (exclusion, companies) in enumerate(zip(exclusions, matches), start=1):
        positions_by_name[exclusion.normalized_name].append(position)
        if len(companies) == 1:
            positions_by_company[companies[0].company_id].append(position)

    entries = []
    for position, (exclusion, companies) in enumerate(zip(exclusions, matches), start=1):
        company_ids = tuple(company.company_id for company in companies)
        company_id = company_ids[0] if len(company_ids) == 1 else None
        conflicts = []
        previously_imported = False
        dates_differ = False

        same_name = positions_by_name[exclusion.normalized_name]
        if len(same_name) > 1:
            conflicts.append(
                ImportConflict(ConflictKind.DUPLICATE_NAME, tuple(same_name), company_ids)
            )
        if len(company_ids) > 1:
            conflicts.append(
                ImportConflict(ConflictKind.AMBIGUOUS_COMPANY, (position,), company_ids)
            )
        if company_id is not None:
            same_company = positions_by_company[company_id]
            if len(same_company) > len(same_name):  # more than the same-name entries
                conflicts.append(
                    ImportConflict(ConflictKind.SAME_COMPANY, tuple(same_company), company_ids)
                )
            history = repo.get_exclusion_history(conn, company_id)
            imported = next(
                (event for event in history if event.source is ExclusionSource.LEGACY_IMPORT),
                None,
            )
            if imported is not None:
                previously_imported = True
                dates_differ = imported.resulting is None or (
                    (imported.resulting.excluded_at, imported.resulting.excluded_until)
                    != (exclusion.excluded_at, exclusion.excluded_until)
                )
            elif history or repo.get_company_exclusion(conn, company_id) is not None:
                conflicts.append(
                    ImportConflict(ConflictKind.EXISTING_EXCLUSION, (position,), company_ids)
                )

        if conflicts:
            status = EntryStatus.CONFLICT
        elif previously_imported:
            status = EntryStatus.PREVIOUSLY_IMPORTED
        elif company_id is not None:
            status = EntryStatus.EXISTING_COMPANY
        else:
            status = EntryStatus.NEW_COMPANY
        entries.append(
            PlannedEntry(position, exclusion, status, company_id, tuple(conflicts), dates_differ)
        )
    return ImportPlan(tuple(entries))


def plan_import(
    conn: psycopg.Connection, exclusions: Sequence[LegacyCompanyExclusion]
) -> ImportPlan:
    """Classify every entry without writing anything (the dry run).

    ``exclusions`` must be in the original input order. Conflicts are part of
    the returned plan; they do not raise.
    """
    with conn.transaction():
        # Rejects INSERT/UPDATE/DELETE and nextval() until the block ends.
        conn.execute("SET TRANSACTION READ ONLY")
        return _build_plan(conn, exclusions)


# --- applying ----------------------------------------------------------------


def _require_no_conflicts(plan: ImportPlan) -> None:
    if plan.conflicting_entries:
        raise ImportConflictError(
            f"{plan.conflicting_entries} entries have unresolved conflicts."
        )


def apply_import(conn: psycopg.Connection, plan: ImportPlan) -> None:
    """Write a conflict-free plan in one transaction.

    Inside a caller's open transaction this is a savepoint, and the final
    commit is the caller's decision (as in ``exclusion_service``).

    Concurrency: company names and aliases are locked against changes first,
    so nobody can add a matching company between the check and the insert, and
    two imports run one after the other. Exclusions are not locked as a table;
    ``create_exclusion`` checks each one again under its company row lock.

    Raises:
        ImportConflictError: the plan has conflicts.
        StalePlanError: the database no longer matches the plan. Plan again.
        LegacyImportError: the transaction is not READ COMMITTED.
        Database errors propagate unchanged. In every case nothing is written,
        although PostgreSQL does not give back identity values used by an
        insert that is rolled back.
    """
    _require_no_conflicts(plan)
    with conn.transaction():
        row = conn.execute("SELECT current_setting('transaction_isolation')").fetchone()
        if row is None or row[0] != "read committed":
            # Otherwise the snapshot could predate the lock and hide changes.
            raise LegacyImportError("The import must run at READ COMMITTED isolation.")
        repo.lock_company_identities(conn)
        if _build_plan(conn, [entry.exclusion for entry in plan.entries]) != plan:
            raise StalePlanError("The database changed after the import was planned.")

        for entry in plan.entries:
            if entry.status is EntryStatus.PREVIOUSLY_IMPORTED:
                continue
            exclusion = entry.exclusion
            company_id = entry.company_id
            if company_id is None:
                company_id = repo.insert_company(
                    conn, exclusion.name, exclusion.normalized_name
                )
            try:
                change = exclusion_service.create_exclusion(
                    conn,
                    company_id,
                    excluded_at=exclusion.excluded_at,
                    excluded_until=exclusion.excluded_until,
                    excluded_at_is_estimated=exclusion.excluded_at_is_estimated,
                    reason=exclusion.reason,
                    source=ExclusionSource.LEGACY_IMPORT,
                )
            except exclusion_service.ExclusionError as exc:
                raise StalePlanError(
                    f"Company {company_id} changed while the import was running."
                ) from exc
            if not change.changed:
                # Someone else just created an identical record.
                raise StalePlanError(
                    f"Company {company_id} was excluded while the import was running."
                )
