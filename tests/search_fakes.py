"""Injected clocks and synthetic processors for the search tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from job_hunter.job_processing import (
    OfficialVerification,
    ProcessingResult,
    VerificationKind,
)

START = datetime(2030, 1, 15, 10, 0, tzinfo=timezone.utc)
VERIFICATION = OfficialVerification(VerificationKind.ATS, "https://ats.example.com/jobs/1")


class FakeClock:
    """A wall clock and a monotonic clock that advance together."""

    def __init__(self, start: datetime = START) -> None:
        self.current = start
        self.elapsed = 1000.0

    def now(self) -> datetime:
        return self.current

    def monotonic(self) -> float:
        return self.elapsed

    def advance(self, seconds: float = 0, **parts: float) -> None:
        delta = timedelta(seconds=seconds, **parts)
        self.current += delta
        self.elapsed += delta.total_seconds()


def verified() -> ProcessingResult:
    return ProcessingResult.verified(VERIFICATION)


class FakeProcessor:
    """Answers from ``results`` by job title; other jobs do not match.

    A value can be a result, an exception to raise, or a function of the job
    and the context. ``seconds`` is how long each job takes on the fake clock.
    """

    def __init__(self, clock: FakeClock, results=None, *, seconds=1, policy="policy-1"):
        self.clock = clock
        self.results = dict(results or {})
        self.seconds = seconds
        self.policy_fingerprint = policy
        self.titles: list[str] = []
        self.remaining: list[float] = []

    def process(self, job, context):
        self.titles.append(job.title)
        self.remaining.append(context.remaining_seconds())
        self.clock.advance(self.seconds)
        result = self.results.get(job.title, ProcessingResult.non_match("SYNTHETIC"))
        if callable(result):
            result = result(job, context)
        if isinstance(result, BaseException):
            raise result
        return result
