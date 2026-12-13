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
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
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


_COMPANY_COLUMNS = "company_id, name, normalized_name"
_ALIAS_COLUMNS = "alias_id, company_id, alias, normalized_alias"
_EXCLUSION_COLUMNS = (
    "company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason"
)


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
    conn: psycopg.Connection, company_id: int
) -> CompanyExclusion | None:
    """Return the stored exclusion record of a company, active or expired.

    Returns None if the company has no exclusion record (or does not exist).
    """
    row = conn.execute(
        f"SELECT {_EXCLUSION_COLUMNS} FROM company_exclusions WHERE company_id = %s",
        (company_id,),
    ).fetchone()
    return None if row is None else CompanyExclusion(*row)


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
