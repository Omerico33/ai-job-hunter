"""User configuration read from environment variables, at call time."""

from __future__ import annotations

import os

from job_hunter.exclusion_service import DEFAULT_EXCLUSION_MONTHS

EXCLUSION_MONTHS_ENV_VAR = "JOB_HUNTER_EXCLUSION_MONTHS"


class ConfigurationError(ValueError):
    """An environment variable has an unusable value."""


def get_default_exclusion_months() -> int:
    """Return the configured duration of new exclusions, in calendar months.

    Raises:
        ConfigurationError: the variable is set but is not a positive integer.
    """
    value = os.environ.get(EXCLUSION_MONTHS_ENV_VAR, "").strip()
    if not value:
        return DEFAULT_EXCLUSION_MONTHS
    try:
        months = int(value)
    except ValueError:
        months = 0
    if months < 1:
        raise ConfigurationError(f"{EXCLUSION_MONTHS_ENV_VAR} must be a positive integer.")
    return months
