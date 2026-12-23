# Jobs CSV import

`python -m job_hunter.import_jobs_csv` stores the jobs of a CSV file in
PostgreSQL and makes the file the active dataset of its source. It needs
`DATABASE_URL` and a migrated database.

```bash
# Once after updating the code: apply pending migrations
python -c "from job_hunter import db, migrations
with db.connect() as conn: print(migrations.apply_migrations(conn))"

python -m job_hunter.import_jobs_csv FILE            # dry run, writes nothing
python -m job_hunter.import_jobs_csv FILE --apply
```

| Option | Meaning |
| --- | --- |
| `--source NAME` | CSV source whose active dataset is replaced (default: `linsrael`) |
| `--max-listed N` | List at most N problems or conflicts (default: 20) |

The output contains counts, row numbers and column names, never cell contents.
Rows are numbered from 1 without the header and blank lines.

Exit codes: 0 success, including "nothing to do"; 1 refused, failed, or unknown
outcome (see below); 2 invalid input.

## File format

UTF-8 (with or without BOM), comma separated, with a header row. Columns are
found by name. `title`, `company_name`, `location`, `experience_level`,
`work_type`, `job_classification`, `applications_count`, `job_url`, `apply_url`
and `description` must exist. `poster_full_name` and `poster_profile_url` are
never stored. Other columns are ignored and counted.

Only `job_url` needs a value in every row. A file with any problem is rejected
as a whole, and all problems found are reported. A file without any jobs, for
example with only a header, is rejected too, in the dry run and with `--apply`. No job is filtered by its
contents. `description` is stored as a preview, not as a complete description.

## Job identity

- **LinkedIn**: the job ID in the URL, regardless of subdomain, title and
  parameters.
- **Other URLs**: the URL itself. Only the case of scheme and host, default
  ports, and pure tracking parameters (`utm_*`, `gclid`, `fbclid`, `msclkid`)
  are ignored. All other parameters may identify a job and are kept.

Jobs are never matched by company name and title.

## Duplicate rows

Rows with the same identity become one job. The most complete row is used, and
missing values are filled from the others; the order of the rows does not
matter. Rows that disagree are reported.

If the rows name different employers, none is chosen: `company_name` stays empty
and `conflicting_company_names` holds all of them. Company exclusion checks must
take these names into account.

## What an import changes

- The whole import is one transaction. After any failure before the commit the
  previous dataset is still active and unchanged.
- Jobs missing from the new file are kept but no longer active. A job that
  returns keeps its ID.
- The list of jobs in a file is stored only while the file is active. The jobs
  themselves, file metadata and the import log are kept permanently.
- Importing the active file again changes nothing. Importing an older file
  reactivates its dataset: its job list is rebuilt from the file, and the job
  data in it is restored.
- `content_hash` changes only with the title, company, location, experience
  level, work type, classification or description. URLs and the number of
  applications are updated without marking the job as changed.
- `company_id` is never set by an import. It is cleared if the file names
  another employer than before.

## Connection loss during the commit

If the connection is lost while the import is being committed, the command
cannot know whether PostgreSQL completed the commit, and says so. The import was
saved either completely or not at all; it is never partial. To recover:

1. Run the same command with the same file **without** `--apply`.
2. If it reports that the file is already the active dataset, the import was
   saved and nothing needs to be done.
3. Otherwise run it again with `--apply`.

Running it with `--apply` right away is safe too: an import that was saved is
recognized and changes nothing. Only if another file has been imported for the
source in the meantime would this make the older file active again.

For every other database error the command reports that nothing was written.

## Changing the ingestion rules (developers)

`job_csv.INGESTION_VERSION` must be increased with every change to parsing,
identity, or duplicate rules **and with every change of
`CONTENT_HASH_VERSION`**. A file is recognized as already active by its SHA-256
and `INGESTION_VERSION` only. If just `CONTENT_HASH_VERSION` were increased,
importing the active file again would do nothing, and its jobs would keep hashes
of the old version until a different file is imported.

After increasing both, import the active file again with `--apply`. All of its
jobs are then reported as "Changed content". No migration is needed.

## Unusually small files

A valid file with far fewer jobs than usual, such as an incomplete export, is
currently accepted and deactivates all other jobs. Check "No longer active" in
the dry run before using `--apply`. A configurable protection will be
implemented together with the automatic downloader.
