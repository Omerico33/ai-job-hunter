"""Unit tests for job_hunter.exclusion_service.

No database is used. The pure ``plan_*`` functions are tested directly; the
transactional operations run against an in-memory fake of the repository
primitives they call. All data is synthetic.
"""

from __future__ import annotations

from datetime import date
from unittest import mock

import psycopg
import pytest

from job_hunter import company_repository as repo
from job_hunter import exclusion_service as svc
from job_hunter.company_repository import (
    CompanyExclusion,
    ExclusionOperation,
    ExclusionSnapshot,
    ExclusionSource,
)
from job_hunter.exclusion_service import (
    ActiveExclusionError,
    CompanyNotFoundError,
    ExclusionConflictError,
    ExclusionNotFoundError,
    plan_cancel,
    plan_create,
    plan_edit,
    plan_reexclude,
)

JAN_15 = date(2030, 1, 15)
MAY_15 = date(2030, 5, 15)
MANUAL = ExclusionSource.MANUAL


def record(excluded_at=JAN_15, excluded_until=MAY_15, estimated=False, reason=None):
    return CompanyExclusion(7, excluded_at, excluded_until, estimated, reason)


def snap(excluded_at=JAN_15, excluded_until=MAY_15, estimated=False, reason=None):
    return ExclusionSnapshot(excluded_at, excluded_until, estimated, reason)


# --- plan_create -------------------------------------------------------------


def test_create_without_record_returns_requested():
    assert plan_create(None, snap()) == snap()


def test_create_identical_record_is_noop():
    assert plan_create(record(reason="x"), snap(reason="x")) is None


@pytest.mark.parametrize(
    "current",
    [
        record(excluded_until=date(2030, 6, 1)),         # active, different end
        record(excluded_until=None),                     # indefinite
        record(excluded_at=date(2020, 1, 1), excluded_until=date(2020, 5, 1)),  # expired
        record(estimated=True),                          # only the flag differs
        record(reason="other"),                          # only the reason differs
    ],
)
def test_create_over_different_record_is_rejected(current):
    with pytest.raises(ExclusionConflictError):
        plan_create(current, snap())


# --- plan_reexclude ----------------------------------------------------------

EXPIRED = record(excluded_at=date(2029, 1, 1), excluded_until=date(2029, 5, 1))
NEW_PERIOD = snap(excluded_at=date(2030, 1, 15), excluded_until=date(2030, 5, 15))


def test_reexclude_after_expiration_returns_requested():
    assert plan_reexclude(EXPIRED, NEW_PERIOD, date(2030, 1, 15)) == NEW_PERIOD


def test_reexclude_on_expiration_day_is_allowed():
    requested = snap(excluded_at=date(2029, 5, 1), excluded_until=date(2029, 9, 1))
    assert plan_reexclude(EXPIRED, requested, date(2029, 5, 1)) == requested


def test_reexclude_on_last_excluded_day_is_rejected():
    with pytest.raises(ActiveExclusionError):
        plan_reexclude(EXPIRED, NEW_PERIOD, date(2029, 4, 30))


def test_reexclude_over_indefinite_exclusion_is_rejected():
    with pytest.raises(ActiveExclusionError):
        plan_reexclude(record(excluded_until=None), NEW_PERIOD, date(2099, 1, 1))


def test_reexclude_over_future_dated_exclusion_is_rejected():
    future = record(excluded_at=date(2031, 1, 1), excluded_until=date(2031, 5, 1))
    with pytest.raises(ActiveExclusionError):
        plan_reexclude(future, NEW_PERIOD, date(2030, 1, 15))


def test_reexclude_without_record_is_rejected():
    with pytest.raises(ExclusionNotFoundError):
        plan_reexclude(None, NEW_PERIOD, date(2030, 1, 15))


def test_repeated_reexclude_is_noop_even_while_the_new_period_is_active():
    current = CompanyExclusion(7, *(getattr(NEW_PERIOD, f) for f in (
        "excluded_at", "excluded_until", "excluded_at_is_estimated", "reason")))
    assert plan_reexclude(current, NEW_PERIOD, date(2030, 2, 1)) is None


def test_reexclude_overlapping_the_previous_period_is_rejected():
    overlapping = snap(excluded_at=date(2029, 4, 1), excluded_until=date(2029, 9, 1))
    with pytest.raises(ValueError):
        plan_reexclude(EXPIRED, overlapping, date(2029, 6, 1))


def test_reexclude_after_cancelled_future_exclusion_is_allowed():
    # Cancelling a future-dated exclusion leaves a zero-length record.
    cancelled = record(excluded_at=date(2031, 1, 1), excluded_until=date(2031, 1, 1))
    assert plan_reexclude(cancelled, NEW_PERIOD, date(2030, 1, 15)) == NEW_PERIOD


# --- plan_edit ---------------------------------------------------------------


def test_edit_extension_and_shortening():
    current = record()
    longer = snap(excluded_until=date(2030, 9, 15))
    shorter = snap(excluded_until=date(2030, 2, 15))
    assert plan_edit(current, longer) == longer
    assert plan_edit(current, shorter) == shorter


def test_edit_to_indefinite_and_back():
    assert plan_edit(record(), snap(excluded_until=None)) == snap(excluded_until=None)
    assert plan_edit(record(excluded_until=None), snap()) == snap()


def test_edit_identical_is_noop():
    assert plan_edit(record(estimated=True, reason="r"), snap(estimated=True, reason="r")) is None


def test_edit_without_record_is_rejected():
    with pytest.raises(ExclusionNotFoundError):
        plan_edit(None, snap())


# --- plan_cancel -------------------------------------------------------------


def test_cancel_active_exclusion_ends_it_on_as_of_and_preserves_other_fields():
    current = record(estimated=True, reason="legacy")
    assert plan_cancel(current, date(2030, 3, 1)) == snap(
        excluded_until=date(2030, 3, 1), estimated=True, reason="legacy"
    )


def test_cancel_indefinite_exclusion():
    assert plan_cancel(record(excluded_until=None), date(2030, 3, 1)) == snap(
        excluded_until=date(2030, 3, 1)
    )


def test_cancel_on_first_day_produces_zero_length_record():
    assert plan_cancel(record(), JAN_15) == snap(excluded_until=JAN_15)


def test_cancel_future_dated_exclusion_ends_it_on_its_start_date():
    future = record(excluded_at=date(2031, 1, 1), excluded_until=date(2031, 5, 1))
    resulting = plan_cancel(future, date(2030, 3, 1))
    assert resulting == snap(excluded_at=date(2031, 1, 1), excluded_until=date(2031, 1, 1))
    cancelled = CompanyExclusion(7, resulting.excluded_at, resulting.excluded_until, False, None)
    assert not cancelled.is_active(date(2031, 1, 1))


def test_cancel_expired_exclusion_is_noop():
    assert plan_cancel(record(), MAY_15) is None
    assert plan_cancel(record(), date(2031, 1, 1)) is None


def test_repeated_cancel_is_noop():
    once = plan_cancel(record(), date(2030, 3, 1))
    current = CompanyExclusion(7, once.excluded_at, once.excluded_until, False, None)
    assert plan_cancel(current, date(2030, 3, 1)) is None
    assert plan_cancel(current, date(2030, 4, 1)) is None


def test_repeated_cancel_of_future_dated_exclusion_is_noop():
    once = record(excluded_at=date(2031, 1, 1), excluded_until=date(2031, 1, 1))
    assert plan_cancel(once, date(2030, 3, 1)) is None


def test_cancel_without_record_is_rejected():
    with pytest.raises(ExclusionNotFoundError):
        plan_cancel(None, date(2030, 3, 1))


# --- transactional operations against a fake repository ---------------------


class FakeTransaction:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        self.store.calls.append("begin")
        self.saved = (dict(self.store.exclusions), list(self.store.history))
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.store.exclusions, self.store.history = self.saved
            self.store.calls.append("rollback")
        else:
            self.store.calls.append("commit")
        return False


class FakeStore:
    """In-memory stand-in for the repository primitives used by the service."""

    def __init__(self, companies=(7,)):
        self.companies = set(companies)
        self.exclusions: dict[int, CompanyExclusion] = {}
        self.history: list[tuple] = []
        self.calls: list[str] = []
        self.fail_history = False

    def lock_company(self, conn, company_id):
        self.calls.append("lock")
        return company_id in self.companies

    def get_company(self, conn, company_id):
        return repo.Company(company_id, "Synthetic", "synthetic") if company_id in self.companies else None

    def get_company_exclusion(self, conn, company_id, *, for_update=False):
        self.calls.append("read_for_update" if for_update else "read")
        return self.exclusions.get(company_id)

    def get_active_company_exclusion(self, conn, company_id, as_of):
        current = self.exclusions.get(company_id)
        return current if current is not None and current.is_active(as_of) else None

    def insert_company_exclusion(self, conn, company_id, excluded_at, excluded_until, *,
                                 excluded_at_is_estimated, reason=None):
        self.calls.append("insert")
        assert company_id not in self.exclusions
        self.exclusions[company_id] = CompanyExclusion(
            company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason)

    def update_company_exclusion(self, conn, company_id, excluded_at, excluded_until, *,
                                 excluded_at_is_estimated, reason):
        self.calls.append("update")
        assert company_id in self.exclusions
        self.exclusions[company_id] = CompanyExclusion(
            company_id, excluded_at, excluded_until, excluded_at_is_estimated, reason)

    def insert_exclusion_history_event(self, conn, company_id, operation, source, *,
                                       previous, resulting, event_reason=None):
        self.calls.append("history")
        if self.fail_history:
            raise psycopg.errors.CheckViolation("synthetic failure")
        self.history.append((company_id, operation, source, previous, resulting, event_reason))
        return len(self.history)


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore()
    for name in ("lock_company", "get_company", "get_company_exclusion",
                 "get_active_company_exclusion", "insert_company_exclusion",
                 "update_company_exclusion", "insert_exclusion_history_event"):
        monkeypatch.setattr(svc.repo, name, getattr(fake, name))
    return fake


@pytest.fixture
def conn(store):
    connection = mock.MagicMock(spec=psycopg.Connection)
    connection.transaction.side_effect = lambda: FakeTransaction(store)
    return connection


def create(conn, **overrides):
    kwargs = dict(excluded_at=JAN_15, excluded_until=MAY_15,
                  excluded_at_is_estimated=False, reason=None, source=MANUAL)
    kwargs.update(overrides)
    return svc.create_exclusion(conn, 7, **kwargs)


def test_create_writes_record_and_history_atomically_in_order(conn, store):
    change = create(conn, reason="applied", source=ExclusionSource.APPLY_FEEDBACK,
                    event_reason="user applied")

    assert change == svc.ExclusionChange(True, record(reason="applied"), 1)
    assert store.calls == ["begin", "lock", "read_for_update", "insert", "history", "commit"]
    assert store.history == [(7, ExclusionOperation.CREATE, ExclusionSource.APPLY_FEEDBACK,
                              None, snap(reason="applied"), "user applied")]
    conn.commit.assert_not_called()
    conn.rollback.assert_not_called()


def test_repeated_identical_create_writes_nothing(conn, store):
    create(conn)
    store.calls.clear()

    change = create(conn)

    assert change == svc.ExclusionChange(False, record(), None)
    assert store.calls == ["begin", "lock", "read_for_update", "commit"]
    assert len(store.history) == 1


def test_create_for_missing_company_is_rejected(conn, store):
    store.companies.clear()
    with pytest.raises(CompanyNotFoundError):
        create(conn)
    assert store.calls == ["begin", "lock", "rollback"]


def test_conflicting_create_writes_nothing(conn, store):
    create(conn)
    with pytest.raises(ExclusionConflictError):
        create(conn, excluded_until=date(2030, 9, 15))
    assert store.exclusions[7] == record()
    assert len(store.history) == 1


def test_history_failure_rolls_back_the_record(conn, store):
    store.fail_history = True
    with pytest.raises(psycopg.errors.CheckViolation):
        create(conn)
    assert store.exclusions == {}
    assert store.history == []
    assert store.calls[-1] == "rollback"


def test_invalid_dates_fail_before_any_database_call(conn, store):
    with pytest.raises(ValueError):
        create(conn, excluded_at=MAY_15, excluded_until=JAN_15)
    assert store.calls == []


def test_unknown_source_is_rejected_before_any_database_call(conn, store):
    with pytest.raises(ValueError):
        create(conn, source=ExclusionSource.UNKNOWN)
    with pytest.raises(ValueError):
        svc.cancel_exclusion(conn, 7, as_of=JAN_15, source="UNKNOWN")
    assert store.calls == []


def test_invalid_source_string_is_rejected(conn, store):
    with pytest.raises(ValueError):
        create(conn, source="ROBOT")
    assert store.calls == []


def test_operation_arguments_are_keyword_only(conn):
    with pytest.raises(TypeError):
        svc.create_exclusion(conn, 7, JAN_15, MAY_15, False, None, MANUAL)  # type: ignore[misc]
    with pytest.raises(TypeError):
        svc.cancel_exclusion(conn, 7, JAN_15, MANUAL)  # type: ignore[misc]


def test_reexclude_updates_record_and_records_previous_state(conn, store):
    create(conn, excluded_at=date(2029, 1, 1), excluded_until=date(2029, 5, 1))

    change = svc.reexclude_company(
        conn, 7, as_of=date(2030, 1, 15), excluded_at=JAN_15, excluded_until=MAY_15,
        excluded_at_is_estimated=False, source=ExclusionSource.APPLY_FEEDBACK,
    )

    assert change.changed and change.exclusion == record()
    _cid, operation, source, previous, resulting, _ = store.history[-1]
    assert operation is ExclusionOperation.REEXCLUDE
    assert source is ExclusionSource.APPLY_FEEDBACK
    assert previous == snap(excluded_at=date(2029, 1, 1), excluded_until=date(2029, 5, 1))
    assert resulting == snap()
    assert "update" in store.calls


def test_reexclude_does_not_extend_an_active_exclusion(conn, store):
    create(conn)
    with pytest.raises(ActiveExclusionError):
        svc.reexclude_company(
            conn, 7, as_of=date(2030, 3, 1), excluded_at=date(2030, 3, 1),
            excluded_until=date(2030, 7, 1), excluded_at_is_estimated=False, source=MANUAL,
        )
    assert store.exclusions[7] == record()
    assert len(store.history) == 1


def test_edit_and_cancel_record_previous_and_resulting(conn, store):
    create(conn, excluded_at_is_estimated=True, reason="legacy",
           source=ExclusionSource.LEGACY_IMPORT)
    svc.edit_exclusion(conn, 7, excluded_at=JAN_15, excluded_until=None,
                       excluded_at_is_estimated=True, reason="legacy", source=MANUAL,
                       event_reason="make indefinite")
    change = svc.cancel_exclusion(conn, 7, as_of=date(2030, 3, 1), source=MANUAL)

    assert change.exclusion == record(excluded_until=date(2030, 3, 1), estimated=True, reason="legacy")
    operations = [event[1] for event in store.history]
    assert operations == [ExclusionOperation.CREATE, ExclusionOperation.EDIT, ExclusionOperation.CANCEL]
    # Each event's previous state is the preceding event's resulting state.
    for before, after in zip(store.history, store.history[1:]):
        assert after[3] == before[4]
    assert store.history[-1][4] == store.exclusions[7].snapshot()


def test_noop_cancel_and_edit_record_nothing(conn, store):
    create(conn)
    assert not svc.cancel_exclusion(conn, 7, as_of=MAY_15, source=MANUAL).changed
    assert not svc.edit_exclusion(conn, 7, excluded_at=JAN_15, excluded_until=MAY_15,
                                  excluded_at_is_estimated=False, reason=None,
                                  source=MANUAL).changed
    assert len(store.history) == 1


def test_cancel_and_edit_without_record_are_rejected(conn, store):
    with pytest.raises(ExclusionNotFoundError):
        svc.cancel_exclusion(conn, 7, as_of=JAN_15, source=MANUAL)
    with pytest.raises(ExclusionNotFoundError):
        svc.edit_exclusion(conn, 7, excluded_at=JAN_15, excluded_until=None,
                           excluded_at_is_estimated=False, reason=None, source=MANUAL)
    assert store.history == []


# --- is_company_eligible -----------------------------------------------------


@pytest.mark.parametrize(
    "as_of, eligible",
    [
        (date(2030, 1, 14), True),   # before a future-dated exclusion starts
        (JAN_15, False),             # first excluded day
        (date(2030, 5, 14), False),  # last excluded day
        (MAY_15, True),              # eligible again on excluded_until
    ],
)
def test_eligibility_boundaries(conn, store, as_of, eligible):
    create(conn)
    assert svc.is_company_eligible(conn, 7, as_of=as_of) is eligible


def test_company_without_exclusion_is_eligible(conn, store):
    assert svc.is_company_eligible(conn, 7, as_of=JAN_15) is True


def test_indefinite_exclusion_is_never_eligible(conn, store):
    create(conn, excluded_until=None)
    assert svc.is_company_eligible(conn, 7, as_of=date(2099, 12, 31)) is False


def test_eligibility_of_missing_company_is_an_error(conn, store):
    with pytest.raises(CompanyNotFoundError):
        svc.is_company_eligible(conn, 999, as_of=JAN_15)


def test_eligibility_requires_explicit_as_of(conn):
    with pytest.raises(TypeError):
        svc.is_company_eligible(conn, 7)  # type: ignore[call-arg]
