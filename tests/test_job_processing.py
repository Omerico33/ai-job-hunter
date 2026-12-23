"""Unit tests for the processing interfaces and the staged processor."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from search_fakes import VERIFICATION, FakeClock, verified

from job_hunter.job_processing import (
    JobDescription,
    JobState,
    OfficialVerification,
    ProcessingContext,
    ProcessingResult,
    StagedProcessor,
    VerificationKind,
    fingerprint,
)


@pytest.mark.parametrize("arguments", [
    {"state": JobState.IN_PROGRESS},
    {"state": "VERIFIED"},
    {"state": JobState.VERIFIED_MATCH},  # without evidence
    {"state": JobState.PROCESSED, "verification": VERIFICATION},
    {"state": JobState.NON_MATCH, "retry_after": timedelta(1)},
    {"state": JobState.DEFERRED, "retry_after": timedelta(-1)},
    {"state": JobState.RETRYABLE_FAILURE, "retry_after": timedelta.max},
    {"state": JobState.NON_MATCH, "reason_code": "Text from a job"},
])
def test_invalid_results_are_rejected(arguments):
    with pytest.raises(ValueError):
        ProcessingResult(**arguments)


@pytest.mark.parametrize("url", ["", "example.com/1", "ftp://example.com/1", "https://",
                                 "https://example.com/\x00", "https://example.com/\ud800"])
def test_verification_needs_a_web_address(url):
    with pytest.raises(ValueError):
        OfficialVerification(VerificationKind.ATS, url)


def test_fingerprint_depends_on_names_and_values_only():
    assert fingerprint(a=1, b=[2]) == fingerprint(b=[2], a=1)
    assert len({fingerprint(a=1), fingerprint(a=2), fingerprint(b=1)}) == 3


def test_remaining_time_shrinks_to_zero():
    clock = FakeClock()
    context = ProcessingContext(clock.monotonic() + 10, clock.monotonic)
    clock.advance(4)
    assert context.remaining_seconds() == 6
    clock.advance(10)
    assert context.remaining_seconds() == 0


class Stages:
    def __init__(self, seconds=100):
        self.clock = FakeClock()
        self.context = ProcessingContext(self.clock.monotonic() + seconds, self.clock.monotonic)
        self.enricher = mock.Mock(fingerprint="e1")
        self.matcher = mock.Mock(fingerprint="m1")
        self.verifier = mock.Mock(fingerprint="v1")
        self.enricher.enrich.return_value = JobDescription("Build synthetic systems.")
        self.matcher.match.return_value = None
        self.verifier.verify.return_value = verified()

    def run(self):
        processor = StagedProcessor(self.enricher, self.matcher, self.verifier)
        return processor.process(mock.sentinel.job, self.context)


def test_all_stages_lead_to_a_verified_match():
    stages = Stages()
    assert stages.run() == verified()
    description = stages.enricher.enrich.return_value
    stages.verifier.verify.assert_called_once_with(
        mock.sentinel.job, description, stages.context)


def test_a_decision_skips_the_later_stages():
    stages = Stages()
    stages.matcher.match.return_value = ProcessingResult.non_match("MANAGERIAL")
    assert stages.run().state is JobState.NON_MATCH
    stages.verifier.verify.assert_not_called()

    stages.enricher.enrich.return_value = ProcessingResult.failed("NETWORK")
    stages.matcher.match.reset_mock()
    assert stages.run().state is JobState.RETRYABLE_FAILURE
    stages.matcher.match.assert_not_called()


@pytest.mark.parametrize("stage, method", [("enricher", "enrich"), ("matcher", "match")])
def test_only_the_verifier_can_verify(stage, method):
    stages = Stages()
    getattr(getattr(stages, stage), method).return_value = verified()
    with pytest.raises(ValueError, match="official verifier"):
        stages.run()


@pytest.mark.parametrize("stage, method, skipped", [
    ("enricher", "enrich", ("matcher", "match")), ("matcher", "match", ("verifier", "verify")),
])
def test_no_stage_starts_without_time(stage, method, skipped):
    stages = Stages(seconds=5)
    call = getattr(getattr(stages, stage), method)
    call.side_effect = lambda *_args: (stages.clock.advance(5), call.return_value)[1]
    result = stages.run()
    assert (result.state, result.reason_code, result.retry_after) == (
        JobState.DEFERRED, "OUT_OF_TIME", timedelta(0))
    getattr(getattr(stages, skipped[0]), skipped[1]).assert_not_called()


def test_every_stage_influences_the_policy_fingerprint():
    def combined(*values):
        return StagedProcessor(*(mock.Mock(fingerprint=v) for v in values)).policy_fingerprint
    assert len({combined("a", "b", "c"), combined("x", "b", "c"), combined("a", "x", "c"),
                combined("a", "b", "x"), combined("b", "a", "c")}) == 5
