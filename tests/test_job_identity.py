"""Unit tests for job_hunter.job_identity (synthetic URLs)."""

import pytest

from job_hunter.job_identity import (
    InvalidJobUrlError,
    JobIdentity,
    canonicalize_url,
    identify_job_url,
)


@pytest.mark.parametrize("url", [
    "https://www.linkedin.com/jobs/view/4123456789",
    "https://www.linkedin.com/jobs/view/4123456789/",
    "http://il.linkedin.com/jobs/view/4123456789?refId=a&trackingId=b",
    "https://linkedin.com/jobs/view/engineer-c++-at-acme-4123456789?trk=x",
    "https://WWW.LinkedIn.com/jobs/view/%D7%9E%D7%94-4123456789#top",
    "https://www.linkedin.com/jobs/view/engineer-2024-4123456789",
    "https://www.linkedin.com/jobs/search/?keywords=x&currentJobId=4123456789",
    "https://www.linkedin.com/jobs/collections/recommended/?currentJobId=4123456789",
])
def test_linkedin_urls_of_one_job_share_an_identity(url):
    assert identify_job_url(url) == JobIdentity("linkedin", "4123456789")


@pytest.mark.parametrize("url", [
    "https://www.linkedin.com/jobs/view/engineer-at-studio-2024",  # number of the title
    "https://www.linkedin.com/jobs/view/engineer",
    "https://www.linkedin.com/jobs/view/engineer?currentJobId=4123456789",
    "https://www.linkedin.com/jobs/view/0",
    "https://www.linkedin.com/jobs/search/?currentJobId=1&currentJobId=2",
    "https://www.linkedin.com/jobs/search/?currentJobId=abc",
    "https://www.linkedin.com/company/acme/?currentJobId=4123456789",
    "https://notlinkedin.com/jobs/view/4123456789",
    "https://linkedin.com.example.com/jobs/view/4123456789",
    "https://www.linkedin.com/jobs/view/\u0661\u0662\u0663",  # non-ASCII digits
])
def test_unreliable_linkedin_ids_fall_back_to_the_url(url):
    assert identify_job_url(url).source == "url"


@pytest.mark.parametrize("url, expected", [
    ("HTTPS://Jobs.Example.COM:443/A/b", "https://jobs.example.com/A/b"),
    ("http://example.com:80", "http://example.com/"),
    ("https://example.com:8443/x", "https://example.com:8443/x"),
    ("https://example.com/x?utm_source=a&id=7&UTM_Medium=b&gclid=c", "https://example.com/x?id=7"),
    ("https://example.com/x?utm_source=a", "https://example.com/x"),
    ("https://[2001:DB8::1]:443/x", "https://[2001:db8::1]/x"),
])
def test_canonicalization(url, expected):
    assert canonicalize_url(url) == expected
    assert canonicalize_url(expected) == expected


@pytest.mark.parametrize("first, second", [
    ("https://example.com/job?id=1", "https://example.com/job?id=2"),
    ("https://example.com/job?gh_jid=1", "https://example.com/job?gh_jid=2"),
    ("https://example.com/job?ref=1", "https://example.com/job"),
    ("https://example.com/job?a=1&b=2", "https://example.com/job?b=2&a=1"),
    ("https://example.com/#/job/1", "https://example.com/#/job/2"),
    ("https://example.com/job/A", "https://example.com/job/a"),
    ("https://example.com/job", "https://example.com/job/"),
    ("https://example.com/a%2Fb", "https://example.com/a/b"),
    ("https://a.example.com/job", "https://b.example.com/job"),
])
def test_possibly_significant_differences_are_kept(first, second):
    assert identify_job_url(first) != identify_job_url(second)


@pytest.mark.parametrize("url", [
    "", "example.com/job", "/jobs/1", "ftp://example.com/x", "javascript:alert(1)",
    "https://", "https:///x", "https://user:secret@example.com/x", "https://example.com:bad/x",
    "https://example.com/a b", "https://example.com/a\nb", "https://[::1/x",
])
def test_invalid_urls_are_rejected_without_echoing_them(url):
    with pytest.raises(InvalidJobUrlError) as caught:
        identify_job_url(url)
    assert not url or url not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_very_long_urls_are_identified_by_hash():
    first, second = (identify_job_url(f"https://example.com/{'x' * 5000}{n}") for n in (1, 2))
    assert first != second
    assert first.external_id.startswith("sha256:") and len(first.external_id) < 100
