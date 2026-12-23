"""Unit tests for the title screening policy (no database)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from job_hunter.role_screening import DEFAULT_ROLE_POLICY, RoleRejection, RoleScreeningPolicy


@pytest.mark.parametrize("title", [
    "HR Business Partner",
    "hr business partner - R&D",
    "Sales Representative",
    "Software Sales Representative",
    "Recruitment Coordinator",
    "Senior Technical Recruiter",
    "Accountant",
    "Product Manager",
    "Technical Project Manager (Hybrid)",
    "Software Engineering Program Manager",
])
def test_clear_non_development_roles_are_rejected(title):
    assert DEFAULT_ROLE_POLICY.screen(title) is RoleRejection.NON_DEVELOPMENT


@pytest.mark.parametrize("title", [
    "Software Engineering Manager",
    "SOFTWARE  ENGINEERING\tMANAGER",
    "Ｅngineering Manager",
    "Senior Engineering Manager, Payments",
    "Manager, Software Engineering",
    "Firmware Engineering Manager",
    "Director of Engineering",
    "VP R&D",
    "Head of R&D",
])
def test_clear_managerial_roles_are_rejected(title):
    assert DEFAULT_ROLE_POLICY.screen(title) is RoleRejection.MANAGERIAL


@pytest.mark.parametrize("title", [
    "Embedded Software Engineer",
    "Firmware Engineer",
    "Senior Backend Developer",
    "Junior Python Developer",
    "Linux Kernel Engineer",
    "Software Architect",
    "Technical Lead",
    "Algorithm Engineer",
    "System Software Engineer",
    # seniority, experience, and technology
    "Intern", "Student Developer", "Principal Engineer", "Staff Engineer (15+ years)",
    "COBOL Developer", "C++ / Rust Engineer", "R Programmer",
])
def test_development_roles_are_kept(title):
    assert DEFAULT_ROLE_POLICY.screen(title) is None


@pytest.mark.parametrize("title", [
    # a rejected phrase next to a sign of development work
    "Software Engineer, Engineering Manager Tools",
    "Engineering Manager / Tech Lead",
    "Hands-On Engineering Manager",
    "Backend Developer - Recruiter Platform",
    "Backend - Recruiter Platform",
    "Embedded, Product Manager Console",
    "Office Manager & Junior Dev",
    "Software Engineering Intern - Product Manager Tools",
    "Software Engineering Student, Project Manager Platform",
    "Software Engineering Internship (Recruiter Platform)",
    # words that merely contain or resemble a phrase
    "Memory Manager Engineer", "Package Manager", "Software Configuration Manager",
    "Device Driver Specialist", "Accountants Portal", "Preengineering Managers",
    # phrases across separators
    "Product, Manager Console", "Product - Manager Console", "Product (Manager Console)",
    # ambiguous roles
    "Sales Engineer", "Team Leader", "Group Manager", "CTO", "Data Analyst", "QA Tester",
    "Scrum Master", "Manager", "Consultant", "Technical Writer", "Engineering",
])
def test_ambiguous_titles_are_kept(title):
    assert DEFAULT_ROLE_POLICY.screen(title) is None


@pytest.mark.parametrize("title", [None, "", "  ", "---", "מפתחת תוכנה", "🚀"])
def test_missing_or_unreadable_titles_are_kept(title):
    assert DEFAULT_ROLE_POLICY.screen(title) is None


def test_configured_lists_replace_only_the_given_defaults():
    policy = RoleScreeningPolicy.model_validate_json(
        '{"non_development_phrases": ["sales engineer", "גיוס"]}')
    # A development term inside the rejected phrase does not protect the title.
    assert policy.screen("Senior Sales Engineer") is RoleRejection.NON_DEVELOPMENT
    assert policy.screen("Sales Engineer / Developer") is None
    assert policy.screen("רכזת גיוס") is RoleRejection.NON_DEVELOPMENT
    assert policy.screen("Accountant") is None
    assert policy.screen("Engineering Manager") is RoleRejection.MANAGERIAL


def test_empty_lists_disable_the_screening():
    policy = RoleScreeningPolicy(managerial_phrases=(), non_development_phrases=())
    assert policy.screen("Engineering Manager") is None


@pytest.mark.parametrize("text", [
    '{"managerial_phrases": [""]}',
    '{"managerial_phrases": [" & "]}',
    '{"managerial_phrases": [","]}',
    '{"managerial_phrases": "engineering manager"}',
    '{"unknown_list": []}',
    "[]",
    "not json",
])
def test_invalid_policies_are_refused(text):
    with pytest.raises(ValidationError):
        RoleScreeningPolicy.model_validate_json(text)
