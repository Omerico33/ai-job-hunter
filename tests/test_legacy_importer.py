import pytest
from datetime import date
from pathlib import Path
from job_hunter.legacy_importer import read_legacy_companies, prepare_legacy_exclusions
from job_hunter.models import LegacyCompanyExclusion

@pytest.mark.parametrize(
        "content, expected",
        [("Acme\nNimbus\n", ["Acme", "Nimbus"]),
         ("Acme Technologies\nNimbus Labs", ["Acme Technologies", "Nimbus Labs"]),
         (" Acme \n\tNimbus\t", ["Acme", "Nimbus"]),
         ("Acme\n\n \t\nNimbus\n", ["Acme", "Nimbus"]),
         ("Nimbus\nAcme\nNimbus", ["Nimbus", "Acme", "Nimbus"]),
         ("ACME\nAcme\nacme", ["ACME", "Acme", "acme"]),
         ("Acme Technologies", ["Acme Technologies"]),
         ("", []),
         (" \n\t\n ", []),
         ("Acme\r\nNimbus\r\n", ["Acme", "Nimbus"]),
         ("חברה לדוגמה בע״מ", ["חברה לדוגמה בע״מ"]),
         ("\ufeffAcme\nNimbus", ["Acme", "Nimbus"])
        ])

def test_read_legacy_companies(tmp_path: Path,
                               content:  str,
                               expected: list[str]
                               ):
	path = tmp_path / "example.txt"
	path.write_text(content, encoding="utf-8")
	assert read_legacy_companies(path) == expected

def test_non_existent_file(tmp_path):
	path = tmp_path / "example.txt"
	with pytest.raises(FileNotFoundError):
		read_legacy_companies(path)

companies_inputs = [["Acme Ltd.", "Nimbus Technologies", "Synthetic Labs Inc."],
                    ["Acme Ltd.", "Nimbus", "Acme Ltd."],
                    [],
                    ["Acme Ltd."],
                    ["Acme"],
                    ["Acme"]
                   ]
start_inputs = [date(2025, 1, 1), date(2025, 1, 1), date(2025, 1, 1), date(2025, 1, 1), date(2025, 1, 15), date(2025, 1, 31)]
end_inputs = [date(2025, 1, 11), date(2025, 1, 11), date(2025, 1, 11), date(2025, 1, 11), date(2025, 1, 15), date(2025, 1, 31)]
exclusion_months_inputs = [4, 4, 4, 4, 0, 1]
expected = [[LegacyCompanyExclusion(name="Acme Ltd.",normalized_name="acme",excluded_at=date(2025,1,1),excluded_until=date(2025,5,1)),
             LegacyCompanyExclusion(name="Nimbus Technologies",normalized_name="nimbus technologies",excluded_at=date(2025,1,6),excluded_until=date(2025,5,6)),
             LegacyCompanyExclusion(name="Synthetic Labs Inc.",normalized_name="synthetic labs",excluded_at=date(2025,1,11),excluded_until=date(2025,5,11))
            ],
            [LegacyCompanyExclusion(name="Acme Ltd.",normalized_name="acme",excluded_at=date(2025,1,1),excluded_until=date(2025,5,1)),
             LegacyCompanyExclusion(name="Nimbus",normalized_name="nimbus",excluded_at=date(2025,1,6),excluded_until=date(2025,5,6)),
             LegacyCompanyExclusion(name="Acme Ltd.",normalized_name="acme",excluded_at=date(2025,1,11),excluded_until=date(2025,5,11))
            ],
            [],
            [LegacyCompanyExclusion(name="Acme Ltd.",normalized_name="acme",excluded_at=date(2025,1,1),excluded_until=date(2025,5,1))],
            [LegacyCompanyExclusion(name="Acme",normalized_name="acme",excluded_at=date(2025,1,15),excluded_until=date(2025,1,15))],
            [LegacyCompanyExclusion(name="Acme",normalized_name="acme",excluded_at=date(2025,1,31),excluded_until=date(2025,2,28))]
           ]
prepare_legacy_exclusions_test_parameters_list = [(companies_inputs[i], start_inputs[i], end_inputs[i], exclusion_months_inputs[i], expected[i]) for i in range(6)]


@pytest.mark.parametrize("companies, start, end, exclusion_months, expected", prepare_legacy_exclusions_test_parameters_list)

def test_prepare_legacy_exclusions(companies:        list[str],
                                  start:            date,
                                  end:              date,
                                  exclusion_months: int,
                                  expected:         list[LegacyCompanyExclusion]):
	res = prepare_legacy_exclusions(companies, start, end, exclusion_months)
	assert res == expected
	assert all([(type(comp) is LegacyCompanyExclusion) and (comp.excluded_at_is_estimated is True) and (comp.reason is None) for comp in res])

@pytest.mark.parametrize("companies, start, end, exclusion_months", [(["Acme"], date(2025, 1, 1), date(2025, 1, 11), -1),
                                                                     ([], date(2025, 1, 1), date(2025, 1, 11), -1),
                                                                     (["Acme"], date(2025, 1, 11), date(2025, 1, 1), 4),
                                                                     (["Acme", " "], date(2025, 1, 1), date(2025, 1, 11), 4)
                                                                    ])

def test_value_error(companies:        list[str],
                     start:            date,
                     end:              date,
                     exclusion_months: int):
	with pytest.raises(ValueError):
		prepare_legacy_exclusions(companies, start, end, exclusion_months)
