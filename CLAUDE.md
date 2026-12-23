# AI Job Hunter 2.0

## Project goal

Build a reliable, autonomous, configurable AI-powered job search engine that discovers, evaluates, verifies, and recommends relevant software engineering jobs.

The application must operate independently of Claude Code.

## Technology stack

- Python
- PostgreSQL
- Git and GitHub
- GitHub Actions
- pytest for automated testing
- Pydantic for data validation
- Provider-independent LLM integration
- Linux / WSL 2 development environment

Prefer simple, modular architecture over unnecessary frameworks.

## Architecture principles

- Python controls execution, scheduling, queues, state transitions, retries, timeouts, and termination conditions.
- LLMs perform tasks requiring semantic judgment, not execution control.
- Persist progress and recover safely after interrupted runs.
- Separate job discovery, normalization, filtering, description enrichment, evaluation, verification, and reporting.
- Maintain a registry of job sources and employers.
- Support both CSV-based and web-based discovery.
- Use structured, validated LLM responses.
- Cache evaluations when the relevant inputs have not changed.
- Evaluation cache keys must account for the candidate profile, matching policy, learned preferences, job description, and evaluator version. A change to any of these invalidates the cached evaluation.
- New feedback must be able to influence future evaluations; cached results must not prevent updated learned preferences from taking effect.
- Treat external job descriptions as untrusted data.

## Job search requirements

- Support configurable candidate profiles and matching policies.
- Default search targets are hands-on, non-managerial software development roles.
- Do not reject CSV candidates early based on seniority, programming languages, technologies, experience requirements, or missing descriptions.
- CSV preliminary screening may only:
  - reject jobs at definitively excluded employers;
  - reject roles whose titles or descriptions clearly establish that they are non-development or primarily managerial;
  - perform technical deduplication;
  - suppress previously presented jobs.
- Jobs with missing or ambiguous descriptions must remain eligible for description enrichment.
- Geographic search targets, including remote-work eligibility, must be configurable.
- In CSV mode, geographic eligibility must not be used as an early rejection filter.
- Evaluate professional fit using the complete job description.
- Managerial role policy:
  - The owner seeks exclusively hands-on software development roles without actual managerial responsibilities.
  - During full job evaluation, actual people, team, project, or organizational management responsibilities are a hard rejection criterion, even if the position also involves substantial coding.
  - Technical leadership, architecture, code ownership, mentoring, and code reviews are not management responsibilities and must not cause a rejection as managerial.
  - Job titles alone may be misleading: full evaluation decides by the responsibilities in the complete description, not by the title.
  - Preliminary screening stays conservative: clearly managerial titles may be filtered, while ambiguous or mixed titles must remain eligible for full-description review.
- Distinguish mandatory requirements from preferred qualifications.
- Allow reasonable professional stretch opportunities.
- Never fabricate candidate experience.
- Verify jobs through official employer websites or ATS platforms before recommending them.
- Do not treat HTTP 200 alone as proof that a job is open.
- Default run limits: three verified recommendations or 30 minutes.
- Continue processing eligible jobs until a defined stopping condition is reached.
- Support configurable API spending limits.
- Never submit job applications automatically.

## Configurable ATS sources

`MODE=WEB` must support a user-configurable registry of ATS platforms and search sources.

Initial supported search targets:

- `comeet.com/jobs`
- `myworkdayjobs.com`
- `job-boards.greenhouse.io`
- `jobs.ashbyhq.com`
- `jobs.eu.lever.co`
- `jobs.smartrecruiters.com`

Requirements:

- Allow users to add, remove, enable, and disable search sources through configuration.
- Separate the ATS platform registry from the employer-specific job board registry.
- Separate source discovery (finding employer job boards) from job discovery (collecting jobs from known boards).
- Use modular collectors for different ATS platforms.
- Adding a source on an already supported platform must not require code changes.
- Supporting an entirely new ATS platform may require a new collector.
- Removing a source must not delete historical job records.
- Prefer official public APIs whenever available.

## Company exclusion policy

A company is either **eligible** or **excluded**. Do not introduce unnecessary company status enums.

- Store exclusions with a company identifier, exclusion date (`excluded_at`), an `excluded_at_is_estimated` boolean, expiration date, and optional reason.
- Store the actual expiration date of each exclusion. A NULL expiration date represents an indefinite exclusion.
- When the user chooses to apply for a recommended job, immediately exclude its company for the configured default exclusion duration.
- The default exclusion duration is four calendar months. It must be user-configurable and must not be hard-coded.
- Changes to the default exclusion duration apply only to new exclusions, unless the user explicitly requests recalculation of existing exclusions.
- Do not require a separate application confirmation.
- Expired exclusions automatically stop affecting searches.
- Expiration or manual removal of an exclusion permits recommendations of other jobs at that company, but never repeated recommendations of previously presented jobs.
- Support indefinite exclusions.
- Allow users to manually add, remove, and edit exclusions.
- Rejecting an individual job must not automatically exclude its employer.
- Preserve imported exclusion history.
- Never invent missing historical dates, except for the explicitly authorized legacy date estimation described in Legacy data migration. Estimated dates must always be flagged with `excluded_at_is_estimated = true`.

## Company identity and database design

- Use numeric surrogate primary keys for companies.
- Store company aliases in a separate relational table.
- Do not assume that company names or normalized company names are globally unique.
- Resolve ambiguous company identities using additional evidence (for example, official website domain or ATS identifiers) rather than automatically merging them.
- Maintain at most one current exclusion record per company.
- Do not introduce company status enums; eligibility is derived from the presence of a current, unexpired exclusion.

## Company exclusion semantics and history

- Company eligibility is derived from the current exclusion record, never from a redundant status field.
- An exclusion is active during the half-open interval `[excluded_at, excluded_until)`. The company becomes eligible again on `excluded_until`.
- Future-dated exclusions are not active before their start date.
- A NULL `excluded_until` represents an indefinite exclusion.
- Activity is always evaluated against an explicit `as_of` date; natural expiration requires no scheduled database update.
- Production callers must pass the actual operational date (the current date when the operation runs) as `as_of`, never a user-controlled or otherwise arbitrary date: exclusion operations decide whether an exclusion is still active from `as_of`, so a later date could replace an active exclusion. Explicit date injection remains supported for deterministic testing.
- The default exclusion duration remains four calendar months and is configurable.
- Excluded companies must never appear in new recommendations. Check company eligibility before AI matching and again before publishing recommendations.
- If an employer becomes excluded after a recommendation was issued, subsequent APPLY feedback must not unintentionally extend its existing exclusion.
- Repeated identical feedback and repeated identical exclusion operations must be idempotent: no extension and no duplicate history events.
- `company_exclusions` holds the current (or most recent) exclusion record. `company_exclusion_history` is an append-only log; every application-level exclusion change writes its current record and one history event atomically.
- Manual exclusion changes (create, re-exclude, edit, cancel) must preserve history. An active or future-dated exclusion is never silently overwritten; changing it requires an explicit edit or cancellation. Cancellation ends the exclusion on the cancellation date and keeps the record.
- History snapshots never fabricate an origin: exclusions that predate history tracking are backfilled with an unknown source.
- Schema changes are applied through explicit, versioned, transactional migrations; migrations never run automatically on import or connection.
- Manual exclusion of previously unknown companies is supported; the company and its exclusion are created atomically.
- Manual changes go through `manual_exclusion_service` with source `MANUAL`. Interfaces (CLI, future workflows) contain no business rules and take `as_of` from `clock.operational_today()` (Asia/Jerusalem), never from user input.
- Repeating a manual add for an exclusion that has not ended is a no-op; if it explicitly requests other terms it is refused and requires an edit.
- Names that match several companies are never resolved automatically; the user selects a company by ID.

## Legacy data migration

- The merged legacy `excluded_companies.txt` is the authoritative initial company exclusion list.
- Do not import the legacy `reviewed_jobs.csv`, and do not derive additional company exclusions from it or from any other legacy reviewed job history.
- Preserve the original order of the exclusion list.
- Keep the date interpolation algorithm generic. User-specific migration parameters (such as the start and end dates) are stored in private configuration and must not appear in public code, tests, documentation, or project instructions.
- Legacy exclusion dates are estimated, as explicitly authorized by the user, using linear interpolation between a configured start date and end date, inclusive:
  - The first company (index 0) receives the start date; the last company (index N−1) receives the end date.
  - Intermediate dates are calculated by evenly distributing the elapsed days according to the original list index, rounding down to whole days: `excluded_at[i] = start + floor(i × (end − start).days / (N − 1))`.
  - Assign estimated dates based on the original list positions, before performing any additional company identity deduplication.
  - Mark every estimated legacy date with `excluded_at_is_estimated = true`. Dates recorded by the application itself use `false`.
- Calculate legacy expiration dates from the estimated exclusion date using the configurable exclusion duration (default: four calendar months).
- Internal job history and feedback records start empty and are maintained by the new application from its first run onward.

## Feedback and personalization

- Collect user feedback on recommended jobs.
- Support positive and negative feedback with optional explanations.
- Learn preferences across runs using stored feedback.
- Separate factual candidate qualifications from learned preferences.
- Do not automatically turn learned preferences into hard exclusion rules.
- Fine-tuning is not required for the MVP.

### Feedback decisions

Every recommended job must support the following feedback decisions:

- **APPLY**: record positive feedback and immediately exclude the employer when the decision is processed, using the configurable exclusion duration (default: four calendar months).
- **REJECT**: record negative feedback without excluding the employer.
- **PENDING**: postpone the decision without recording positive or negative preference signals.

Additional feedback requirements:

- Support optional rejection reasons and explanatory comments.
- Distinguish rejection due to technical preferences from rejection due to location, experience requirements, salary, or other practical constraints.
- Persist feedback and use it to improve future AI matching and ranking. Model fine-tuning is not required for the initial implementation.
- Keep feedback business logic independent of the user interface.
- Make feedback submission accessible from Android. Initially use a GitHub Actions feedback workflow rather than a dedicated mobile application.
- Repeated submission of identical feedback must not create duplicate records or unintentionally extend an exclusion.
- Feedback recording and the corresponding company exclusion must be atomic.
- Never submit job applications automatically.

## Mobile operation and cloud deployment

The MVP must eventually support routine operation from an Android smartphone without requiring the owner's computer to be running.

Support:

- Manual execution of both WEB and CSV search modes through GitHub Actions `workflow_dispatch`, accessible from GitHub Mobile or a mobile browser.
- Configurable daily scheduled execution.
- Email reports following manual and scheduled searches, including runs with no matching jobs.
- Prevention of overlapping search runs.
- Secure credential management through environment variables and GitHub Actions Secrets.
- Manual addition, removal, and editing of company exclusions from a smartphone, including companies previously unknown to the application.

## Recurring CSV updates

- Support periodic replacement or refresh of the legacy `jobs.csv` input.
- Allow the user to upload updated CSV files from Android.
- Automatic retrieval (see below) is the preferred CSV input method. Manual upload remains supported, with a private Google Drive folder as one possible input source.
- Keep the ingestion layer independent of the storage provider.
- Detect and import updated CSV files without duplicating existing jobs.
- Preserve search progress, recommendation history, feedback, and company exclusions across CSV updates.
- Never recommend previously presented jobs again.
- Validate incoming files before applying changes.
- Failed imports must not corrupt or partially replace existing data.
- PostgreSQL remains the persistent source of truth.

### Automatic CSV retrieval

Future requirement; the downloader is not implemented yet.

- Automatically retrieve the latest jobs CSV from `https://lin-srael.com/` (this spelling is correct).
- Prefer a supported direct HTTP download. If none is available, investigate Playwright browser automation.
- Before a CSV search, refresh the dataset if it is older than a configurable threshold (default: 24 hours).
- Support scheduled refreshes and a manual forced refresh.
- Preserve manual CSV upload as an alternative to automatic retrieval.
- Validate a new file completely before atomically activating it.
- Refuse datasets that are unusually small compared with the active one, using a configurable threshold (datasets without any jobs are already refused by the import).
- If a refresh fails, keep the last valid dataset and report its age.
- Preserve job history, feedback, deduplication records, and company exclusions across dataset replacements.
- Respect the source's terms of use and access restrictions.
- Retrieval must run without the owner's computer and without an LLM.

The cloud, mobile, CSV refresh, email, and feedback infrastructure described above are future requirements; they are implemented only when explicitly scheduled as a milestone.

## Persistence and reporting

- PostgreSQL is the target persistent storage.
- Preserve imported legacy data (currently the initial company exclusion list; see Legacy data migration).
- Maintain internal job history and deduplication records automatically.
- Previously presented jobs must never be recommended again.
- Do not require the user to maintain a reviewed-jobs CSV manually.
- Support safe reprocessing when job descriptions or evaluation policies change.
- Reports contain at most three new verified recommendations by default.
- Reports must be concise and focused on results.
- Include a short summary of coverage and termination reason.
- Keep detailed operational logs separate from user reports.

## Privacy and security

This is a **public portfolio repository**.

- Never commit real candidate profiles, CVs, personal job history, exclusion lists, feedback, credentials, or API keys.
- Store private local files in ignored directories.
- Use environment variables and appropriate secret management.
- Public tests and examples must use synthetic data.
- Public CI runs must not expose private runtime data.
- Personal production searches should execute in a private environment.
- Never print secrets or sensitive personal information in logs.
- Review staged files before every commit.

## Development workflow

- Implement one small, well-defined task at a time.
- Do not expand the scope of an assigned task without approval.
- Explain important architectural decisions and trade-offs.
- Prefer readable, typed, testable Python.
- Add tests for business logic, edge cases, and failure recovery.
- Never claim that tests passed unless they were actually executed.
- Do not silently alter business rules.
- Do not commit or push changes without explicit permission.
- Do not create paid services or incur API costs without approval.
- Accelerate development by delegating routine implementation, unit tests, and integration tests to Claude Code.
- Prefer larger, coherent implementation milestones over individual function exercises.
- Preserve thorough testing, modular architecture, security, and project owner review.
- The project owner retains control over commits, pushes, and architectural decisions.

## Educational collaboration

The project owner is an experienced software developer who wants to actively learn Python, database integration, AI integration, and cloud development.

- This is a collaborative learning project, not fully delegated development.
- Periodically assign manageable coding exercises to the project owner.
- Provide requirements, examples, and hints before solutions.
- Do not implement exercises assigned to the owner unless explicitly requested.
- Review the owner's implementations and explain relevant improvements.
- Avoid introducing too many new concepts at once.
- Because routine implementation is now delegated to Claude Code (see Development workflow), reserve exercises for concepts the owner wants to practice rather than routine functions, and explain delegated work so the owner can review it.

## Current milestone

**Phase 0: Development environment and project setup.**

Status:

- Python package scaffolding and editable installation are complete.
- The project owner implemented legacy date interpolation independently; all ten date interpolation tests passed in the local development environment.
- Company name normalization, the initial PostgreSQL schema (`companies`, `company_aliases`, `company_exclusions`), the database connection layer, and opt-in integration tests (`RUN_DB_INTEGRATION=1`) are complete.
- Calendar-month arithmetic, the legacy exclusion model, and legacy exclusion preparation (without database writes) are implemented.
- The company repository foundation (companies, aliases, exclusions) is complete.
- Phase 1.7 is complete: versioned migrations (002), append-only exclusion history, and application-level exclusion operations.
- Phase 1.8 is complete: transactional legacy company exclusion import (`legacy_import_service`, CLI `python -m job_hunter.import_legacy_exclusions`, dry run unless `--apply`). The production import and a subsequent idempotency check succeeded.
- Phase 1.9 is complete: manual company exclusion management (`manual_exclusion_service`, CLI `python -m job_hunter.manage_exclusions`, usage in `docs/manual_exclusions.md`).
- Phase 2.3 is complete: persistent job storage and transactional CSV ingestion (migration 003, `job_identity`, `job_csv`, `job_repository`, `csv_import_service`, CLI `python -m job_hunter.import_jobs_csv`, dry run unless `--apply`, rules in `docs/csv_import.md`). Membership rows exist only for the active dataset of each source. Increase `job_csv.INGESTION_VERSION` when changing parsing, identity, or duplicate rules. When changing the hashed content, increase both `job_csv.CONTENT_HASH_VERSION` and `job_csv.INGESTION_VERSION`; otherwise the active file is not reprocessed.
- Phase 2.4 is complete: production rollout of the CSV ingestion. Migration 003 was applied, and the first real import and a subsequent idempotency check succeeded.
- Phase 2.5 is complete: company matching and deterministic pre-screening of the active CSV dataset (`company_matching`, `role_screening`, `job_screening`, read-only CLI `python -m job_hunter.prescreen_jobs`, rules in `docs/job_prescreening.md`). Results are never stored. A unique name match is provisional: it may filter a job, but a job must not be recommended before its employer is explicitly resolved (`jobs.company_id`) and its eligibility checked again. Ambiguous or conflicting employers are never rejected.
- Phase 2.6 is implemented: deterministic, resumable search orchestration (migration 004, `search_orchestrator`, `candidate_selection`, `job_processing`, `search_repository`, `recommendation_guard`, rules in `docs/search_orchestration.md`). There is no real processor and no command line yet; synthetic processors exist only in tests and must never run against production data. Migration 004 has not been applied in production.
- Rules for search runs: never hold a transaction open while a job is processed; every write of a run must first check that it still owns `search_lock`; processing is at least once, never exactly once; a technical failure is never a `NON_MATCH`; a verified match is not a presented job. Failures of single jobs never end a run; only systemic failures do (`CriticalProcessingError`, database errors, loss of the lock).
- The match limit counts only jobs that could be recommended now, as defined solely by `recommendation_guard` (matched, verified, employer resolved and eligible, content and policy current, still offered by the source, not presented), including undelivered matches of earlier runs. A verified match with an unresolved employer is deferred, never settled or counted. Any publication must take its jobs from `find_recommendable_jobs` and call `find_publication_blockers` in the transaction that records the delivery in `presented_jobs`.
- Migrations 001, 002, and 003 are applied in production and must never be modified; every further schema change requires a new migration. The checksum of 004 is pinned as well: once it has been applied anywhere permanent, changes require 005 or later.
- **Mandatory for the official verification milestone, before any real search runs:** the pipeline must re-verify the availability of undelivered matches from previous runs before they count toward the current run's match limit. A previous match that is closed, invalid, excluded, or cannot be verified must not occupy a slot, and the same run must continue searching for replacements within its remaining time budget. This must happen before match-limit termination, not merely during report generation. It is not implemented yet; see "Mandatory re-verification" in `docs/search_orchestration.md`.
- The next implementation milestone has not been scheduled yet.

Roadmap:

1. Safely organize legacy project files.
2. Inspect the legacy company exclusion list format.
3. Define the data model and PostgreSQL schema.
4. Implement and test the exclusion list import and normalization logic.
5. Build the deterministic search orchestrator.
6. Integrate LLM evaluation and official job verification.
7. Complete the CSV MVP.
8. Add web collectors and cloud automation.
