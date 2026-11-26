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
  - reject roles whose descriptions clearly establish that they are non-development or primarily managerial;
  - perform technical deduplication;
  - suppress previously presented jobs.
- Jobs with missing or ambiguous descriptions must remain eligible for description enrichment.
- Geographic search targets, including remote-work eligibility, must be configurable.
- In CSV mode, geographic eligibility must not be used as an early rejection filter.
- Evaluate professional fit using the complete job description.
- Distinguish mandatory requirements from preferred qualifications.
- Allow reasonable professional stretch opportunities.
- Never fabricate candidate experience.
- Verify jobs through official employer websites or ATS platforms before recommending them.
- Do not treat HTTP 200 alone as proof that a job is open.
- Default run limits: three verified recommendations or 30 minutes.
- Continue processing eligible jobs until a defined stopping condition is reached.
- Support configurable API spending limits.
- Never submit job applications automatically.

## Company exclusion policy

A company is either **eligible** or **excluded**. Do not introduce unnecessary company status enums.

- Store exclusions with a company identifier, exclusion date, optional expiration date, and optional reason.
- When the user chooses to apply for a recommended job, immediately exclude its company for six calendar months by default.
- Do not require a separate application confirmation.
- Expired exclusions automatically stop affecting searches.
- Expiration or manual removal of an exclusion permits recommendations of other jobs at that company, but never repeated recommendations of previously presented jobs.
- Support indefinite exclusions.
- Allow users to manually add, remove, and edit exclusions.
- Rejecting an individual job must not automatically exclude its employer.
- Preserve imported exclusion history.
- Never invent missing historical dates.

## Feedback and personalization

- Collect user feedback on recommended jobs.
- Support positive and negative feedback with optional explanations.
- Learn preferences across runs using stored feedback.
- Separate factual candidate qualifications from learned preferences.
- Do not automatically turn learned preferences into hard exclusion rules.
- Fine-tuning is not required for the MVP.

## Persistence and reporting

- PostgreSQL is the target persistent storage.
- Preserve existing imported history.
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

## Educational collaboration

The project owner is an experienced software developer who wants to actively learn Python, database integration, AI integration, and cloud development.

- This is a collaborative learning project, not fully delegated development.
- Periodically assign manageable coding exercises to the project owner.
- Provide requirements, examples, and hints before solutions.
- Do not implement exercises assigned to the owner unless explicitly requested.
- Review the owner's implementations and explain relevant improvements.
- Avoid introducing too many new concepts at once.

## Current milestone

**Phase 0: Development environment and project setup.**

Immediate next milestones:

1. Safely organize legacy project files.
2. Inspect existing data formats and historical records.
3. Define the data model and PostgreSQL schema.
4. Implement and test the import and normalization logic.
5. Build the deterministic search orchestrator.
6. Integrate LLM evaluation and official job verification.
7. Complete the CSV MVP.
8. Add web collectors and cloud automation.
