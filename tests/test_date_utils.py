from datetime import date
import pytest
from job_hunter.date_utils import interpolate_dates

@pytest.mark.parametrize(
        "start, end, count, expected",
        [(date(2026,8,1), date(2026,8,5), 3, [date(2026,8,1),date(2026,8,3),date(2026,8,5)]),
         (date(2026,8,1), date(2026,8,5), 4, [date(2026,8,1),date(2026,8,2),date(2026,8,3),date(2026,8,5)]),
         (date(2026,8,1), date(2026,8,2), 14, [date(2026,8,1),date(2026,8,1),date(2026,8,1),date(2026,8,1),
                                               date(2026,8,1),date(2026,8,1),date(2026,8,1),date(2026,8,1),
                                               date(2026,8,1),date(2026,8,1),date(2026,8,1),date(2026,8,1),
                                               date(2026,8,1),date(2026,8,2)]),
         (date(2026,8,1), date(2026,8,5), 0, []),
         (date(2026,8,1), date(2026,8,5), 1, [date(2026,8,1)]),
         (date(2026,8,1), date(2026,8,1), 5, [date(2026,8,1),date(2026,8,1),date(2026,8,1),date(2026,8,1),
                                              date(2026,8,1)]),
        ])

def test_interpolate_dates(start:    date,
                           end:      date,
                           count:    int,
                           expected: list[date]
                           ):
	assert interpolate_dates(start, end, count) == expected

def test_interpolate_dates_extreme_dates_range():
	res = interpolate_dates(date.min, date.max, 300)
	assert len(res) == 300
	assert res[0] == date.min
	assert res[-1] == date.max
	assert all((res[i+1] - res[i]).days in [12214, 12215] for i in range(299))

def test_interpolate_dates_extreme_dates_range_realistic():
	res = interpolate_dates(date(2025,1,1), date(2025,4,29), 258)
	assert len(res) == 258
	assert res[0] == date(2025,1,1)
	assert res[-1] == date(2025,4,29)
	assert all((res[i+1] - res[i]).days in [0, 1] for i in range(257))
	assert len(set(res)) == 119
	assert sum([(res[i] == res[i+1]) for i in range(257)]) == 139

def test_negative_quantity():
	with pytest.raises(ValueError):
		interpolate_dates(date(2026,8,1), date(2026,8,5), -1)

def test_negative_interval():
	with pytest.raises(ValueError):
		interpolate_dates(date(2026,8,5), date(2026,8,1), 5)
