"""Repository primitives for companies, company aliases, and company exclusions.

Every function takes an open psycopg connection and executes parameterized SQL
on it. Connection and transaction management belong to the caller: these
functions never commit, roll back, or close the connection, so several calls
can be combined into one atomic unit of work, e.g.::

    with db.connect() as conn:               # commits on success, rolls back on error
        company_id = insert_company(conn, "Acme Ltd.", "acme")
        insert_company_alias(conn, company_id, "ACME Corp", "acme")
        insert_company_exclusion(
            conn, company_id, date(2030, 1, 15), date(2030, 5, 15),
            excluded_at_is_estimated=False,
        )

Database errors (constraint violations, connection failures) propagate
unchanged. Nothing in this module silently overwrites or merges existing rows:

* Company names and normalized names are not unique. Name lookups return every
  matching company identity; resolving ambiguity is the caller's decision.
* Inserting a second exclusion for a company raises ``UniqueViolation`` rather
  than replacing the existing record.

Normalization is not performed here; callers pass both the original and the
normalized value (see ``job_hunter.company_utils.normalize_company_name``).

Exclusion activity semantics: ``excluded_until`` is the expiration date. An
exclusion is active on ``as_of`` when ``excluded_at <= as_of`` and either
``excluded_until`` is NULL (indefinite) or ``as_of < excluded_until``. On the
expiration date itself the company is eligible again.

These are low-level primitives. In particular, the exclusion write primitives
(``insert_company_exclusion``, ``update_company_exclusion``,
``insert_exclusion_history_event``) do not enforce business rules or keep
history in step with the current record: application code changes exclusions
through ``job_hunter.exclusion_service``, which does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any

import psycopg


@dataclass(frozen=True)
class Company:
    """A stored company identity."""

    company_id: int
    name: str
    normalized_name: str


@dataclass(frozen=True)
class CompanyAlias:
    """An alternative name for a company."""

    alias_id: int
    company_id: int
    alias: str
    normalized_alias: str


@dataclass(frozen=True)
class CompanyExclusion:
    """The stored exclusion record of a company (active or expired).

    ``excluded_until`` is None for an indefinite exclusion.
    """

    company_id: int
    excluded_at: date
    excluded_until: date | None
    excluded_at_is_estimated: bool
    reason: str | None

    def is_active(self, as_of: date) -> bool:
        """Return True if this exclusion affects searches on ``as_of``."""
        if as_of < self.excluded_at:
            return False
        return self.excluded_until is None or as_of < self.excluded_until

    def is_expired(self, as_of: date) -> bool:
        """Return True if this exclusion has ended by ``as_of`` (and never resumes).

        An exclusion that is neither active nor expired is future-dated.
        """
        return self.excluded_until is not None and as_of >= self.excluded_until

    def snapshot(self) -> ExclusionSnapshot:
        """Return the exclusion state without the company identifier."""
        return ExclusionSnapshot(
            self.excluded_at,
            self.excluded_until,
            self.excluded_at_is_estimated,
            self.reason,
        )


@dataclass(frozen=True)
class ExclusionSnapshot:
    """An exclusion state as recorded in history (and as requested by callers).

    Raises:
        ValueError: ``excluded_until`` is before ``excluded_at``.
    """

    excluded_at: date
    excluded_until: date | None
    excluded_at_is_estimated: bool
    reason: str | None

    def __post_init__(self) -> None:
        if self.excluded_until is not None and self.excluded_until < self.excluded_at:
            raise ValueError("excluded_until must not be before excluded_at.")


class ExclusionOperation(str, Enum):
    """The kind of change recorded by a history event (stored as text)."""

    CREATE = "CREATE"
    REEXCLUDE = "REEXCLUDE"
    EDIT = "EDIT"
    CANCEL = "CANCEL"
    BACKFILL = "BACKFILL"  # only written by migration 002


class ExclusionSource(str, Enum):
    """Who or what caused a history event (stored as text)."""

    LEGACY_IMPORT = "LEGACY_IMPORT"
    MANUAL = "MANUAL"
    APPLY_FEEDBACK = "APPLY_FEEDBACK"
    UNKNOWN = "UNKNOWN"  # only for BACKFILL events


@dataclass(frozen=True)
class ExclusionHistoryEvent:
    """One row of ``company_exclusion_history``.

    ``previous`` / ``resulting`` are None when the operation has no such state.
    """

    event_id: int
    company_id: int
    operation: ExclusionOperation
    source: ExclusionSource
    recorded_at: datetime
    previous: ExclusionSnapshot | None
    resulting: ExclusionSnapshot | None
    event_reason: str | None


_COMPANY_COLUMNS = "company_id, name, normalized_name"
_ALIAS_COLUMNS = "alias_id, company_id, alias, normalized_alias"
_EXCLUSION_COLUMNS = (
    "company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason"
)
_HISTORY_COLUMNS = """event_id, company_id, operation, source, recorded_at,
    previous_excluded_at, previous_excluded_until,
    previous_excluded_at_is_estimated, previous_reason,
    resulting_excluded_at, resulting_excluded_until,
    resulting_excluded_at_is_estimated, resulting_reason,
    event_reason"""


def _fetch_returned_id(cursor: psycopg.Cursor[Any], description: str) -> int:
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError(f"INSERT did not return {description}.")
    return row[0]


# --- companies ---------------------------------------------------------------


def insert_company(conn: psycopg.Connection,
                   name: str,
                   normalized_name: str
                  ) -> int:
    """Insert a new company and return its generated ``company_id``.

    A new identity is always created, even if a company with the same
    normalized name already exists.
    """
    query = """
INSERT INTO companies (name, normalized_name)
VALUES (%s, %s)
RETURNING company_id;
"""
    row = conn.execute(query, (name, normalized_name)).fetchone()
    if row is None:
        raise RuntimeError("INSERT did not return a company ID.")
    return row[0]


def get_company(conn: psycopg.Connection, company_id: int) -> Company | None:
    """Return the company with ``company_id``, or None if it does not exist."""
    row = conn.execute(
        f"SELECT {_COMPANY_COLUMNS} FROM companies WHERE company_id = %s",
        (company_id,),
    ).fetchone()
    return None if row is None else Company(*row)


def find_companies_by_normalized_name(
    conn: psycopg.Connection, normalized_name: str
) -> list[Company]:
    """Return every company whose normalized name or normalized alias matches.

    Each company appears at most once, even if it matches through both its
    name and one or more aliases. Results are ordered by ``company_id``. Several
    results mean the name is ambiguous; this function never merges them.

    ``normalized_name`` must already be normalized; it is compared exactly.
    """
    query = f"""
SELECT {_COMPANY_COLUMNS}
FROM companies
WHERE company_id IN (
    SELECT company_id FROM companies WHERE normalized_name = %(normalized)s
    UNION
    SELECT company_id FROM company_aliases WHERE normalized_alias = %(normalized)s
)
ORDER BY company_id;
"""
    rows = conn.execute(query, {"normalized": normalized_name}).fetchall()
    return [Company(*row) for row in rows]


def list_normalized_names(conn: psycopg.Connection) -> list[tuple[str, int]]:
    """Return every ``(normalized name or alias, company_id)`` pair, once each.

    For matching many names in memory with the semantics of
    ``find_companies_by_normalized_name``.
    """
    return conn.execute(
        "SELECT normalized_name, company_id FROM companies "
        "UNION "
        "SELECT normalized_alias, company_id FROM company_aliases"
    ).fetchall()


# --- company aliases ---------------------------------------------------------


def insert_company_alias(conn: psycopg.Connection,
                         company_id: int,
                         alias: str,
                         normalized_alias: str
                        ) -> int:
    """Insert an alias for an existing company and return its ``alias_id``.

    Raises:
        psycopg.errors.UniqueViolation: the company already has this
            normalized alias (the same alias on *other* companies is allowed).
        psycopg.errors.ForeignKeyViolation: the company does not exist.
    """
    cursor = conn.execute(
        """
INSERT INTO company_aliases (company_id, alias, normalized_alias)
VALUES (%s, %s, %s)
RETURNING alias_id;
""",
        (company_id, alias, normalized_alias),
    )
    return _fetch_returned_id(cursor, "an alias ID")


def get_company_aliases(
    conn: psycopg.Connection, company_id: int
) -> list[CompanyAlias]:
    """Return the aliases of a company ordered by ``alias_id`` (empty if none)."""
    rows = conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM company_aliases "
        "WHERE company_id = %s ORDER BY alias_id",
        (company_id,),
    ).fetchall()
    return [CompanyAlias(*row) for row in rows]


# --- company exclusions ------------------------------------------------------


def insert_company_exclusion(conn: psycopg.Connection,
                             company_id: int,
                             excluded_at: date,
                             excluded_until: date | None,
                             *,
                             excluded_at_is_estimated: bool,
                             reason: str | None = None
                            ) -> None:
    """Insert the exclusion record of a company.

    Args:
        excluded_until: expiration date, or None for an indefinite exclusion.
        excluded_at_is_estimated: required keyword so every caller states
            explicitly whether ``excluded_at`` is an estimated legacy date
            (True) or a date recorded by the application (False).
        reason: optional free-text reason.

    Raises:
        ValueError: ``excluded_until`` is before ``excluded_at`` (checked
            before any SQL is executed).
        psycopg.errors.UniqueViolation: the company already has an exclusion
            record. Existing records are never overwritten.
        psycopg.errors.ForeignKeyViolation: the company does not exist.
    """
    if excluded_until is not None and excluded_until < excluded_at:
        raise ValueError("excluded_until must not be before excluded_at.")
    conn.execute(
        """
INSERT INTO company_exclusions
    (company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason)
VALUES (%s, %s, %s, %s, %s);
""",
        (company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason),
    )


def get_company_exclusion(
    conn: psycopg.Connection, company_id: int, *, for_update: bool = False
) -> CompanyExclusion | None:
    """Return the stored exclusion record of a company, active or expired.

    Returns None if the company has no exclusion record (or does not exist).

    Args:
        for_update: lock the returned row (``FOR UPDATE``) until the end of the
            caller's transaction. Under REPEATABLE READ or SERIALIZABLE this
            also raises a serialization failure if the row was changed by a
            transaction that committed after the caller's snapshot was taken.
    """
    query = f"SELECT {_EXCLUSION_COLUMNS} FROM company_exclusions WHERE company_id = %s"
    if for_update:
        query += " FOR UPDATE"
    row = conn.execute(query, (company_id,)).fetchone()
    return None if row is None else CompanyExclusion(*row)


def update_company_exclusion(conn: psycopg.Connection,
                             company_id: int,
                             excluded_at: date,
                             excluded_until: date | None,
                             *,
                             excluded_at_is_estimated: bool,
                             reason: str | None
                            ) -> None:
    """Replace every field of an existing exclusion record.

    This primitive overwrites unconditionally; deciding whether an overwrite
    is allowed (and recording history) is the caller's responsibility.

    Raises:
        ValueError: ``excluded_until`` is before ``excluded_at`` (checked
            before any SQL is executed).
        LookupError: the company has no exclusion record.
    """
    if excluded_until is not None and excluded_until < excluded_at:
        raise ValueError("excluded_until must not be before excluded_at.")
    cursor = conn.execute(
        """
UPDATE company_exclusions
SET excluded_at = %s,
    excluded_until = %s,
    excluded_at_is_estimated = %s,
    reason = %s
WHERE company_id = %s;
""",
        (excluded_at, excluded_until, excluded_at_is_estimated, reason, company_id),
    )
    if cursor.rowcount != 1:
        raise LookupError(f"Company {company_id} has no exclusion record to update.")


def get_active_company_exclusion(
    conn: psycopg.Connection, company_id: int, as_of: date
) -> CompanyExclusion | None:
    """Return the company's exclusion if it is active on ``as_of``, else None.

    A None result means the company is eligible on ``as_of``. ``as_of`` is
    passed explicitly (rather than read from the clock) so the caller controls
    time. The SQL predicate mirrors ``CompanyExclusion.is_active``.
    """
    row = conn.execute(
        f"""
SELECT {_EXCLUSION_COLUMNS}
FROM company_exclusions
WHERE company_id = %(company_id)s
  AND excluded_at <= %(as_of)s
  AND (excluded_until IS NULL OR %(as_of)s < excluded_until);
""",
        {"company_id": company_id, "as_of": as_of},
    ).fetchone()
    return None if row is None else CompanyExclusion(*row)


def list_company_exclusions(
    conn: psycopg.Connection, *, active_on: date | None
) -> list[tuple[Company, CompanyExclusion]]:
    """Return companies with their exclusion records, ordered by name and ID.

    Args:
        active_on: return only exclusions active on this date (the predicate of
            ``get_active_company_exclusion``), or None for every record.
    """
    rows = conn.execute(
        """
SELECT c.company_id, c.name, c.normalized_name,
       e.excluded_at, e.excluded_until, e.excluded_at_is_estimated, e.reason
FROM company_exclusions AS e
JOIN companies AS c USING (company_id)
WHERE %(active_on)s::date IS NULL
   OR (e.excluded_at <= %(active_on)s::date
       AND (e.excluded_until IS NULL OR %(active_on)s::date < e.excluded_until))
ORDER BY c.normalized_name, c.company_id;
""",
        {"active_on": active_on},
    ).fetchall()
    return [(Company(*row[:3]), CompanyExclusion(row[0], *row[3:])) for row in rows]


# --- locking -----------------------------------------------------------------


def lock_company(conn: psycopg.Connection, company_id: int) -> bool:
    """Lock a company row until the end of the caller's transaction.

    Uses ``FOR NO KEY UPDATE``: it conflicts with itself (so exclusion
    operations on the same company are serialized, even while the company has
    no exclusion row to lock) but not with the key-share locks taken by
    foreign-key inserts such as new aliases.

    Returns:
        True if the company exists (and is now locked), False otherwise.
    """
    row = conn.execute(
        "SELECT company_id FROM companies WHERE company_id = %s FOR NO KEY UPDATE",
        (company_id,),
    ).fetchone()
    return row is not None


def lock_company_identities(conn: psycopg.Connection) -> None:
    """Block changes to companies and aliases until the caller's transaction ends.

    ``SHARE ROW EXCLUSIVE`` conflicts with itself and with every write to these
    tables, but not with reads, ``lock_company``, or foreign-key checks. It
    lets a caller look up a name and then insert it without another session
    adding the same name in between (names have no unique constraint).
    """
    conn.execute("LOCK TABLE companies, company_aliases IN SHARE ROW EXCLUSIVE MODE")


# --- company exclusion history -----------------------------------------------


def _snapshot_params(snapshot: ExclusionSnapshot | None) -> tuple[Any, ...]:
    if snapshot is None:
        return (None, None, None, None)
    return (
        snapshot.excluded_at,
        snapshot.excluded_until,
        snapshot.excluded_at_is_estimated,
        snapshot.reason,
    )


def _snapshot_from_row(values: tuple[Any, ...]) -> ExclusionSnapshot | None:
    excluded_at, excluded_until, is_estimated, reason = values
    if excluded_at is None:
        return None
    return ExclusionSnapshot(excluded_at, excluded_until, is_estimated, reason)


def insert_exclusion_history_event(conn: psycopg.Connection,
                                   company_id: int,
                                   operation: ExclusionOperation,
                                   source: ExclusionSource,
                                   *,
                                   previous: ExclusionSnapshot | None,
                                   resulting: ExclusionSnapshot | None,
                                   event_reason: str | None = None
                                  ) -> int:
    """Append one history event and return its generated ``event_id``.

    ``recorded_at`` is set by the database. The schema's CHECK constraints
    reject snapshots that do not fit the operation (e.g. CREATE with a
    previous state).
    """
    cursor = conn.execute(
        """
INSERT INTO company_exclusion_history (
    company_id, operation, source,
    previous_excluded_at, previous_excluded_until,
    previous_excluded_at_is_estimated, previous_reason,
    resulting_excluded_at, resulting_excluded_until,
    resulting_excluded_at_is_estimated, resulting_reason,
    event_reason
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING event_id;
""",
        (
            company_id,
            ExclusionOperation(operation).value,
            ExclusionSource(source).value,
            *_snapshot_params(previous),
            *_snapshot_params(resulting),
            event_reason,
        ),
    )
    return _fetch_returned_id(cursor, "an event ID")


def get_exclusion_history(
    conn: psycopg.Connection, company_id: int
) -> list[ExclusionHistoryEvent]:
    """Return a company's exclusion history, oldest first (ordered by ``event_id``).

    ``event_id`` rather than ``recorded_at`` defines the order: it is unique,
    and because exclusion operations on one company are serialized by
    ``lock_company``, it follows the order in which they were committed.
    """
    rows = conn.execute(
        f"SELECT {_HISTORY_COLUMNS} FROM company_exclusion_history "
        "WHERE company_id = %s ORDER BY event_id",
        (company_id,),
    ).fetchall()
    return [
        ExclusionHistoryEvent(
            event_id=row[0],
            company_id=row[1],
            operation=ExclusionOperation(row[2]),
            source=ExclusionSource(row[3]),
            recorded_at=row[4],
            previous=_snapshot_from_row(row[5:9]),
            resulting=_snapshot_from_row(row[9:13]),
            event_reason=row[13],
        )
        for row in rows
    ]
