from pathlib import Path
from datetime import date

from job_hunter.company_utils import normalize_company_name
from job_hunter.date_utils import interpolate_dates, add_calendar_months
from job_hunter.models import LegacyCompanyExclusion

def read_legacy_companies(path: Path) -> list[str]:
	with open(path, 'r', encoding='utf-8-sig') as f:
		content = f.read().splitlines()
		res = []
		for s in content:
			temp = s.strip()
			if temp != '':
				res.append(temp)
		return res

def prepare_legacy_exclusions(companies:        list[str],
                              start:            date,
                              end:              date,
                              exclusion_months: int
                             ) -> list[LegacyCompanyExclusion]:
	if exclusion_months < 0:
		raise ValueError("Exclusion months value should be non-negative.")
	exclusion_dates = interpolate_dates(start, end, len(companies))
	return [LegacyCompanyExclusion(name=company_name,
                                       normalized_name=normalize_company_name(company_name),
                                       excluded_at=exclusion_date,
                                       excluded_until=add_calendar_months(exclusion_date, exclusion_months)
                                       ) for company_name, exclusion_date in zip(companies, exclusion_dates, strict=True)]
