from datetime import date, timedelta

def interpolate_dates(  start:  date,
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
