"""User configuration read from environment variables, at call time."""

from __future__ import annotations

import os

from job_hunter.exclusion_service import DEFAULT_EXCLUSION_MONTHS
from job_hunter.search_orchestrator import (
    DEFAULT_MAX_MATCHES,
    DEFAULT_MAX_SECONDS,
    SearchLimits,
)

EXCLUSION_MONTHS_ENV_VAR = "JOB_HUNTER_EXCLUSION_MONTHS"
MAX_MATCHES_ENV_VAR = "JOB_HUNTER_MAX_MATCHES"
MAX_SECONDS_ENV_VAR = "JOB_HUNTER_MAX_RUN_SECONDS"


class ConfigurationError(ValueError):
    """An environment variable has an unusable value."""


def _positive_integer(variable: str, default: int) -> int:
    value = os.environ.get(variable, "").strip()
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise ConfigurationError(f"{variable} must be a positive integer.")
    return number


def get_default_exclusion_months() -> int:
    """Return the configured duration of new exclusions, in calendar months.

    Raises:
        ConfigurationError: the variable is set but is not a positive integer.
    """
    return _positive_integer(EXCLUSION_MONTHS_ENV_VAR, DEFAULT_EXCLUSION_MONTHS)


def get_search_limits() -> SearchLimits:
    """Return the configured limits of a search run.

    Raises:
        ConfigurationError: a variable is set but is not a positive integer.
    """
    return SearchLimits(
        max_matches=_positive_integer(MAX_MATCHES_ENV_VAR, DEFAULT_MAX_MATCHES),
        max_seconds=_positive_integer(MAX_SECONDS_ENV_VAR, DEFAULT_MAX_SECONDS),
    )
