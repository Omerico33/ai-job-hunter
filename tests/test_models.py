from datetime import date

import pytest
from pydantic import ValidationError
from job_hunter.models import LegacyCompanyExclusion


@pytest.fixture
def valid_data() -> dict:
    return {
        "name": "Acme Ltd.",
        "normalized_name": "acme",
        "excluded_at": date(2025, 1, 15),
        "excluded_until": date(2025, 5, 15),
    }


# Valid input tests

def test_valid_model(valid_data):
    model = LegacyCompanyExclusion(**valid_data)

    assert model.name == "Acme Ltd."
    assert model.normalized_name == "acme"
    assert model.excluded_at == date(2025, 1, 15)
    assert model.excluded_until == date(2025, 5, 15)
    assert model.excluded_at_is_estimated is True
    assert model.reason is None


def test_custom_reason(valid_data):
    valid_data["reason"] = "Manual exclusion"
    model = LegacyCompanyExclusion(**valid_data)

    assert model.reason == "Manual exclusion"


def test_non_estimated_date(valid_data):
    valid_data["excluded_at_is_estimated"] = False
    model = LegacyCompanyExclusion(**valid_data)

    assert model.excluded_at_is_estimated is False


def test_equal_dates(valid_data):
    valid_data["excluded_until"] = date(2025, 1, 15)
    model = LegacyCompanyExclusion(**valid_data)

    assert model.excluded_at == model.excluded_until


def test_preserve_original_name(valid_data):
    valid_data["name"] = " Acme Ltd. "
    model = LegacyCompanyExclusion(**valid_data)

    assert model.name == " Acme Ltd. "


def test_date_conversion(valid_data):
    valid_data["excluded_at"] = "2025-01-15"
    model = LegacyCompanyExclusion(**valid_data)

    assert isinstance(model.excluded_at, date)
    assert model.excluded_at == date(2025, 1, 15)


# Invalid input tests

@pytest.mark.parametrize(
    "field, value",
    [
        ("name", ""),
        ("name", " "),
        ("name", "\t\n"),
        ("normalized_name", ""),
        ("normalized_name", " "),
        ("normalized_name", "\t\n"),
        ("excluded_until", date(2025, 1, 14)),
        ("excluded_at", "invalid-date"),
        ("excluded_until", None),
        ("name", None),
    ]
)
def test_invalid_model(valid_data, field, value):
    valid_data[field] = value

    with pytest.raises(ValidationError):
        LegacyCompanyExclusion(**valid_data)


# Missing required fields tests

@pytest.mark.parametrize(
    "field",
    [
        "name",
        "normalized_name",
        "excluded_at",
        "excluded_until",
    ]
)
def test_missing_required_field(valid_data, field):
    del valid_data[field]

    with pytest.raises(ValidationError):
        LegacyCompanyExclusion(**valid_data, )
