"""Conservative, configurable screening of job titles.

A title is rejected only if it contains a phrase of a clearly non-development
or clearly managerial role and nothing else in it suggests development work.
Everything else, including a missing title, is kept for later examination.

Titles and phrases are compared as whole words, ignoring case. Separators
(``, ; : / | ( ) [ ]``, dashes, and hyphens between spaces) count as words of
their own, so a phrase never matches across them: "Product / Manager Console"
does not contain "product manager". A phrase may contain separators itself, such
as "Manager, Software Engineering".
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from enum import Enum
from functools import cached_property

from pydantic import BaseModel, ConfigDict, field_validator

_SEPARATOR = r"[,;:/|()\[\]\u2013\u2014]|(?<=\s)-(?=\s)"
_TOKEN = re.compile(rf"[^\W_]+|{_SEPARATOR}")

Tokens = tuple[str, ...]


class RoleRejection(str, Enum):
    """Why a title is clearly out of scope."""

    NON_DEVELOPMENT = "NON_DEVELOPMENT"
    MANAGERIAL = "MANAGERIAL"


def tokenize(text: str) -> Tokens:
    """Split text into case-folded words and separators."""
    return tuple(_TOKEN.findall(unicodedata.normalize("NFKC", text).casefold()))


class _PhraseIndex:
    """Finds phrases in a token sequence."""

    def __init__(self, phrases: Iterable[str]) -> None:
        self._by_first_token: dict[str, list[Tokens]] = {}
        for tokens in dict.fromkeys(map(tokenize, phrases)):
            self._by_first_token.setdefault(tokens[0], []).append(tokens)

    def find(self, tokens: Tokens) -> list[range]:
        """Return the positions covered by each occurrence of a phrase."""
        return [
            range(start, start + len(phrase))
            for start, token in enumerate(tokens)
            for phrase in self._by_first_token.get(token, ())
            if tokens[start:start + len(phrase)] == phrase
        ]


class RoleScreeningPolicy(BaseModel):
    """The phrases that decide. Every list can be replaced by configuration.

    Attributes:
        managerial_phrases: people-management roles.
        non_development_phrases: roles that do not develop software.
        development_terms: signs of hands-on development. One of them outside
            the rejected phrase keeps the job, whichever phrase matched.
        technical_terms: technical areas. They keep a job from being rejected as
            non-development, but not a manager of such an area.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    managerial_phrases: tuple[str, ...] = (
        "engineering manager",
        "manager, software engineering",
        "manager of software engineering",
        "software development manager",
        "r&d manager",
        "engineering director",
        "director of engineering",
        "director of software engineering",
        "director, software engineering",
        "head of engineering",
        "head of software engineering",
        "head of r&d",
        "vp engineering",
        "vp of engineering",
        "vp r&d",
        "vp of r&d",
        "vice president of engineering",
        "vice president of r&d",
    )
    non_development_phrases: tuple[str, ...] = (
        # human resources
        "hr business partner",
        "hr manager",
        "hr generalist",
        "hr coordinator",
        "hr specialist",
        "human resources manager",
        "human resources generalist",
        "human resources business partner",
        "recruiter",
        "recruitment coordinator",
        "recruiting coordinator",
        "recruitment manager",
        "talent acquisition manager",
        "talent acquisition partner",
        "talent acquisition specialist",
        # sales, marketing, and customer relations
        "sales representative",
        "sales development representative",
        "business development representative",
        "business development manager",
        "sales manager",
        "sales director",
        "salesperson",
        "account executive",
        "account manager",
        "customer success manager",
        "customer service representative",
        "marketing manager",
        "marketing specialist",
        "marketing coordinator",
        # finance, legal, and administration
        "accountant",
        "bookkeeper",
        "payroll specialist",
        "financial controller",
        "legal counsel",
        "paralegal",
        "office manager",
        "receptionist",
        "administrative assistant",
        "executive assistant",
        # product and project management
        "product manager",
        "project manager",
        "program manager",
    )
    development_terms: tuple[str, ...] = (
        "engineer",
        "engineers",
        "developer",
        "developers",
        "dev",
        "programmer",
        "programmers",
        "architect",
        "architects",
        "scientist",
        "researcher",
        "devops",
        "sre",
        "tech lead",
        "technical lead",
        "technical leader",
        "team lead",
        "team leader",
        "hands on",
        "hands-on",
        "individual contributor",
        # Not "software engineering" alone, which would also keep managers of it.
        "software engineering intern",
        "software engineering internship",
        "software engineering student",
    )
    technical_terms: tuple[str, ...] = (
        "software development",
        "programming",
        "coding",
        "backend",
        "back end",
        "frontend",
        "front end",
        "fullstack",
        "full stack",
        "embedded",
        "firmware",
        "kernel",
        "algorithm",
        "algorithms",
        "machine learning",
        "deep learning",
        "computer vision",
    )

    @field_validator("*")
    @classmethod
    def _check_phrases(cls, phrases: tuple[str, ...]) -> tuple[str, ...]:
        for phrase in phrases:
            if not any(token[0].isalnum() for token in tokenize(phrase)):
                raise ValueError("every phrase must contain a word")
        return phrases

    @cached_property
    def _managerial(self) -> _PhraseIndex:
        return _PhraseIndex(self.managerial_phrases)

    @cached_property
    def _non_development(self) -> _PhraseIndex:
        return _PhraseIndex(self.non_development_phrases)

    @cached_property
    def _development(self) -> _PhraseIndex:
        return _PhraseIndex(self.development_terms)

    @cached_property
    def _technical(self) -> _PhraseIndex:
        return _PhraseIndex(self.technical_terms)

    def screen(self, title: str | None) -> RoleRejection | None:
        """Return why the title is clearly out of scope, or None to keep the job."""
        if title is None:
            return None
        tokens = tokenize(title)
        managerial = self._managerial.find(tokens)
        non_development = self._non_development.find(tokens)
        if not managerial and not non_development:
            return None

        rejected = {position for match in managerial + non_development for position in match}

        def occurs_elsewhere(terms: _PhraseIndex) -> bool:
            return any(rejected.isdisjoint(match) for match in terms.find(tokens))

        if occurs_elsewhere(self._development):
            return None
        if managerial:
            return RoleRejection.MANAGERIAL
        return None if occurs_elsewhere(self._technical) else RoleRejection.NON_DEVELOPMENT


DEFAULT_ROLE_POLICY = RoleScreeningPolicy()
