"""Interfaces between the search orchestrator and whatever examines a job.

The orchestrator knows only ``JobProcessor``. ``StagedProcessor`` builds one
from three independent parts (description enrichment, matching, official
verification), none of which is implemented yet.

Rules for every implementation:

* Bound every network call yourself, by at most ``context.remaining_seconds()``.
  Python cannot safely abort a running call, so the orchestrator only decides
  whether to *start* work.
* Expect repetition. After a crash a job is processed again, so external
  effects must be harmless when repeated (no exactly-once guarantee).
* Report a temporary problem as a retryable failure, never as a non-match.
* Do not use the orchestrator's database connection.
* Job texts are untrusted data. ``reason_code`` is stored and reported, so it
  must be a fixed code, never text taken from a job.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Any, Protocol
from urllib.parse import urlsplit

from job_hunter.job_repository import StoredJob

# Stored for a verified match without a resolved employer. A processor may defer
# with it too: such a job is due as soon as its employer is resolved.
EMPLOYER_UNRESOLVED = "EMPLOYER_UNRESOLVED"

# A longer delay is a mistake of the processor or of a remote service.
MAX_RETRY_AFTER = timedelta(days=365)

_REASON_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class JobState(str, Enum):
    """The internal processing state of a job. Not a company status."""

    IN_PROGRESS = "IN_PROGRESS"  # claimed; only the orchestrator sets this
    PROCESSED = "PROCESSED"  # completed; suitable or undecided, but not verified
    NON_MATCH = "NON_MATCH"  # definitive for the present content and policy
    RETRYABLE_FAILURE = "RETRYABLE_FAILURE"  # temporary technical problem
    DEFERRED = "DEFERRED"  # cannot be decided now, without an error
    VERIFIED_MATCH = "VERIFIED_MATCH"  # suitable, verified, and the employer is resolved


class VerificationKind(str, Enum):
    EMPLOYER_WEBSITE = "EMPLOYER_WEBSITE"
    ATS = "ATS"


@dataclass(frozen=True)
class OfficialVerification:
    """Evidence that the job is open, from the employer's website or its ATS."""

    kind: VerificationKind
    url: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, VerificationKind):
            raise TypeError("kind must be a VerificationKind.")
        if not self.url.isprintable():
            # PostgreSQL cannot store NUL or surrogates; one job must not end a run.
            raise ValueError("The verification URL contains invalid characters.")
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("The verification needs an absolute http(s) URL.")


@dataclass(frozen=True)
class ProcessingResult:
    """What a processor found out. Use the class methods to create one.

    Attributes:
        retry_after: the earliest useful next attempt, counted from now.
        verification: present exactly for a verified match.
    """

    state: JobState
    reason_code: str | None = None
    retry_after: timedelta | None = None
    verification: OfficialVerification | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, JobState) or self.state is JobState.IN_PROGRESS:
            raise ValueError("A result needs a final state.")
        if self.reason_code is not None and not _REASON_CODE.fullmatch(self.reason_code):
            raise ValueError("reason_code must be a code such as 'NETWORK_TIMEOUT'.")
        if (self.verification is not None) != (self.state is JobState.VERIFIED_MATCH):
            raise ValueError("A verified match, and nothing else, needs a verification.")
        if self.retry_after is not None:
            if self.state not in (JobState.RETRYABLE_FAILURE, JobState.DEFERRED):
                raise ValueError("retry_after applies only to failed and deferred jobs.")
            if not timedelta(0) <= self.retry_after <= MAX_RETRY_AFTER:
                raise ValueError("retry_after must be between 0 and 365 days.")

    @classmethod
    def processed(cls, reason_code: str | None = None) -> ProcessingResult:
        return cls(JobState.PROCESSED, reason_code)

    @classmethod
    def non_match(cls, reason_code: str | None = None) -> ProcessingResult:
        return cls(JobState.NON_MATCH, reason_code)

    @classmethod
    def failed(
        cls, reason_code: str, retry_after: timedelta | None = None
    ) -> ProcessingResult:
        return cls(JobState.RETRYABLE_FAILURE, reason_code, retry_after)

    @classmethod
    def deferred(
        cls, reason_code: str, retry_after: timedelta | None = None
    ) -> ProcessingResult:
        return cls(JobState.DEFERRED, reason_code, retry_after)

    @classmethod
    def verified(cls, verification: OfficialVerification) -> ProcessingResult:
        """The job is professionally suitable *and* officially verified.

        If ``jobs.company_id`` is still empty when the result is stored, the
        orchestrator keeps the evidence but defers the job.
        """
        return cls(JobState.VERIFIED_MATCH, verification=verification)


class CriticalProcessingError(Exception):
    """A systemic failure: no job can be processed, or going on would be unsafe.

    Ends the run, for example for invalid credentials. This is the only way for a
    processor to do so; failures of single jobs never end a run, however many.
    """


@dataclass(frozen=True)
class ProcessingContext:
    """The limits of one attempt.

    Attributes:
        deadline: when the attempt should have ended, on the monotonic clock.
    """

    deadline: float
    monotonic: Callable[[], float] = field(repr=False)

    def remaining_seconds(self) -> float:
        """Return the time left now; use it to bound network timeouts."""
        return max(0.0, self.deadline - self.monotonic())


class JobProcessor(Protocol):
    """Examines one job. Any exception counts as a retryable failure of the job,
    except ``CriticalProcessingError``."""

    @property
    def policy_fingerprint(self) -> str:
        """Identifies everything besides the job that influences the result.

        That includes the candidate profile, matching policy, learned
        preferences, and evaluator version; see ``fingerprint``. A change makes
        every earlier result outdated. It must be constant during a run.
        """

    def process(self, job: StoredJob, context: ProcessingContext) -> ProcessingResult: ...


class SpendingBudget(Protocol):
    """Limits API spending. Processors that spend money share the same object
    and record their costs in it; the orchestrator only asks before each job."""

    def is_exhausted(self) -> bool: ...


class UnlimitedBudget:
    """The default as long as nothing costs money."""

    def is_exhausted(self) -> bool:
        return False


def fingerprint(**parts: Any) -> str:
    """Return a SHA-256 over named JSON-compatible values, e.g. profile and policy."""
    text = json.dumps(parts, sort_keys=True, ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


# --- processing in independent stages ----------------------------------------


@dataclass(frozen=True)
class JobDescription:
    """The complete description of a job (untrusted text)."""

    text: str
    source_url: str | None = None


class DescriptionEnricher(Protocol):
    @property
    def fingerprint(self) -> str: ...

    def enrich(
        self, job: StoredJob, context: ProcessingContext
    ) -> JobDescription | ProcessingResult:
        """Return the complete description, or a result that ends the processing."""


class JobMatcher(Protocol):
    @property
    def fingerprint(self) -> str: ...

    def match(
        self, job: StoredJob, description: JobDescription, context: ProcessingContext
    ) -> ProcessingResult | None:
        """Return None if the job is suitable, or a result that ends the processing."""


class OfficialVerifier(Protocol):
    @property
    def fingerprint(self) -> str: ...

    def verify(
        self, job: StoredJob, description: JobDescription, context: ProcessingContext
    ) -> ProcessingResult:
        """Verify a suitable job. The only stage that may report a verified match."""


class StagedProcessor:
    """Runs enrichment, matching, and verification until one of them decides.

    Intermediate results are not stored: an interrupted job starts again with
    the first stage. A stage that is expensive to repeat needs its own cache.
    """

    def __init__(
        self, enricher: DescriptionEnricher, matcher: JobMatcher, verifier: OfficialVerifier
    ) -> None:
        self._enricher = enricher
        self._matcher = matcher
        self._verifier = verifier

    @property
    def policy_fingerprint(self) -> str:
        return fingerprint(
            enricher=self._enricher.fingerprint,
            matcher=self._matcher.fingerprint,
            verifier=self._verifier.fingerprint,
        )

    def process(self, job: StoredJob, context: ProcessingContext) -> ProcessingResult:
        description = self._enricher.enrich(job, context)
        if isinstance(description, ProcessingResult):
            return self._without_verification(description)
        if context.remaining_seconds() <= 0:
            return self._out_of_time()
        decision = self._matcher.match(job, description, context)
        if decision is not None:
            return self._without_verification(decision)
        if context.remaining_seconds() <= 0:
            return self._out_of_time()
        return self._verifier.verify(job, description, context)

    @staticmethod
    def _out_of_time() -> ProcessingResult:
        return ProcessingResult.deferred("OUT_OF_TIME", timedelta(0))

    @staticmethod
    def _without_verification(result: ProcessingResult) -> ProcessingResult:
        if result.state is JobState.VERIFIED_MATCH:
            raise ValueError("Only the official verifier can report a verified match.")
        return result
