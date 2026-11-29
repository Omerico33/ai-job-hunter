import unicodedata
import re

def normalize_company_name(name: str) -> str:
	res = unicodedata.normalize("NFKC", name)
	res = res.casefold()
	res = re.sub(r"^\s+", "", res)
	res = re.sub(r"\s+$", "", res)
	res = re.sub(r"\s+", " ", res)
	if res == "":
		raise ValueError("Empty name.")
	tmp = re.sub(r"(((\s|,)+)((ltd)|(limited)|(inc)|(incorporated)|(corp)|(corporation)|(llc)|(gmbh)|(בע\"מ)|(בע\u05F4מ))(\.?))+$", "", res)
	if tmp != "":
		res = tmp
	return res
