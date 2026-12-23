"""Deterministic matching of a job's employer to stored company identities.

Pure logic without a database; nothing here creates, links, or merges
companies. A stored ``company_id`` is an explicit resolution and always wins.
Otherwise the employer names of the job are compared, exactly after
normalization, with company names and aliases. There is no fuzzy matching.

A unique name match is *provisional*: good enough to filter a job by an
exclusion for one run, but never a verified employer identity.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum

from job_hunter.company_utils import normalize_company_name


class EmployerMatchKind(str, Enum):
    """How the employer of one job relates to the stored companies.

    This describes a comparison made now. It is not a company status and is
    never stored.
    """

    RESOLVED = "RESOLVED"  # the job has an explicit company_id
    NAME_MATCH = "NAME_MATCH"  # provisional: exactly one company has this name
    UNKNOWN = "UNKNOWN"  # no company has this name
    MISSING = "MISSING"  # the job names no employer
    AMBIGUOUS = "AMBIGUOUS"  # several companies have this name
    CONFLICTING = "CONFLICTING"  # the job names several employers


@dataclass(frozen=True)
class EmployerMatch:
    """The result of matching one job.

    Attributes:
        company_id: the company, only for RESOLVED and NAME_MATCH.
        candidate_ids: every company that could be the employer.
    """

    kind: EmployerMatchKind
    company_id: int | None = None
    candidate_ids: frozenset[int] = frozenset()

    @property
    def is_confirmed(self) -> bool:
        """True only for an explicit resolution, never for a name match."""
        return self.kind is EmployerMatchKind.RESOLVED

    @property
    def is_unresolved(self) -> bool:
        """True if not even a provisional company is known."""
        return self.company_id is None


class CompanyDirectory:
    """An in-memory index of normalized company names and aliases."""

    def __init__(self, names: Iterable[tuple[str, int]]) -> None:
        """Index ``(normalized name or alias, company_id)`` pairs."""
        index: dict[str, set[int]] = {}
        for normalized_name, company_id in names:
            index.setdefault(normalized_name, set()).add(company_id)
        self._index = {name: frozenset(ids) for name, ids in index.items()}

    def find(self, normalized_name: str) -> frozenset[int]:
        """Return every company with this name or alias."""
        return self._index.get(normalized_name, frozenset())


def _normalized_names(names: Iterable[str | None]) -> set[str]:
    result = set()
    for name in names:
        if name is not None and name.strip():
            result.add(normalize_company_name(name))
    return result


def match_employer(
    directory: CompanyDirectory,
    *,
    company_id: int | None,
    company_name: str | None,
    conflicting_company_names: Iterable[str] | None = None,
) -> EmployerMatch:
    """Match the employer of a job. Ambiguity is reported, never decided.

    An explicit ``company_id`` wins even if the name matches another company:
    an import clears it whenever the job names a different employer, so it was
    chosen knowing the present name.

    Conflicting employer names count as one employer only if every one of them
    uniquely matches the same company (for example, a name and its alias).
    """
    if company_id is not None:
        return EmployerMatch(EmployerMatchKind.RESOLVED, company_id, frozenset({company_id}))

    names = _normalized_names([company_name, *(conflicting_company_names or ())])
    if not names:
        return EmployerMatch(EmployerMatchKind.MISSING)
    matches = [directory.find(name) for name in names]
    candidates = frozenset().union(*matches)
    if len(candidates) == 1 and all(matches):
        return EmployerMatch(EmployerMatchKind.NAME_MATCH, next(iter(candidates)), candidates)
    if len(names) > 1:
        kind = EmployerMatchKind.CONFLICTING
    elif candidates:
        kind = EmployerMatchKind.AMBIGUOUS
    else:
        kind = EmployerMatchKind.UNKNOWN
    return EmployerMatch(kind, None, candidates)
