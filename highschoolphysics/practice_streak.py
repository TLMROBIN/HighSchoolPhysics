"""Calendar rules shared by student and teacher practice streaks."""

import os
from datetime import date, timedelta


_ONE_DAY = timedelta(days=1)
# Inclusive dates from State Council notices 〔2024〕12, 〔2025〕7 and 〔2026〕10.
# https://www.forestry.gov.cn/c/www/szxx/594663.jhtml
# https://www.beijing.gov.cn/zhengce/zhengcefagui/202511/t20251104_4258873.html
# https://www.forestry.gov.cn/lyj/1/szxx/20261105/695102.html
_NATIONAL_HOLIDAYS = (
    ('2025-01-01', '2025-01-01'),
    ('2025-01-28', '2025-02-04'),
    ('2025-04-04', '2025-04-06'),
    ('2025-05-01', '2025-05-05'),
    ('2025-05-31', '2025-06-02'),
    ('2025-10-01', '2025-10-08'),
    ('2026-01-01', '2026-01-03'),
    ('2026-02-15', '2026-02-23'),
    ('2026-04-04', '2026-04-06'),
    ('2026-05-01', '2026-05-05'),
    ('2026-06-19', '2026-06-21'),
    ('2026-09-25', '2026-09-27'),
    ('2026-10-01', '2026-10-07'),
    ('2027-01-01', '2027-01-03'),
    ('2027-02-05', '2027-02-13'),
    ('2027-04-03', '2027-04-05'),
    ('2027-05-01', '2027-05-05'),
    ('2027-06-09', '2027-06-09'),
    ('2027-09-15', '2027-09-15'),
    ('2027-10-01', '2027-10-07'),
)


def _school_holidays():
    for entry in os.environ.get('HSP_PRACTICE_HOLIDAYS', '').split(','):
        start, separator, end = entry.strip().partition('..')
        end = end if separator else start
        try:
            if (start <= end and date.fromisoformat(start).isoformat() == start
                    and date.fromisoformat(end).isoformat() == end):
                yield start, end
        except ValueError:
            continue


def count_streak(activity_dates, as_of):
    """Count dates with submissions, bridging empty weekends and holidays."""
    first = min(activity_dates, default=None)
    if first is None or as_of < first:
        return 0
    day = as_of
    if as_of not in activity_dates:
        day -= _ONE_DAY
    holidays = _NATIONAL_HOLIDAYS + tuple(_school_holidays())
    count = 0
    while day >= first:
        if day in activity_dates:
            count += 1
        elif day.weekday() < 5:
            iso_day = day.isoformat()
            if not any(start <= iso_day <= end for start, end in holidays):
                break
        if day == first:
            break
        day -= _ONE_DAY
    return count
