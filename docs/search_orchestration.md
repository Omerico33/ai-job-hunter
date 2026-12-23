# Search orchestration

`job_hunter.search_orchestrator` decides which jobs are examined, in which
order, for how long, and what happens after a failure. What "examining" means is
supplied from outside as a `JobProcessor`. No real processor exists yet, so
there is no command to start a search.

```python
orchestrator = SearchOrchestrator(
    CsvCandidateSource(), processor, limits=config.get_search_limits())
with db.connect() as conn:
    result = orchestrator.run(conn)   # result.reason, result.counters
```

| Module | Responsibility |
| --- | --- |
| `search_orchestrator` | Control flow, limits, retries, lock, transactions |
| `candidate_selection` | Eligible jobs and their order; `CandidateSource` interface |
| `job_processing` | `JobProcessor`, results, budget, and the three-stage processor |
| `search_repository` | SQL for runs, lock, progress, and verified matches |
| `recommendation_guard` | The only definition of "recommendable" |

## Limits

| Setting | Default | Configuration |
| --- | --- | --- |
| Recommendable matches (see below) | 3 | `JOB_HUNTER_MAX_MATCHES` |
| Duration in seconds | 1800 | `JOB_HUNTER_MAX_RUN_SECONDS` |
| Seconds offered to one job | 300 | `SearchLimits` |
| Retry delays | see below | `RetryPolicy` |

The duration is measured with a monotonic clock and covers the whole run. It
decides whether another job is *started*. A job that finishes late is stored
and counted, so a run can exceed its limit by what the last job overruns.

**Processors must bound their own network calls**, by at most
`context.remaining_seconds()`. Python cannot safely abort a call from outside.

## Termination reasons

| Reason | Outcome | Meaning |
| --- | --- | --- |
| `MATCH_LIMIT` | COMPLETED | Enough jobs can be recommended |
| `TIME_LIMIT` | COMPLETED | No time to start another job |
| `BUDGET_EXHAUSTED` | COMPLETED | The spending budget forbids another job |
| `NO_ELIGIBLE_WORK` | COMPLETED | Every eligible job has a current result |
| `ALL_DEFERRED` | COMPLETED | The remaining jobs wait for a later attempt |
| `INTERRUPTED` | INTERRUPTED | Stopped on request, Ctrl+C, or `SystemExit` |
| `LEASE_EXPIRED` | INTERRUPTED | Crashed; recorded by the next run |
| `CRITICAL_FAILURE` | FAILED | A systemic failure: database error, lost lock, no dataset, or `CriticalProcessingError` |
| `ALREADY_RUNNING` | REFUSED | Another run is active; nothing was done |

Failures of single jobs never end a run, however many there are: each is stored
with its back-off, and the next job follows. If an outage makes every job fail,
the run therefore continues until another condition is met. A processor that
*knows* that going on is pointless or unsafe, for example because its
credentials are invalid, must raise `CriticalProcessingError`.

Jobs filtered by a company exclusion do not count as remaining work. SIGTERM
ends Python without cleanup unless the program handles it; a future command line
should connect it to `stop_requested`.

## Job states

`job_progress` holds the latest attempt of each job. A job without a row was
never attempted. These states are unrelated to company eligibility.

| State | Meaning | Examined again |
| --- | --- | --- |
| `IN_PROGRESS` | Claimed by the active or a crashed run | After recovery |
| `PROCESSED` | Completed without rejection or verification | After a change |
| `NON_MATCH` | Rejected for the present content and policy | After a change |
| `VERIFIED_MATCH` | Suitable, officially verified, and the employer is resolved | After a change, or if the resolution is withdrawn |
| `RETRYABLE_FAILURE` | Temporary technical problem | After a delay or a change |
| `DEFERRED` | Not decidable now, without an error | After a delay or a change |

A *change* is a different `content_hash` or policy fingerprint. The fingerprint
must cover the candidate profile, matching policy, learned preferences, and
evaluator version. Presented jobs are never examined again.

**Retries.** A job is attempted at most once per run. After a failure it waits
30 minutes, then twice as long each time, up to one day. From the fifth failure
in a row it gets one attempt per week. It is never rejected for technical
reasons. A result or a change resets the count. Deferred jobs wait one day
unless the processor names another delay.

**Verified, but the employer is unresolved.** The verification is recorded in
`verified_matches`, and the job is deferred with the reason
`EMPLOYER_UNRESOLVED`. It waits one day, and one week from the fifth
unsuccessful attempt in a row, but is due at once when `jobs.company_id` is
set. It is then processed again, because the old verification may no longer be
true.

## Selection and order

Each selection repeats the pre-screening (see `job_prescreening.md`) and stores
nothing about filtered jobs. A job therefore returns by itself when an exclusion
expires or is cancelled. Unknown employers and missing descriptions do not
filter a job.

Due jobs are processed in the order in which they started waiting:

| Job | Waiting since |
| --- | --- |
| Never attempted | First seen |
| Failed or deferred | Planned time of the next attempt |
| Changed content, policy, or employer resolution | Last attempt |

Ties are resolved by job ID. The time never grows while a job waits, and an attempt
moves the job to the back, so no job can be starved. The price is that new jobs
wait behind an existing backlog.

Immediately before a job is processed it is checked again, and its present data
is used. When the queue is empty the run selects again, which finds jobs
imported meanwhile. Progress belongs to the job, not to the dataset, and
survives CSV replacements.

## Transactions and recovery

Each step is a short transaction: start, claim, store, finish. None is open
while a job is processed.

**Lock.** The single row of `search_lock` names the active run and when its
lease expires; it covers all modes and sources. Every claim renews the lease for
the time of one job plus 60 seconds. Every write transaction locks this row and
checks that the run still owns it. A run that was overtaken can therefore store
nothing. An advisory lock was not used because it belongs to a database
session, which a transaction pooler (such as Neon's pooled endpoint) does not
preserve.

| Event | Effect |
| --- | --- |
| Crash or lost connection while processing | The claim remains. After at most about six minutes a new run can start, closes the old one, and makes the job due again |
| Error while storing a result | Everything about this result is rolled back; earlier results remain |
| Connection lost during a commit | The result is stored completely or not at all; in the second case the job is processed again |
| A job crashes the program every time | Delayed like a failure from the second crash on |
| Ctrl+C or requested stop | The run is closed at once and the lock released |

Guarantees:

- A result, its counters, and its verified match are stored together or not at all.
- Two runs never store results at the same time.
- Processing happens **at least once**, not exactly once. External effects of a
  processor, including API costs, can be repeated after a crash.

The orchestrator does not reconnect. Losing the connection ends the run.

## Statistics

`search_runs` stores counters, never lists of jobs.

- Coverage at the first selection:
  `active = filtered + settled + waiting + due`.
- Work: `attempted = processed + non-match + verified + failed + deferred +
  interrupted`. The number of interrupted attempts is derived from the others.
- `verified_jobs` were stored as `VERIFIED_MATCH` by this run.
- `unresolved_match_jobs` were verified but deferred for lack of a resolved
  employer. They are included in the deferred jobs.
- `recommendable_jobs` is what the match limit applies to. It can include
  matches of earlier runs and is therefore not part of the sum above.
- `skipped_jobs` were selected but no longer eligible when their turn came.

## Match limit and recommendations

A job counts towards the match limit only if it could be recommended now. All of
these must hold (`recommendation_guard`):

- it matched professionally and was officially verified (`VERIFIED_MATCH`), for
  its present content and the present policy;
- its employer is resolved (`jobs.company_id`; a name match is not enough) and
  not excluded;
- its source still offers it (CSV: it is in the active dataset), and the
  pre-screening retains it;
- it was not presented before.

The jobs are counted at the start of a run and again, from the database, with
every new match. A match that became ineligible during the run is thus replaced
by a further search. These counts use stored facts only; see the mandatory
re-verification below.

**Undelivered matches of earlier runs count.** Three separate things are stored:
the evidence (`verified_matches`), the present result (`job_progress`), and the
delivery (`presented_jobs`). If a run is interrupted after two matches, they
remain available, and the next run looks for one more. At present, a run ends at
once with `MATCH_LIMIT` and coverage counters of 0 while three such matches
exist. This is acceptable only because no real processor exists.

### Mandatory re-verification (not implemented yet)

**This must be implemented with the official verification milestone, before any
real search is run.** A stored match says that a job *was* open. Before
undelivered matches of earlier runs count towards the limit of the current run,
the search pipeline must verify their availability again:

1. It happens inside the search run, before `MATCH_LIMIT` can end it. Checking
   only while a report is generated is not sufficient.
2. A match that is closed, invalid, excluded, or cannot be verified must not
   occupy a slot. A temporary verification failure also frees the slot, but it is
   stored as a retryable failure, not as a rejection.
3. The *same* run continues to search for replacements within its remaining time
   and spending budget. The re-verification uses the same budgets.
4. The rules for all processing apply: no open transaction during network calls,
   a check of the lock before every write, and results stored job by job.

The place for it is `_Run._count_earlier_matches`, which today checks only the
stored facts: content, policy, employer, exclusion, dataset, and presentation.

### Evidence and publication

A verified match requires an `OfficialVerification` with a source and URL;
without one, the result cannot be created. If during the processing the content
changed, the job left the dataset, or its employer was excluded, the match is
discarded and the job is due again.

Nothing writes `presented_jobs` yet. Its primary key allows each job only once,
and its foreign key only jobs with a verification. A future publication must

1. take the jobs from `find_recommendable_jobs`, oldest first, not from the
   result of a single run;
2. call `find_publication_blockers` in the transaction that records the
   delivery.

## Adding processing stages

`StagedProcessor` combines three independent interfaces: `DescriptionEnricher`,
`JobMatcher`, and `OfficialVerifier`. Each has its own fingerprint, and each can
end the processing. Only the verifier can report a verified match. Intermediate
results are not stored; expensive stages need their own cache.

A WEB mode needs another `CandidateSource`. Runs, lock, progress, and matches do
not depend on the mode.
