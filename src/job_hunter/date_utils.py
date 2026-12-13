from datetime import date, timedelta
from calendar import monthrange

def interpolate_dates(start:  date,
                      end:    date,
                      count:  int
                      ) -> list[date]:
    if (count < 0) or (end < start):
        raise ValueError("Negative count or negative interval.")
    if count == 0:
        return []
    if count == 1:
        return [start]
    d = (end - start).days
    return [start + timedelta(days=(i*d)//(count-1)) for i in range(count)]

def add_calendar_months(start:  date,
                        months: int
                        ) -> date:
    if months < 0:
        raise ValueError("Negative months number.")
    year = start.year + (start.month + months - 1) // 12
    month = (start.month + months - 1) % 12 + 1
    day = min(start.day, monthrange(year, month)[1])
    return date(year, month, day)
