"""Unit tests for the operational clock and environment configuration."""

import zoneinfo
from datetime import date, datetime, timezone

import pytest

from job_hunter import config
from job_hunter.clock import OPERATIONAL_TIME_ZONE, operational_today


@pytest.mark.parametrize("now, expected", [
    (datetime(2030, 1, 14, 21, 59, tzinfo=timezone.utc), date(2030, 1, 14)),  # winter, UTC+2
    (datetime(2030, 1, 14, 22, 0, tzinfo=timezone.utc), date(2030, 1, 15)),
    (datetime(2030, 7, 14, 20, 59, tzinfo=timezone.utc), date(2030, 7, 14)),  # summer, UTC+3
    (datetime(2030, 7, 14, 21, 0, tzinfo=timezone.utc), date(2030, 7, 15)),
])
def test_today_changes_at_midnight_in_jerusalem(now, expected):
    assert operational_today(now) == expected


def test_time_zone_is_available_without_system_files():
    """The declared tzdata dependency suffices, e.g. on Windows."""
    original = zoneinfo.TZPATH
    zoneinfo.reset_tzpath(to=[])
    try:
        zone = zoneinfo.ZoneInfo.no_cache(OPERATIONAL_TIME_ZONE)
    finally:
        zoneinfo.reset_tzpath(to=original)
    assert zone.key == OPERATIONAL_TIME_ZONE


def test_naive_time_is_rejected():
    with pytest.raises(ValueError):
        operational_today(datetime(2030, 1, 14))


def test_system_clock_is_the_default():
    before = operational_today(datetime.now(timezone.utc))
    assert before <= operational_today() <= operational_today(datetime.now(timezone.utc))


@pytest.mark.parametrize("value, expected", [(None, 4), ("", 4), (" ", 4), ("6", 6)])
def test_default_months(monkeypatch, value, expected):
    monkeypatch.delenv(config.EXCLUSION_MONTHS_ENV_VAR, raising=False)
    if value is not None:
        monkeypatch.setenv(config.EXCLUSION_MONTHS_ENV_VAR, value)
    assert config.get_default_exclusion_months() == expected


@pytest.mark.parametrize("value", ["0", "-1", "four", "1.5"])
def test_invalid_default_months(monkeypatch, value):
    monkeypatch.setenv(config.EXCLUSION_MONTHS_ENV_VAR, value)
    with pytest.raises(config.ConfigurationError):
        config.get_default_exclusion_months()


def test_search_limits(monkeypatch):
    monkeypatch.delenv(config.MAX_MATCHES_ENV_VAR, raising=False)
    monkeypatch.delenv(config.MAX_SECONDS_ENV_VAR, raising=False)
    limits = config.get_search_limits()
    assert (limits.max_matches, limits.max_seconds) == (3, 1800)
    monkeypatch.setenv(config.MAX_MATCHES_ENV_VAR, "5")
    monkeypatch.setenv(config.MAX_SECONDS_ENV_VAR, "60")
    limits = config.get_search_limits()
    assert (limits.max_matches, limits.max_seconds) == (5, 60)
    monkeypatch.setenv(config.MAX_SECONDS_ENV_VAR, "0")
    with pytest.raises(config.ConfigurationError, match=config.MAX_SECONDS_ENV_VAR):
        config.get_search_limits()
