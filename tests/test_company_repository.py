"""Unit tests for job_hunter.company_repository.

No database is used: the connection is a MagicMock constrained to the psycopg
Connection interface. All data is synthetic.
"""

from datetime import date
from unittest.mock import MagicMock

import psycopg
import pytest

from job_hunter.company_repository import (
    Company,
    CompanyAlias,
    CompanyExclusion,
    find_companies_by_normalized_name,
    get_active_company_exclusion,
    get_company,
    get_company_aliases,
    get_company_exclusion,
    insert_company,
    insert_company_alias,
    insert_company_exclusion,
)


def make_conn(*, fetchone=None, fetchall=None) -> MagicMock:
    conn = MagicMock(spec=psycopg.Connection)
    conn.execute.return_value.fetchone.return_value = fetchone
    conn.execute.return_value.fetchall.return_value = fetchall or []
    return conn


def executed(conn: MagicMock):
    """Return (query, params) of the single execute() call."""
    conn.execute.assert_called_once()
    query, params = conn.execute.call_args.args
    return query, params


def assert_no_transaction_control(conn: MagicMock) -> None:
    conn.commit.assert_not_called()
    conn.rollback.assert_not_called()
    conn.close.assert_not_called()
    conn.transaction.assert_not_called()


# --- insert_company (existing tests) -----------------------------------------


def test_insert_company_case1():
    conn = MagicMock(spec=psycopg.Connection)
    conn.execute.return_value.fetchone.return_value = (42,)
    assert insert_company(conn, "Acme Ltd.", "acme") == 42


def test_insert_company_case2():
    conn = MagicMock(spec=psycopg.Connection)
    conn.execute.return_value.fetchone.return_value = (42,)
    insert_company(conn, "Acme Ltd.", "acme")
    conn.execute.assert_called_once()
    query, params = conn.execute.call_args.args
    assert params[0] == "Acme Ltd." and params[1] == "acme"
    assert query.count("%s") == 2
    assert "Acme Ltd." not in query
    assert "acme" not in query


def test_insert_company_case3():
    conn = MagicMock(spec=psycopg.Connection)
    conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(RuntimeError):
        insert_company(conn, "Acme Ltd.", "acme")


def test_insert_company_case4():
    conn = MagicMock(spec=psycopg.Connection)
    conn.execute.side_effect = psycopg.OperationalError("Synthetic failure")
    with pytest.raises(psycopg.OperationalError):
        insert_company(conn, "Acme Ltd.", "acme")


def test_insert_company_case5():
    conn = MagicMock(spec=psycopg.Connection)
    conn.execute.return_value.fetchone.return_value = (42,)
    insert_company(conn, "Acme Ltd.", "acme")
    conn.commit.assert_not_called()
    conn.rollback.assert_not_called()
    conn.close.assert_not_called()


# --- get_company -------------------------------------------------------------


def test_get_company_returns_record():
    conn = make_conn(fetchone=(7, "Acme Ltd.", "acme"))
    assert get_company(conn, 7) == Company(7, "Acme Ltd.", "acme")


def test_get_company_missing_returns_none():
    conn = make_conn(fetchone=None)
    assert get_company(conn, 999) is None


def test_get_company_is_parameterized():
    conn = make_conn(fetchone=None)
    get_company(conn, 12345)
    query, params = executed(conn)
    assert params == (12345,)
    assert "%s" in query
    assert "12345" not in query


# --- find_companies_by_normalized_name ---------------------------------------


def test_find_companies_returns_all_matches_in_order():
    rows = [(1, "Nimbus One", "nimbus one"), (2, "Nimbus Two", "nimbus two")]
    conn = make_conn(fetchall=rows)
    assert find_companies_by_normalized_name(conn, "nimbus") == [
        Company(1, "Nimbus One", "nimbus one"),
        Company(2, "Nimbus Two", "nimbus two"),
    ]


def test_find_companies_no_match_returns_empty_list():
    conn = make_conn(fetchall=[])
    assert find_companies_by_normalized_name(conn, "unknown") == []


def test_find_companies_searches_names_and_aliases_without_duplicates():
    conn = make_conn(fetchall=[])
    find_companies_by_normalized_name(conn, "nimbus")
    query, _params = executed(conn)
    assert "companies" in query and "company_aliases" in query
    assert "normalized_name" in query and "normalized_alias" in query
    # UNION (not UNION ALL) deduplicates; ORDER BY makes results deterministic.
    assert "UNION" in query and "UNION ALL" not in query
    assert "ORDER BY company_id" in query


def test_find_companies_is_parameterized_against_injection():
    hostile = "x'; DROP TABLE companies; --"
    conn = make_conn(fetchall=[])
    find_companies_by_normalized_name(conn, hostile)
    query, params = executed(conn)
    assert params == {"normalized": hostile}
    assert hostile not in query
    assert query.count("%(normalized)s") == 2


# --- insert_company_alias ----------------------------------------------------


def test_insert_alias_returns_id_and_passes_parameters():
    conn = make_conn(fetchone=(5,))
    assert insert_company_alias(conn, 7, "ACME Corp", "acme") == 5
    query, params = executed(conn)
    assert params == (7, "ACME Corp", "acme")
    assert query.count("%s") == 3
    assert "ACME Corp" not in query
    assert "RETURNING alias_id" in query


def test_insert_alias_without_returned_row_raises():
    conn = make_conn(fetchone=None)
    with pytest.raises(RuntimeError):
        insert_company_alias(conn, 7, "ACME Corp", "acme")


def test_insert_duplicate_alias_propagates_unique_violation():
    conn = make_conn()
    conn.execute.side_effect = psycopg.errors.UniqueViolation("synthetic duplicate")
    with pytest.raises(psycopg.errors.UniqueViolation):
        insert_company_alias(conn, 7, "ACME", "acme")
    assert_no_transaction_control(conn)


def test_insert_alias_for_missing_company_propagates_foreign_key_violation():
    conn = make_conn()
    conn.execute.side_effect = psycopg.errors.ForeignKeyViolation("synthetic")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        insert_company_alias(conn, 999, "Ghost", "ghost")


# --- get_company_aliases -----------------------------------------------------


def test_get_company_aliases_returns_records():
    conn = make_conn(fetchall=[(1, 7, "ACME", "acme"), (2, 7, "Acme Co", "acme co")])
    assert get_company_aliases(conn, 7) == [
        CompanyAlias(1, 7, "ACME", "acme"),
        CompanyAlias(2, 7, "Acme Co", "acme co"),
    ]
    query, params = executed(conn)
    assert params == (7,)
    assert "ORDER BY alias_id" in query


def test_get_company_aliases_none_returns_empty_list():
    conn = make_conn(fetchall=[])
    assert get_company_aliases(conn, 7) == []


# --- insert_company_exclusion ------------------------------------------------


def test_insert_exclusion_passes_all_fields_as_parameters():
    conn = make_conn()
    insert_company_exclusion(
        conn, 7, date(2030, 1, 15), date(2030, 5, 15),
        excluded_at_is_estimated=False, reason="applied",
    )
    query, params = executed(conn)
    assert params == (7, date(2030, 1, 15), date(2030, 5, 15), False, "applied")
    assert query.count("%s") == 5
    assert "applied" not in query
    # Inserting must never silently replace an existing record.
    assert "ON CONFLICT" not in query.upper()
    assert "UPDATE" not in query.upper()


def test_insert_indefinite_estimated_exclusion():
    conn = make_conn()
    insert_company_exclusion(
        conn, 7, date(2030, 1, 15), None, excluded_at_is_estimated=True
    )
    _query, params = executed(conn)
    assert params == (7, date(2030, 1, 15), None, True, None)


def test_insert_exclusion_requires_explicit_estimation_flag():
    conn = make_conn()
    with pytest.raises(TypeError):
        insert_company_exclusion(conn, 7, date(2030, 1, 15), None)  # type: ignore[call-arg]
    conn.execute.assert_not_called()


def test_insert_exclusion_estimation_flag_is_keyword_only():
    conn = make_conn()
    with pytest.raises(TypeError):
        insert_company_exclusion(conn, 7, date(2030, 1, 15), None, True)  # type: ignore[misc]
    conn.execute.assert_not_called()


def test_insert_exclusion_ending_before_start_raises_before_sql():
    conn = make_conn()
    with pytest.raises(ValueError):
        insert_company_exclusion(
            conn, 7, date(2030, 5, 2), date(2030, 5, 1),
            excluded_at_is_estimated=False,
        )
    conn.execute.assert_not_called()


def test_insert_exclusion_ending_on_start_date_is_allowed():
    conn = make_conn()
    insert_company_exclusion(
        conn, 7, date(2030, 5, 1), date(2030, 5, 1), excluded_at_is_estimated=False
    )
    conn.execute.assert_called_once()


def test_insert_second_exclusion_propagates_unique_violation():
    conn = make_conn()
    conn.execute.side_effect = psycopg.errors.UniqueViolation("synthetic duplicate")
    with pytest.raises(psycopg.errors.UniqueViolation):
        insert_company_exclusion(
            conn, 7, date(2030, 1, 1), None, excluded_at_is_estimated=False
        )
    assert_no_transaction_control(conn)


def test_insert_exclusion_for_missing_company_propagates_foreign_key_violation():
    conn = make_conn()
    conn.execute.side_effect = psycopg.errors.ForeignKeyViolation("synthetic")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        insert_company_exclusion(
            conn, 999, date(2030, 1, 1), None, excluded_at_is_estimated=False
        )


# --- get_company_exclusion ---------------------------------------------------


def test_get_exclusion_returns_record():
    row = (7, date(2030, 1, 15), None, True, "synthetic")
    conn = make_conn(fetchone=row)
    assert get_company_exclusion(conn, 7) == CompanyExclusion(*row)
    _query, params = executed(conn)
    assert params == (7,)


def test_get_exclusion_missing_returns_none():
    conn = make_conn(fetchone=None)
    assert get_company_exclusion(conn, 7) is None


# --- get_active_company_exclusion --------------------------------------------


def test_get_active_exclusion_returns_record():
    row = (7, date(2030, 1, 15), date(2030, 5, 15), False, None)
    conn = make_conn(fetchone=row)
    assert get_active_company_exclusion(conn, 7, date(2030, 3, 1)) == CompanyExclusion(*row)


def test_get_active_exclusion_none_means_eligible():
    conn = make_conn(fetchone=None)
    assert get_active_company_exclusion(conn, 7, date(2030, 3, 1)) is None


def test_get_active_exclusion_is_parameterized_and_filters_by_date():
    conn = make_conn(fetchone=None)
    get_active_company_exclusion(conn, 7, date(2030, 3, 1))
    query, params = executed(conn)
    assert params == {"company_id": 7, "as_of": date(2030, 3, 1)}
    assert "2030" not in query
    assert "excluded_until IS NULL" in query


# --- CompanyExclusion.is_active ----------------------------------------------


@pytest.mark.parametrize(
    "excluded_at, excluded_until, as_of, expected",
    [
        (date(2030, 1, 15), date(2030, 5, 15), date(2030, 1, 14), False),  # not started
        (date(2030, 1, 15), date(2030, 5, 15), date(2030, 1, 15), True),   # first day
        (date(2030, 1, 15), date(2030, 5, 15), date(2030, 5, 14), True),   # last day
        (date(2030, 1, 15), date(2030, 5, 15), date(2030, 5, 15), False),  # expiration day
        (date(2030, 1, 15), None, date(2099, 12, 31), True),               # indefinite
        (date(2030, 1, 15), None, date(2030, 1, 14), False),               # indefinite, not started
        (date(2030, 1, 15), date(2030, 1, 15), date(2030, 1, 15), False),  # zero-length
    ],
)
def test_exclusion_is_active(excluded_at, excluded_until, as_of, expected):
    exclusion = CompanyExclusion(7, excluded_at, excluded_until, False, None)
    assert exclusion.is_active(as_of) is expected


# --- cross-cutting: exception propagation and transaction ownership ----------

_EXCLUSION_ROW = (1, date(2030, 1, 1), None, False, None)

# (test id, call, synthetic fetchone row, synthetic fetchall rows)
ALL_CALLS = [
    ("insert_company", lambda c: insert_company(c, "Acme", "acme"), (1,), []),
    ("get_company", lambda c: get_company(c, 1), (1, "Acme", "acme"), []),
    ("find_companies", lambda c: find_companies_by_normalized_name(c, "acme"),
     None, [(1, "Acme", "acme")]),
    ("insert_alias", lambda c: insert_company_alias(c, 1, "ACME", "acme"), (2,), []),
    ("get_aliases", lambda c: get_company_aliases(c, 1), None, [(2, 1, "ACME", "acme")]),
    ("insert_exclusion", lambda c: insert_company_exclusion(
        c, 1, date(2030, 1, 1), None, excluded_at_is_estimated=False), None, []),
    ("get_exclusion", lambda c: get_company_exclusion(c, 1), _EXCLUSION_ROW, []),
    ("get_active_exclusion",
     lambda c: get_active_company_exclusion(c, 1, date(2030, 1, 1)), _EXCLUSION_ROW, []),
]
_IDS = [entry[0] for entry in ALL_CALLS]


@pytest.mark.parametrize("_name, call, one, many", ALL_CALLS, ids=_IDS)
def test_database_errors_propagate_unchanged(_name, call, one, many):
    conn = make_conn(fetchone=one, fetchall=many)
    error = psycopg.OperationalError("synthetic failure")
    conn.execute.side_effect = error
    with pytest.raises(psycopg.OperationalError) as exc_info:
        call(conn)
    assert exc_info.value is error
    assert_no_transaction_control(conn)


@pytest.mark.parametrize("_name, call, one, many", ALL_CALLS, ids=_IDS)
def test_functions_never_manage_transactions(_name, call, one, many):
    conn = make_conn(fetchone=one, fetchall=many)
    call(conn)
    conn.execute.assert_called_once()
    assert_no_transaction_control(conn)
