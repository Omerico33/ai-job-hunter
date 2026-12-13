"""PostgreSQL integration tests for job_hunter.company_repository.

Skipped unless RUN_DB_INTEGRATION=1. Uses the safety guards and rollback-only
isolated schemas from tests/integration/conftest.py. All data is synthetic.
"""

from __future__ import annotations

import datetime as dt
import os

import psycopg
import pytest
from psycopg import errors

from job_hunter import company_repository as repo
from job_hunter import db
from job_hunter.company_repository import Company, CompanyAlias, CompanyExclusion

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]


def missing_company_id(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(company_id), 0) + 1000 FROM companies").fetchone()
    assert row is not None
    return row[0]


def transaction_status(conn: psycopg.Connection) -> psycopg.pq.TransactionStatus:
    return conn.info.transaction_status


# --- insert_company / get_company --------------------------------------------


def test_insert_company_round_trip_preserves_original_name(db_conn):
    company_id = repo.insert_company(db_conn, "Example Systems Ltd.", "example systems")

    assert isinstance(company_id, int)
    assert repo.get_company(db_conn, company_id) == Company(
        company_id, "Example Systems Ltd.", "example systems"
    )


def test_insert_company_never_merges_identical_names(db_conn):
    first_id = repo.insert_company(db_conn, "Acme", "acme")
    second_id = repo.insert_company(db_conn, "ACME", "acme")

    assert first_id != second_id
    assert repo.get_company(db_conn, first_id).name == "Acme"
    assert repo.get_company(db_conn, second_id).name == "ACME"


def test_insert_company_preserves_unicode_and_hostile_text(db_conn):
    name = "O'Brien; DROP TABLE companies; -- בע\"מ"
    company_id = repo.insert_company(db_conn, name, "o'brien")

    assert repo.get_company(db_conn, company_id).name == name


def test_get_missing_company_returns_none(db_conn):
    assert repo.get_company(db_conn, missing_company_id(db_conn)) is None


# --- aliases -----------------------------------------------------------------


def test_insert_and_get_aliases(db_conn):
    company_id = repo.insert_company(db_conn, "Synthetic Labs", "synthetic labs")
    first = repo.insert_company_alias(db_conn, company_id, "SynthLabs", "synthlabs")
    second = repo.insert_company_alias(db_conn, company_id, "S-Labs", "s-labs")

    assert repo.get_company_aliases(db_conn, company_id) == [
        CompanyAlias(first, company_id, "SynthLabs", "synthlabs"),
        CompanyAlias(second, company_id, "S-Labs", "s-labs"),
    ]


def test_get_aliases_of_company_without_aliases_is_empty(db_conn):
    company_id = repo.insert_company(db_conn, "Plain Co", "plain")
    assert repo.get_company_aliases(db_conn, company_id) == []


def test_duplicate_normalized_alias_within_company_is_rejected(db_conn):
    company_id = repo.insert_company(db_conn, "Synthetic Labs", "synthetic labs")
    repo.insert_company_alias(db_conn, company_id, "SynthLabs", "synthlabs")

    with pytest.raises(errors.UniqueViolation):
        with db_conn.transaction():  # savepoint contains the expected failure
            repo.insert_company_alias(db_conn, company_id, "SYNTHLABS", "synthlabs")

    aliases = repo.get_company_aliases(db_conn, company_id)
    assert [alias.alias for alias in aliases] == ["SynthLabs"]


def test_same_alias_on_different_companies_is_allowed(db_conn):
    first_id = repo.insert_company(db_conn, "Nimbus One", "nimbus one")
    second_id = repo.insert_company(db_conn, "Nimbus Two", "nimbus two")

    repo.insert_company_alias(db_conn, first_id, "Nimbus", "nimbus")
    repo.insert_company_alias(db_conn, second_id, "Nimbus", "nimbus")

    assert len(repo.get_company_aliases(db_conn, first_id)) == 1
    assert len(repo.get_company_aliases(db_conn, second_id)) == 1


def test_alias_for_missing_company_is_rejected(db_conn):
    with pytest.raises(errors.ForeignKeyViolation):
        with db_conn.transaction():
            repo.insert_company_alias(db_conn, missing_company_id(db_conn), "Ghost", "ghost")


# --- find_companies_by_normalized_name ---------------------------------------


def test_find_by_normalized_name(db_conn):
    company_id = repo.insert_company(db_conn, "Acme Ltd.", "acme")
    repo.insert_company(db_conn, "Other", "other")

    assert repo.find_companies_by_normalized_name(db_conn, "acme") == [
        Company(company_id, "Acme Ltd.", "acme")
    ]


def test_find_by_normalized_alias(db_conn):
    company_id = repo.insert_company(db_conn, "International Business Co", "international business co")
    repo.insert_company_alias(db_conn, company_id, "IBC", "ibc")

    result = repo.find_companies_by_normalized_name(db_conn, "ibc")
    assert [company.company_id for company in result] == [company_id]


def test_find_returns_every_ambiguous_identity_without_duplicates(db_conn):
    # Matches by name only, by alias only, and by both name and alias.
    by_name = repo.insert_company(db_conn, "Nimbus", "nimbus")
    by_alias = repo.insert_company(db_conn, "Nimbus Cloud Systems", "nimbus cloud systems")
    repo.insert_company_alias(db_conn, by_alias, "Nimbus", "nimbus")
    by_both = repo.insert_company(db_conn, "NIMBUS", "nimbus")
    repo.insert_company_alias(db_conn, by_both, "Nimbus Inc.", "nimbus")
    unrelated = repo.insert_company(db_conn, "Cumulus", "cumulus")
    repo.insert_company_alias(db_conn, unrelated, "Nimbus Two", "nimbus two")

    result = repo.find_companies_by_normalized_name(db_conn, "nimbus")

    assert [company.company_id for company in result] == sorted([by_name, by_alias, by_both])
    # Each identity keeps its own original name; nothing was merged.
    assert {company.name for company in result} == {"Nimbus", "Nimbus Cloud Systems", "NIMBUS"}


def test_find_with_no_match_returns_empty_list(db_conn):
    repo.insert_company(db_conn, "Acme", "acme")
    assert repo.find_companies_by_normalized_name(db_conn, "nobody") == []


def test_find_is_exact_and_injection_safe(db_conn):
    repo.insert_company(db_conn, "Acme", "acme")

    assert repo.find_companies_by_normalized_name(db_conn, "ACME") == []
    assert repo.find_companies_by_normalized_name(db_conn, "acm%") == []
    assert repo.find_companies_by_normalized_name(db_conn, "' OR '1'='1") == []
    row = db_conn.execute("SELECT count(*) FROM companies").fetchone()
    assert row == (1,)


# --- exclusions --------------------------------------------------------------


def test_insert_and_get_exclusion(db_conn):
    company_id = repo.insert_company(db_conn, "Applied Co", "applied")
    repo.insert_company_exclusion(
        db_conn, company_id, dt.date(2030, 1, 15), dt.date(2030, 5, 15),
        excluded_at_is_estimated=False, reason="applied",
    )

    assert repo.get_company_exclusion(db_conn, company_id) == CompanyExclusion(
        company_id, dt.date(2030, 1, 15), dt.date(2030, 5, 15), False, "applied"
    )


def test_indefinite_estimated_exclusion(db_conn):
    company_id = repo.insert_company(db_conn, "Legacy Co", "legacy")
    repo.insert_company_exclusion(
        db_conn, company_id, dt.date(2030, 1, 15), None, excluded_at_is_estimated=True
    )

    assert repo.get_company_exclusion(db_conn, company_id) == CompanyExclusion(
        company_id, dt.date(2030, 1, 15), None, True, None
    )


def test_get_exclusion_for_company_without_exclusion_is_none(db_conn):
    company_id = repo.insert_company(db_conn, "Eligible Co", "eligible")
    assert repo.get_company_exclusion(db_conn, company_id) is None
    assert repo.get_active_company_exclusion(db_conn, company_id, dt.date(2030, 1, 1)) is None


def test_second_exclusion_is_rejected_and_original_is_preserved(db_conn):
    company_id = repo.insert_company(db_conn, "Repeat Ltd", "repeat")
    repo.insert_company_exclusion(
        db_conn, company_id, dt.date(2030, 1, 1), dt.date(2030, 5, 1),
        excluded_at_is_estimated=True, reason="original",
    )

    with pytest.raises(errors.UniqueViolation):
        with db_conn.transaction():
            repo.insert_company_exclusion(
                db_conn, company_id, dt.date(2030, 6, 1), None,
                excluded_at_is_estimated=False, reason="replacement",
            )

    assert repo.get_company_exclusion(db_conn, company_id) == CompanyExclusion(
        company_id, dt.date(2030, 1, 1), dt.date(2030, 5, 1), True, "original"
    )


def test_exclusion_for_missing_company_is_rejected(db_conn):
    with pytest.raises(errors.ForeignKeyViolation):
        with db_conn.transaction():
            repo.insert_company_exclusion(
                db_conn, missing_company_id(db_conn), dt.date(2030, 1, 1), None,
                excluded_at_is_estimated=False,
            )


def test_database_check_constraint_backs_up_python_validation(db_conn):
    # Bypass the repository's ValueError to prove the schema enforces it too.
    company_id = repo.insert_company(db_conn, "Backwards Inc", "backwards")
    with pytest.raises(errors.CheckViolation):
        with db_conn.transaction():
            db_conn.execute(
                "INSERT INTO company_exclusions (company_id, excluded_at, excluded_until) "
                "VALUES (%s, %s, %s)",
                (company_id, dt.date(2030, 5, 2), dt.date(2030, 5, 1)),
            )
    with pytest.raises(ValueError):
        repo.insert_company_exclusion(
            db_conn, company_id, dt.date(2030, 5, 2), dt.date(2030, 5, 1),
            excluded_at_is_estimated=False,
        )
    assert repo.get_company_exclusion(db_conn, company_id) is None


@pytest.mark.parametrize(
    "excluded_until, as_of, active",
    [
        (dt.date(2030, 5, 15), dt.date(2030, 1, 14), False),  # before it starts
        (dt.date(2030, 5, 15), dt.date(2030, 1, 15), True),   # first day
        (dt.date(2030, 5, 15), dt.date(2030, 5, 14), True),   # last excluded day
        (dt.date(2030, 5, 15), dt.date(2030, 5, 15), False),  # expiration day
        (None, dt.date(2099, 12, 31), True),                  # indefinite
    ],
)
def test_active_exclusion_sql_matches_python_semantics(db_conn, excluded_until, as_of, active):
    company_id = repo.insert_company(db_conn, "Window Co", "window")
    repo.insert_company_exclusion(
        db_conn, company_id, dt.date(2030, 1, 15), excluded_until,
        excluded_at_is_estimated=False,
    )
    stored = repo.get_company_exclusion(db_conn, company_id)
    assert stored is not None

    result = repo.get_active_company_exclusion(db_conn, company_id, as_of)

    assert (result is not None) is active
    assert stored.is_active(as_of) is active
    if active:
        assert result == stored


# --- transaction ownership ---------------------------------------------------


def test_repository_functions_do_not_end_the_callers_transaction(db_conn):
    # db_conn is inside the fixture's rollback-only transaction. If any function
    # committed or rolled back, the connection would no longer be INTRANS.
    intrans = psycopg.pq.TransactionStatus.INTRANS
    company_id = repo.insert_company(db_conn, "Owned Co", "owned")
    assert transaction_status(db_conn) == intrans
    repo.insert_company_alias(db_conn, company_id, "Owned", "owned co")
    repo.find_companies_by_normalized_name(db_conn, "owned")
    repo.insert_company_exclusion(
        db_conn, company_id, dt.date(2030, 1, 1), None, excluded_at_is_estimated=False
    )
    repo.get_active_company_exclusion(db_conn, company_id, dt.date(2030, 2, 1))
    assert transaction_status(db_conn) == intrans


def test_caller_rollback_discards_company_alias_and_exclusion_together(db_conn):
    class _Abort(Exception):
        pass

    with pytest.raises(_Abort):
        with db_conn.transaction():
            company_id = repo.insert_company(db_conn, "Atomic Co", "atomic")
            repo.insert_company_alias(db_conn, company_id, "Atomic", "atomic inc")
            repo.insert_company_exclusion(
                db_conn, company_id, dt.date(2030, 1, 1), None,
                excluded_at_is_estimated=False,
            )
            raise _Abort

    assert repo.get_company(db_conn, company_id) is None
    assert repo.get_company_aliases(db_conn, company_id) == []
    assert repo.get_company_exclusion(db_conn, company_id) is None


def test_uncommitted_repository_writes_are_invisible_to_other_connections(
    empty_schema, open_test_connection
):
    conn, schema_name = empty_schema
    db.initialize_schema(conn)
    repo.insert_company(conn, "Invisible Co", "invisible")

    with open_test_connection() as observer:
        row = observer.execute(
            "SELECT to_regnamespace(%s) IS NULL", (schema_name,)
        ).fetchone()
    assert row == (True,)
