"""Source-specific job identities derived from job URLs.

A LinkedIn job URL is identified by its numeric job ID, whatever its country
subdomain, title slug, or query string. Any other URL is identified by the URL
itself after a deliberately small canonicalization, because an unknown site may
carry the job's identity in any part of it. The rule is to rather keep two
records of one job than merge two different jobs.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit, urlunsplit

LINKEDIN = "linkedin"
URL = "url"

# Longer URLs are identified by their hash: PostgreSQL cannot index values
# larger than about 2700 bytes.
MAX_URL_ID_BYTES = 2000

_DEFAULT_PORTS = {"http": 80, "https": 443}
_UNSAFE_CHARACTER = re.compile(r"[\s\x00-\x1f\x7f]")

# /jobs/view/123, /jobs/view/some-title-at-company-1234567890. A title can end
# with a number of its own, so an ID after a slug must have a realistic length.
_LINKEDIN_VIEW_PATH = re.compile(
    r"/jobs/view/(?:([1-9][0-9]{0,19})|[^/]*-([1-9][0-9]{7,19}))/?", re.ASCII
)
_LINKEDIN_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)

# Parameters that only describe where a click came from. Anything less certain
# (ref, source, trk, gh_src, ...) is kept.
_TRACKING_PARAMETER = re.compile(r"(?:utm_[a-z_]+|gclid|fbclid|msclkid)(?:=|$)", re.IGNORECASE)


class InvalidJobUrlError(ValueError):
    """The value is not an absolute http(s) URL. The message never contains it."""


@dataclass(frozen=True, order=True)
class JobIdentity:
    """The identifier of a job within one identity source."""

    source: str
    external_id: str


def canonicalize_url(url: str) -> str:
    """Return ``url`` without the differences that cannot matter.

    Lower-cases the scheme and host, drops a default port and pure click
    tracking parameters, and writes an empty path as ``/``. Path, trailing
    slash, percent-encoding, fragment, scheme, and the order and spelling of
    all other parameters are kept.

    Raises:
        InvalidJobUrlError: not an absolute http(s) URL, or it has credentials.
    """
    if _UNSAFE_CHARACTER.search(url):
        raise InvalidJobUrlError("The URL contains whitespace or control characters.")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise InvalidJobUrlError("The URL is malformed.") from None
    if parts.scheme not in _DEFAULT_PORTS or not host:
        raise InvalidJobUrlError("The URL is not an absolute http(s) URL.")
    if "@" in parts.netloc:
        raise InvalidJobUrlError("The URL contains credentials.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        netloc = f"{netloc}:{port}"
    query = parts.query
    kept = [p for p in query.split("&") if not _TRACKING_PARAMETER.match(p)]
    return urlunsplit((parts.scheme, netloc, parts.path or "/", "&".join(kept), parts.fragment))


def _linkedin_job_id(canonical_url: str) -> str | None:
    parts = urlsplit(canonical_url)
    host = parts.hostname or ""
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    match = _LINKEDIN_VIEW_PATH.fullmatch(parts.path)
    if match:
        return match.group(1) or match.group(2)
    # Search and collection pages name the displayed job in a parameter.
    if parts.path.startswith("/jobs/") and not parts.path.startswith("/jobs/view/"):
        ids = {value for name, value in parse_qsl(parts.query) if name == "currentJobId"}
        if len(ids) == 1:
            job_id = ids.pop()
            if _LINKEDIN_ID.fullmatch(job_id):
                return job_id
    return None


def identify_job_url(url: str) -> JobIdentity:
    """Return the identity of the job at ``url``.

    Raises:
        InvalidJobUrlError: see ``canonicalize_url``.
    """
    canonical = canonicalize_url(url)
    linkedin_id = _linkedin_job_id(canonical)
    if linkedin_id is not None:
        return JobIdentity(LINKEDIN, linkedin_id)
    encoded = canonical.encode("utf-8")
    if len(encoded) > MAX_URL_ID_BYTES:
        return JobIdentity(URL, f"sha256:{hashlib.sha256(encoded).hexdigest()}")
    return JobIdentity(URL, canonical)
