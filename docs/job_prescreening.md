# Job pre-screening

`python -m job_hunter.prescreen_jobs` reports how many jobs of the active CSV
dataset the deterministic rules filter. It is read-only: it runs in a READ ONLY
transaction, and no result is stored. It needs `DATABASE_URL` and a migrated
database with an imported dataset (see `csv_import.md`).

```bash
python -m job_hunter.prescreen_jobs
```

| Option | Meaning |
| --- | --- |
| `--source NAME` | CSV source whose active dataset is screened (default: `linsrael`) |
| `--role-policy FILE` | JSON file that replaces lists of the default title policy |

Exclusions are evaluated for today's date in Asia/Jerusalem, which cannot be
overridden from the command line. Code can pass `as_of` to
`job_screening.screen_active_jobs`.

The output contains counts, never company names or job titles. Exit codes: 0
success; 1 failed, for example without an active dataset; 2 invalid input.

## How jobs are counted

Both conditions are evaluated for every job, so one job can meet both:

| Line | Jobs counted |
| --- | --- |
| Filtered by active company exclusions | All with an excluded employer, whatever their title |
| Clearly out-of-scope roles | All with a rejected title, whatever their employer |
| Counted in both lines above | Those meeting both conditions |
| Filtered in total | First line + second line − overlap |
| Retained for further examination | Examined − filtered in total |

The employer table counts every job exactly once, in the column `examined` for
all jobs and in `retained` for the retained ones. "Unresolved in total" is the
sum of its four unresolved lines.

## Employer matching

| Result | Condition | Can be filtered by an exclusion |
| --- | --- | --- |
| Explicitly resolved | The job has a `company_id` | Yes |
| Unique name match | Exactly one company has this name or alias | Yes, provisionally |
| Unknown company | No company has this name | No |
| No employer name | The job names no employer | No |
| Several companies match | The name or alias belongs to several companies | No |
| Conflicting names | The source names several employers | No |

- Names are compared exactly after normalization (case, whitespace, and suffixes
  such as "Ltd."). Similar names never match.
- An explicit `company_id` wins over the name, even if the name matches another
  company. An import clears it when the job names another employer.
- Conflicting names count as a unique match only if every one of them uniquely
  matches the same company, such as a name and its alias.
- An unresolved employer never causes a rejection, even if every known candidate
  is excluded. Such jobs are reported as "possibly an excluded company".
- No company, alias, or `company_id` is ever written.

A name match is not a verified identity. A retained job must not be recommended
before its employer is explicitly resolved and its eligibility checked again.

Exclusions follow the usual rules: active from `excluded_at` up to but not
including `excluded_until`, or without end. As nothing is stored, a job is
considered again by the first run after its employer's exclusion ends or is
cancelled.

## Title screening

A title is rejected only if it contains a phrase of a clearly managerial or
non-development role **and** no sign of development work outside that phrase.
"Engineering Manager" is rejected; "Engineering Manager / Tech Lead" and
"Backend Developer - Recruiter Platform" are kept. Missing, unknown, and
ambiguous titles are kept. No other field is considered, in particular neither
`job_classification` nor seniority, technology, or location.

Whole words are compared, ignoring case. Punctuation such as `,` `/` `|` `(`
and a hyphen between spaces separates parts of a title, and a phrase does not
match across parts unless it contains the same separator.

The defaults are in `job_hunter.role_screening`. A policy file replaces the
lists it contains and keeps the others:

```json
{
  "managerial_phrases": ["engineering manager", "group manager"],
  "non_development_phrases": ["recruiter", "accountant"]
}
```

| List | Effect |
| --- | --- |
| `managerial_phrases` | Rejected as managerial |
| `non_development_phrases` | Rejected as non-development |
| `development_terms` | Keep a title, whichever phrase matched |
| `technical_terms` | Keep a title from being rejected as non-development |

### Managerial roles: screening and full evaluation

The title screening is only a conservative first step. It filters clearly
managerial titles and keeps ambiguous or mixed ones, such as "Team Leader" or
"Engineering Manager / Tech Lead", because a title alone may be misleading.
Being kept does not mean that a role is acceptable.

The full job evaluation (not implemented yet) decides by the responsibilities in
the complete description:

| Responsibilities | Full evaluation |
| --- | --- |
| Actual people, team, project, or organizational management | Always rejected, even with substantial coding |
| Technical leadership, architecture, code ownership, mentoring, code reviews | Not management; no reason for rejection as managerial |

### Languages

The default phrases are English. Titles in other languages are kept unless
phrases for them are configured.
