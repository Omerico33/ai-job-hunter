"""PostgreSQL integration tests for jobs and the CSV import (synthetic data).

Skipped unless RUN_DB_INTEGRATION=1; see tests/integration/conftest.py for the
safety guards and isolation.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from job_csv_data import csv_bytes, linkedin_url, row
from psycopg import errors

from job_hunter import company_repository, csv_import_service, db, import_jobs_csv
from job_hunter import job_repository as repo
from job_hunter.csv_import_service import (
    CsvImportError,
    ImportSummary,
    apply_import,
    plan_import,
)
from job_hunter.job_csv import JobDataset, parse_jobs_csv
from job_hunter.job_identity import JobIdentity, identify_job_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_DB_INTEGRATION") != "1",
        reason="PostgreSQL integration tests are disabled; set RUN_DB_INTEGRATION=1.",
    ),
]

DAY = timedelta(days=1)
T1 = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
SOURCE = "linsrael"

TABLES = ("jobs", "job_identities", "csv_datasets", "csv_dataset_jobs", "csv_imports",
          "active_csv_datasets")
IDENTITY_COLUMNS = {"jobs": "job_id", "csv_datasets": "dataset_id", "csv_imports": "import_id"}


def dataset(*rows) -> JobDataset:
    return parse_jobs_csv(csv_bytes(rows))


def dump(conn) -> dict[str, list[tuple]]:
    # Table names come only from the constant above.
    return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t in TABLES}


def sequences(conn) -> list[tuple]:
    result = []
    for table, column in IDENTITY_COLUMNS.items():
        name = conn.execute("SELECT pg_get_serial_sequence(%s, %s)", (table, column)).fetchone()[0]
        result.append(conn.execute(f"SELECT last_value, is_called FROM {name}").fetchone())
    return result


def job_id(conn, number: int) -> int | None:
    return repo.find_job_id(conn, identify_job_url(linkedin_url(number)))


def job(conn, number: int) -> repo.StoredJob:
    stored = repo.get_job(conn, job_id(conn, number))
    assert stored is not None
    return stored


def active_numbers(conn, candidates=range(1, 10)) -> set[int]:
    active = repo.get_active_job_ids(conn, SOURCE)
    return {n for n in candidates if job_id(conn, n) in active}


# --- importing ---------------------------------------------------------------


def test_initial_import(db_conn):
    data = dataset(row(1), row(2), row(1))
    summary = apply_import(db_conn, data, imported_at=T1)

    assert summary == ImportSummary(new_jobs=2, returning_jobs=0)
    assert active_numbers(db_conn) == {1, 2}
    stored = job(db_conn, 1)
    assert stored.title == "Engineer 1"
    assert stored.company_name == "Synthetic Company 1"
    assert stored.description_preview == "Build synthetic systems, part 1."
    assert stored.applications_count == "25"
    assert stored.company_id is None
    assert stored.content_hash == data.jobs[0].content_hash
    assert stored.first_seen_at == stored.last_seen_at == stored.content_changed_at == T1
    assert db_conn.execute(
        "SELECT source, file_sha256, file_size_bytes, row_count, job_count, duplicate_row_count "
        "FROM csv_datasets").fetchall() == [
        (SOURCE, data.file_sha256, data.file_size_bytes, 3, 2, 1)]
    assert db_conn.execute(
        "SELECT previous_dataset_id, imported_at, new_job_count FROM csv_imports"
    ).fetchall() == [(None, T1, 2)]
    assert "Poster" not in repr(dump(db_conn))


def test_default_import_time_is_now(db_conn):
    apply_import(db_conn, dataset(row(1)))
    assert abs(datetime.now(timezone.utc) - job(db_conn, 1).first_seen_at) < timedelta(minutes=1)


def test_missing_values_and_url_identities_are_stored(db_conn):
    url = "https://careers.example.com/job?id=7&utm_source=x"
    data = dataset(row(1, job_url=url, company_name="", apply_url="", title="", description=""))
    apply_import(db_conn, data)
    found = repo.find_job_id(db_conn, JobIdentity("url", "https://careers.example.com/job?id=7"))
    stored = repo.get_job(db_conn, found)
    assert (stored.title, stored.company_name, stored.apply_url, stored.description_preview) == (
        None, None, None, None)
    assert stored.job_url == url


def test_import_does_not_create_or_link_companies(db_conn):
    company_repository.insert_company(db_conn, "Synthetic Company 1", "synthetic company 1")
    apply_import(db_conn, dataset(row(1), row(2)))
    assert db_conn.execute("SELECT count(*) FROM companies").fetchone() == (1,)
    assert job(db_conn, 1).company_id is None


def test_identical_active_file_is_a_noop(db_conn):
    data = dataset(row(1), row(2))
    apply_import(db_conn, data, imported_at=T1)
    before = dump(db_conn), sequences(db_conn)

    summary = apply_import(db_conn, data, imported_at=T1 + DAY)

    assert summary.already_active
    assert (dump(db_conn), sequences(db_conn)) == before


def test_changed_content_and_metadata(db_conn):
    apply_import(db_conn, dataset(row(1), row(2), row(3)), imported_at=T1)
    before = {n: job(db_conn, n) for n in (1, 2, 3)}

    summary = apply_import(db_conn, dataset(
        row(1, description="Rewritten."), row(2, applications_count="99", apply_url=""), row(3),
    ), imported_at=T1 + DAY)

    assert summary == ImportSummary(changed_jobs=1, metadata_only_jobs=1, unchanged_jobs=1)
    changed, metadata, unchanged = (job(db_conn, n) for n in (1, 2, 3))
    assert [j.job_id for j in (changed, metadata, unchanged)] == [
        before[n].job_id for n in (1, 2, 3)]
    assert changed.description_preview == "Rewritten."
    assert changed.content_hash != before[1].content_hash
    assert changed.content_changed_at == T1 + DAY
    assert (metadata.applications_count, metadata.apply_url) == ("99", None)
    assert metadata.content_hash == before[2].content_hash
    assert metadata.content_changed_at == T1
    assert unchanged.content_changed_at == T1
    assert {j.first_seen_at for j in (changed, metadata, unchanged)} == {T1}
    assert {j.last_seen_at for j in (changed, metadata, unchanged)} == {T1 + DAY}


def test_removed_job_is_kept_inactive_and_returns_with_its_id(db_conn):
    apply_import(db_conn, dataset(row(1), row(2)), imported_at=T1)
    removed = job(db_conn, 2)

    summary = apply_import(db_conn, dataset(row(1), row(3)), imported_at=T1 + DAY)
    assert (summary.new_jobs, summary.deactivated_jobs) == (1, 1)
    assert active_numbers(db_conn) == {1, 3}
    assert job(db_conn, 2) == removed

    summary = apply_import(db_conn, dataset(row(2), row(3)), imported_at=T1 + 2 * DAY)
    assert (summary.new_jobs, summary.returning_jobs, summary.deactivated_jobs) == (0, 1, 1)
    assert active_numbers(db_conn) == {2, 3}
    returned = job(db_conn, 2)
    assert (returned.job_id, returned.first_seen_at, returned.last_seen_at) == (
        removed.job_id, T1, T1 + 2 * DAY)


def test_sequence_a_b_a_reactivates_the_first_dataset(db_conn):
    a = dataset(row(1), row(2))
    b = dataset(row(2, description="Rewritten."), row(3))
    apply_import(db_conn, a, imported_at=T1)
    first_ids = [job_id(db_conn, n) for n in (1, 2)]
    dataset_a = repo.get_active_dataset(db_conn, SOURCE)
    original = job(db_conn, 2)
    apply_import(db_conn, b, imported_at=T1 + DAY)
    assert active_numbers(db_conn) == {2, 3}

    assert plan_import(db_conn, a).reactivated
    summary = apply_import(db_conn, a, imported_at=T1 + 2 * DAY)

    assert summary == ImportSummary(reactivated=True, changed_jobs=1, unchanged_jobs=1,
                                    returning_jobs=1, deactivated_jobs=1)
    assert active_numbers(db_conn) == {1, 2}
    assert repo.get_active_dataset(db_conn, SOURCE) == dataset_a
    assert [job_id(db_conn, n) for n in (1, 2)] == first_ids
    assert job(db_conn, 2).content_hash == original.content_hash
    counts = {t: len(rows) for t, rows in dump(db_conn).items()}
    assert counts == {"jobs": 3, "job_identities": 3, "csv_datasets": 2, "csv_dataset_jobs": 2,
                      "csv_imports": 3, "active_csv_datasets": 1}


def members(conn) -> set[tuple[int, int, int]]:
    return set(conn.execute("SELECT dataset_id, job_id, row_number FROM csv_dataset_jobs"))


def test_only_the_active_dataset_of_each_source_has_members(db_conn):
    a, b = dataset(row(1), row(2)), dataset(row(2), row(3), row(4))
    apply_import(db_conn, a)
    members_of_a = members(db_conn)
    apply_import(db_conn, dataset(row(1), row(9)), "other")
    members_of_other = members(db_conn) - members_of_a
    assert len(members_of_a) == len(members_of_other) == 2

    apply_import(db_conn, b)
    active_b = repo.get_active_dataset(db_conn, SOURCE).dataset_id
    assert members(db_conn) - members_of_other == {
        (active_b, job_id(db_conn, n), position) for position, n in enumerate((2, 3, 4), 1)}
    assert members_of_other < members(db_conn)

    for data in (a, b, a):  # rebuilt exactly, however often the files alternate
        apply_import(db_conn, data)
    assert members(db_conn) == members_of_a | members_of_other


def test_replacing_a_dataset_keeps_everything_but_membership(db_conn):
    apply_import(db_conn, dataset(row(1), row(2)), imported_at=T1)
    company_id = resolve(db_conn, 1)
    # Stands for future tables (evaluations, feedback, progress) that refer to jobs.
    db_conn.execute("CREATE TABLE synthetic_progress (job_id BIGINT REFERENCES jobs)")
    db_conn.execute("INSERT INTO synthetic_progress SELECT job_id FROM jobs")
    before = dump(db_conn)

    apply_import(db_conn, dataset(row(3)), imported_at=T1 + DAY)

    after = dump(db_conn)
    for table in ("jobs", "job_identities", "csv_datasets", "csv_imports"):
        assert set(map(repr, before[table])) < set(map(repr, after[table]))
    assert job(db_conn, 1).company_id == company_id
    assert db_conn.execute("SELECT count(*) FROM synthetic_progress").fetchone() == (2,)


def test_sources_have_separate_active_datasets_but_share_jobs(db_conn):
    apply_import(db_conn, dataset(row(1), row(2)))
    summary = apply_import(db_conn, dataset(row(2), row(3)), "other")
    assert (summary.new_jobs, summary.deactivated_jobs) == (1, 0)
    assert active_numbers(db_conn) == {1, 2}
    assert repo.get_active_job_ids(db_conn, "other") == {job_id(db_conn, n) for n in (2, 3)}
    assert repo.get_active_job_ids(db_conn, "unknown") == set()


def test_new_ingestion_version_allows_reimport_of_the_active_file(db_conn, monkeypatch):
    data = dataset(row(1))
    apply_import(db_conn, data)
    monkeypatch.setattr(csv_import_service, "INGESTION_VERSION", 999)
    summary = apply_import(db_conn, data)
    assert not summary.already_active and summary.unchanged_jobs == 1
    assert len(dump(db_conn)["csv_datasets"]) == 2


# --- employers ---------------------------------------------------------------


def resolve(conn, number: int) -> int:
    company_id = company_repository.insert_company(conn, "Resolved", "resolved")
    conn.execute("UPDATE jobs SET company_id = %s WHERE job_id = %s",
                 (company_id, job_id(conn, number)))
    return company_id


def test_conflicting_employers_are_all_kept(db_conn):
    apply_import(db_conn, dataset(row(1, company_name="Nimbus"), row(1, company_name="Acme")))
    stored = job(db_conn, 1)
    assert stored.company_name is None
    assert stored.conflicting_company_names == ["Acme", "Nimbus"]
    assert db_conn.execute("SELECT employer_conflict_count, conflicting_job_count "
                           "FROM csv_datasets").fetchone() == (1, 1)


@pytest.mark.parametrize("change, kept", [
    ({"description": "Rewritten."}, True),
    ({"applications_count": "99"}, True),
    ({"company_name": "SYNTHETIC COMPANY 1 Ltd."}, True),
    ({"company_name": ""}, True),
    ({"company_name": "Someone Else"}, False),
])
def test_resolved_company_is_cleared_only_when_the_employer_changes(db_conn, change, kept):
    apply_import(db_conn, dataset(row(1)))
    company_id = resolve(db_conn, 1)
    summary = apply_import(db_conn, dataset(row(1, **change)))
    assert job(db_conn, 1).company_id == (company_id if kept else None)
    assert summary.employer_changed_jobs == (0 if kept else 1)


def test_employer_change_across_a_missing_name_clears_the_company(db_conn):
    apply_import(db_conn, dataset(row(1)))
    resolve(db_conn, 1)
    apply_import(db_conn, dataset(row(1, company_name="")))
    apply_import(db_conn, dataset(row(1, company_name="Someone Else")))
    assert job(db_conn, 1).company_id is None


# --- dry run and failures ----------------------------------------------------


def test_dry_run_writes_nothing_and_predicts_the_import(db_conn):
    apply_import(db_conn, dataset(row(1), row(2), row(3)), imported_at=T1)
    before = dump(db_conn), sequences(db_conn)
    data = dataset(row(1, title="New"), row(2), row(4))

    planned = plan_import(db_conn, data)

    assert (dump(db_conn), sequences(db_conn)) == before
    assert apply_import(db_conn, data) == planned
    assert planned == ImportSummary(new_jobs=1, changed_jobs=1, unchanged_jobs=1,
                                    deactivated_jobs=1)


def test_dry_run_transaction_is_read_only(db_conn, monkeypatch):
    def write(conn, *_args):
        repo.reserve_job_ids(conn, 1)

    monkeypatch.setattr(csv_import_service, "_compare", write)
    with pytest.raises(errors.ReadOnlySqlTransaction):
        plan_import(db_conn, dataset(row(1)))


@pytest.mark.parametrize("failing_step", [
    "mark_jobs_seen", "insert_jobs", "insert_dataset_jobs", "insert_csv_import",
    "activate_dataset", "delete_inactive_dataset_jobs",
])
def test_failure_at_any_step_preserves_the_active_dataset(db_conn, monkeypatch, failing_step):
    apply_import(db_conn, dataset(row(1), row(2)), imported_at=T1)
    before = dump(db_conn)
    real = getattr(repo, failing_step)

    def fail_after_writing(conn, *args, **kwargs):
        real(conn, *args, **kwargs)
        conn.execute("SELECT 1/0")

    with monkeypatch.context() as patch:
        patch.setattr(repo, failing_step, fail_after_writing)
        with pytest.raises(errors.DivisionByZero):
            apply_import(db_conn, dataset(row(1, title="New"), row(3)))
    assert dump(db_conn) == before

    # The same file can be imported once the cause is gone.
    assert apply_import(db_conn, dataset(row(1, title="New"), row(3))).new_jobs == 1


def test_failure_while_removing_old_membership_restores_it(db_conn, monkeypatch):
    a = dataset(row(1), row(2))
    apply_import(db_conn, a)
    apply_import(db_conn, dataset(row(3)))
    before = dump(db_conn)
    monkeypatch.setattr(repo, "delete_inactive_dataset_jobs",
                        lambda conn, source: conn.execute("SELECT 1/0"))
    with pytest.raises(errors.DivisionByZero):
        apply_import(db_conn, a)  # a reactivation
    assert dump(db_conn) == before


@pytest.mark.parametrize("operation", [plan_import, apply_import])
def test_empty_dataset_never_replaces_the_active_one(db_conn, operation):
    apply_import(db_conn, dataset(row(1), row(2)))
    before = dump(db_conn), sequences(db_conn)
    empty = JobDataset(file_sha256="0" * 64, file_size_bytes=1, row_count=0, jobs=())
    with pytest.raises(CsvImportError, match="no jobs"):
        operation(db_conn, empty)
    assert (dump(db_conn), sequences(db_conn)) == before


def test_two_identities_of_one_job_in_a_file_are_refused(db_conn):
    apply_import(db_conn, dataset(row(1)))
    other = "https://careers.example.com/1"
    db_conn.execute("INSERT INTO job_identities VALUES ('url', %s, %s)",
                    (other, job_id(db_conn, 1)))
    before = dump(db_conn)
    with pytest.raises(CsvImportError, match="same stored job"):
        apply_import(db_conn, dataset(row(1), row(2, job_url=other)))
    assert dump(db_conn) == before


def test_import_refuses_repeatable_read(committed_schema):
    conn = committed_schema()
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with pytest.raises(CsvImportError, match="READ COMMITTED"):
        apply_import(conn, dataset(row(1)))


@pytest.mark.parametrize("statement", [
    "UPDATE jobs SET content_hash = 'x'",
    "UPDATE jobs SET last_seen_at = first_seen_at - interval '1 day'",
    "UPDATE jobs SET conflicting_company_names = ARRAY['A', 'B']",  # and a company_name
    "UPDATE jobs SET company_name = NULL, conflicting_company_names = ARRAY['A']",
    "UPDATE csv_datasets SET job_count = 0",
    "UPDATE csv_datasets SET row_count = row_count + 1",
])
def test_check_constraints(db_conn, statement):
    apply_import(db_conn, dataset(row(1)))
    with pytest.raises(errors.CheckViolation), db_conn.transaction():
        db_conn.execute(statement)


def test_active_dataset_must_belong_to_its_source_and_jobs_cannot_be_deleted(db_conn):
    apply_import(db_conn, dataset(row(1)))
    active = repo.get_active_dataset(db_conn, SOURCE)
    with pytest.raises(errors.ForeignKeyViolation), db_conn.transaction():
        repo.activate_dataset(db_conn, "other", active.dataset_id, T1)
    with pytest.raises(errors.ForeignKeyViolation), db_conn.transaction():
        db_conn.execute("DELETE FROM jobs")


# --- concurrency -------------------------------------------------------------


@pytest.mark.parametrize("same_file", [False, True])
def test_concurrent_imports_run_one_after_the_other(
    committed_schema, background, wait_until_blocked, server_pid, same_file
):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)
    a = dataset(row(1), row(2))
    b = a if same_file else dataset(row(2), row(3))

    with first.transaction():
        apply_import(first, a)
        call = background(lambda: apply_import(second, b))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)
        # Readers are not blocked and still see the state before the import.
        assert repo.get_active_dataset(observer, SOURCE) is None

    if same_file:
        assert call.outcome() == ImportSummary(already_active=True, unchanged_jobs=2)
        assert active_numbers(observer) == {1, 2}
    else:
        assert call.outcome() == ImportSummary(new_jobs=1, unchanged_jobs=1, deactivated_jobs=1)
        assert active_numbers(observer) == {2, 3}
        assert observer.execute("SELECT count(*) FROM jobs").fetchone() == (3,)
    assert observer.execute("SELECT count(*) FROM csv_dataset_jobs").fetchone() == (2,)


def test_import_waiting_for_a_failed_one_starts_from_the_old_state(
    committed_schema, background, wait_until_blocked, server_pid
):
    first, second, observer = committed_schema(), committed_schema(), committed_schema()
    first_pid, second_pid = server_pid(first), server_pid(second)

    with first.transaction(force_rollback=True):
        apply_import(first, dataset(row(1)))
        call = background(lambda: apply_import(second, dataset(row(1), row(2))))
        wait_until_blocked(observer, call, waiter=second_pid, holder=first_pid)

    assert call.outcome() == ImportSummary(new_jobs=2)
    assert active_numbers(observer) == {1, 2}


# --- realistic size ----------------------------------------------------------


def test_dataset_of_realistic_size(db_conn):
    text = "Synthetic description. " * 13  # just under 300 characters
    numbers = range(1, 15_801)
    first = csv_bytes([*(row(n, description=f"{text}{n % 7}") for n in numbers),
                       *(row(n, description=f"{text}{n % 7}") for n in range(1, 201))])
    second = csv_bytes([row(n, description=f"{text}{n % 7}{'!' if n % 10 == 0 else ''}")
                        for n in range(501, 16_301)])

    a, b = parse_jobs_csv(first), parse_jobs_csv(second)
    assert (a.row_count, len(a.jobs), a.duplicate_row_count) == (16_000, 15_800, 200)
    assert apply_import(db_conn, a) == ImportSummary(new_jobs=15_800)
    summary = apply_import(db_conn, b)

    assert summary == ImportSummary(new_jobs=500, changed_jobs=1530, unchanged_jobs=13_770,
                                    deactivated_jobs=500)
    assert len(repo.get_active_job_ids(db_conn, SOURCE)) == 15_800
    assert db_conn.execute("SELECT count(*) FROM jobs").fetchone() == (16_300,)
    assert db_conn.execute("SELECT count(*) FROM csv_dataset_jobs").fetchone() == (15_800,)
    # Every job is linked to its own identity (rows were not mixed up in bulk).
    assert db_conn.execute(
        "SELECT count(*) FROM jobs JOIN job_identities USING (job_id) "
        "WHERE right(job_url, length(external_id)) = external_id "
        "AND title = 'Engineer ' || (external_id::bigint - 4000000000)"
    ).fetchone() == (16_300,)


# --- connection loss during the commit ---------------------------------------


@pytest.mark.parametrize("saved", [False, True])
def test_unknown_commit_outcome_is_recovered_by_repeating(
    committed_schema, server_pid, tmp_path, monkeypatch, capsys, saved
):
    path = tmp_path / "synthetic.csv"
    path.write_bytes(csv_bytes([row(1), row(2)]))
    observer = committed_schema()

    class LosesConnection(psycopg.Transaction):
        """Loses the connection just before or just after the COMMIT."""

        def __exit__(self, *exc_info):
            if saved:
                super().__exit__(*exc_info)
                raise psycopg.OperationalError("synthetic loss")
            observer.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
            return super().__exit__(*exc_info)

    conn = committed_schema()
    pid = server_pid(conn)
    conn.autocommit = False  # as db.connect() returns it
    with monkeypatch.context() as patch:
        patch.setattr(db, "connect", lambda: conn)
        original = conn.transaction
        # Only the first, outermost block is the one that commits.
        blocks = iter([lambda: LosesConnection(conn)])
        patch.setattr(conn, "transaction", lambda *a, **k: next(blocks, original)(*a, **k))
        assert import_jobs_csv.main([str(path), "--apply"]) == 1
    assert "unknown whether the import was saved" in capsys.readouterr().err
    assert len(repo.get_active_job_ids(observer, SOURCE)) == (2 if saved else 0)

    monkeypatch.setattr(db, "connect", committed_schema)
    assert import_jobs_csv.main([str(path), "--apply"]) == 0
    out = capsys.readouterr().out
    assert ("already the active dataset" in out) == saved
    assert len(repo.get_active_job_ids(observer, SOURCE)) == 2
    assert observer.execute("SELECT count(*) FROM csv_imports").fetchone() == (1,)
