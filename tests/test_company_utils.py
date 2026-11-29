import pytest
from job_hunter.company_utils import normalize_company_name

cases_list = [("ACME", "acme"),
              (" Acme ", "acme"),
              ("Acme Technologies", "acme technologies"),
              ("Acme\tTechnologies", "acme technologies"),
              ("Acme Ltd.", "acme"),
              ("Acme Limited", "acme"),
              ("Acme, Inc.", "acme"),
              ("Acme Incorporated", "acme"),
              ("Acme Corp.", "acme"),
              ("Acme Corporation", "acme"),
              ("Acme LLC", "acme"),
              ("Acme GmbH", "acme"),
              ("Acme Ltd. Inc.", "acme"),
              ("Acme Ltd., Inc.", "acme"),
              ("Acme ,Inc.", "acme"),
              ("Acme,Inc.", "acme"),
              ("ＡＣＭＥ", "acme"),
              ("Straße GmbH", "strasse"),
              ("אופק טכנולוגיות בע\"מ", "אופק טכנולוגיות"),
              ("אופק טכנולוגיות בע\u05F4מ", "אופק טכנולוגיות"),
              ("AT&T", "at&t"),
              ("C++ Technologies", "c++ technologies"),
              ("A-B Solutions", "a-b solutions"),
              ("Limited Edition", "limited edition"),
              ("Acme Israel", "acme israel"),
              ("Zinc", "zinc"),
              ("Ltd.", "ltd."),
              (",Ltd.", ",ltd."),
             ]

@pytest.mark.parametrize("name, expected", cases_list)

def test_normalize_company_name(name:     str,
                                expected: str):
	assert normalize_company_name(name) == expected

@pytest.mark.parametrize("name, expected", cases_list)

def test_idempotency(name: str,
                     expected: str):
	assert normalize_company_name(normalize_company_name(name)) == expected

def test_empty_name():
	with pytest.raises(ValueError):
		normalize_company_name("")

def test_space_only():
	with pytest.raises(ValueError):
		normalize_company_name(" ")

def test_tab_newline_only():
	with pytest.raises(ValueError):
		normalize_company_name("\t\n")
