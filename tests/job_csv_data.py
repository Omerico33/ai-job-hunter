"""Synthetic jobs CSV files for unit and integration tests."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping

HEADERS = [
    "title", "company_name", "location", "experience_level", "work_type",
    "job_classification", "applications_count", "job_url", "apply_url",
    "poster_full_name", "poster_profile_url", "description",
]


def linkedin_url(number: int) -> str:
    return f"https://www.linkedin.com/jobs/view/{4_000_000_000 + number}"


def row(number: int = 1, **changes: str) -> dict[str, str]:
    """A complete synthetic row; jobs with different numbers are different jobs."""
    values = {
        "title": f"Engineer {number}",
        "company_name": f"Synthetic Company {number}",
        "location": "Example City",
        "experience_level": "Associate",
        "work_type": "Full-time",
        "job_classification": "Engineering",
        "applications_count": "25",
        "job_url": linkedin_url(number),
        "apply_url": f"https://jobs.example.com/{number}",
        "poster_full_name": "Synthetic Poster",
        "poster_profile_url": "https://www.example.com/in/synthetic-poster",
        "description": f"Build synthetic systems, part {number}.",
    }
    assert changes.keys() <= values.keys()
    return {**values, **changes}


def csv_bytes(
    rows: Iterable[Mapping[str, str]], headers: list[str] = HEADERS, encoding: str = "utf-8"
) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, headers, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode(encoding)
