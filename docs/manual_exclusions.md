# Manual company exclusions

`python -m job_hunter.manage_exclusions` adds, removes, edits and lists company
exclusions. It needs `DATABASE_URL` and a migrated database.

| Variable | Meaning |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string (required) |
| `JOB_HUNTER_EXCLUSION_MONTHS` | Default duration of new exclusions in calendar months (default: 4) |

The output contains company names. Do not run the command where logs are
public, such as GitHub Actions in a public repository.

## Commands

Every command except `list` selects a company with either `--name` or
`--company-id`. Names are compared exactly after normalization (case,
whitespace, and suffixes such as "Ltd."), against company names and aliases.

```bash
alias exclusions='python -m job_hunter.manage_exclusions'

# Exclude a company from today for the default duration
exclusions add --name "Acme Ltd."
# Use the actual application date, and another duration
exclusions add --name "Acme" --applied-on 2030-01-02 --months 6 --reason "applied"
exclusions add --name "Nimbus" --until 2030-03-01
exclusions add --company-id 7 --indefinite

# End an exclusion today
exclusions remove --name "Acme" --note "added by mistake"

# Change an existing exclusion
exclusions edit --name "Acme" --months 8
exclusions edit --name "Acme" --applied-on 2030-01-05
exclusions edit --company-id 7 --clear-reason

exclusions list
exclusions list --include-expired
exclusions find --name "acme"
exclusions add-alias --name "Acme" --alias "Acme Labs"
```

`--reason` is stored with the exclusion. `--note` explains one operation and is
stored only in the history.

Exit codes: 0 success, including "nothing was changed"; 1 refused or failed;
2 invalid input.

## Rules

- **Today** is the date in Asia/Jerusalem. It cannot be overridden from the
  command line. Application dates in the future are rejected.
- **Backdated exclusions** can already have expired, for example with
  `--applied-on` five months ago and a duration of four months. `add` and
  `edit` save them, exit with 0, and warn that the company is currently eligible.
- **Names and aliases** must not contain control characters or invisible
  formatting characters, such as the direction marks in pasted Hebrew text.
  Select a stored company whose name contains them by `--company-id`.
- `--until` is the first day on which the company is eligible again.
- **Repeating `add`** never extends an exclusion that has not ended. Without
  explicit terms, or with the same ones, nothing changes. With other terms
  (`--applied-on`, `--months`, `--until`, `--indefinite`, `--reason`) it is
  refused; use `edit`.
- **`add` after an exclusion has ended** renews it. The new period must not
  start before the previous one ended.
- **`edit`** keeps every field that is not given. A new `--applied-on` does not
  move the end date; add `--months` to recalculate it. The new date is no
  longer marked as estimated. Ended exclusions can be edited too, and a later
  end date makes them active again.
- **`remove`** keeps the record and its history.
- **Ambiguous names** are refused, and the matching companies are listed with
  their IDs. Run the command again with `--company-id`.
- **An alias that identifies another company** is refused unless
  `--allow-shared` is given. That name is ambiguous afterwards.
- If `add` finds a single existing company with the same normalized name, it
  uses that company and prints its stored name. If yours is a different
  company, add it under a distinguishable name, such as "Acme (Haifa)".

## Use from other interfaces

The rules are in `job_hunter.manual_exclusion_service`; the command line only
parses arguments and prints results:

```python
from job_hunter import db
from job_hunter.clock import operational_today
from job_hunter.manual_exclusion_service import CompanyRef, ExclusionEnd, add

with db.connect() as conn:
    result = add(conn, CompanyRef(name="Acme"), as_of=operational_today(),
                 end=ExclusionEnd(months=6))
```

A GitHub Actions workflow must pass its inputs through environment variables
and quote them (`--name="$COMPANY"`) instead of inserting `${{ inputs.* }}` into
the script, and must omit options whose input is empty.
