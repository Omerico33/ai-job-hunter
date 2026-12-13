from pydantic import BaseModel, field_validator, model_validator
from datetime import date

class LegacyCompanyExclusion(BaseModel):
	name:                     str
	normalized_name:          str
	excluded_at:              date
	excluded_until:           date
	excluded_at_is_estimated: bool = True
	reason:                   str | None = None

	@field_validator('name', 'normalized_name')
	@classmethod
	def non_empty(cls, v: str) -> str:
		if v.strip() == '':
			raise ValueError('Empty name.')
		return v

	@model_validator(mode='after')
	def excluded_at_before_excluded_until(self) -> "LegacyCompanyExclusion":
		if self.excluded_until < self.excluded_at:
			raise ValueError('excluded_until should not be before excluded_at')
		return self
