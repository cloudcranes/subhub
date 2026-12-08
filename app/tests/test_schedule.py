import calendar
import time

from services import schedule


def tm_of(y, mo, d, h=0, mi=0):
    return time.localtime(time.mktime((y, mo, d, h, mi, 0, 0, 0, -1)))


def test_cron_valid():
    assert schedule.cron_valid("0 9 * * 1-5") is True
    assert schedule.cron_valid("0 0 * * 7") is True      # 周日可写 7
    assert schedule.cron_valid("*/15 9-17 * * 1-5") is True
    assert schedule.cron_valid("bad") is False
    assert schedule.cron_valid("") is False
    assert schedule.cron_valid("* * * *") is False        # 字段不足


def test_cron_match_weekday():
    fridays = [d for d in range(1, 32)
               if time.localtime(time.mktime((2026, 12, d, 9, 0, 0, 0, 0, -1))).tm_wday == 4]
    assert fridays, "2026-12 应至少有一个周五"
    d = fridays[0]
    assert schedule._cron_match("0 9 * * 1-5", tm_of(2026, 12, d, 9, 0)) is True
    assert schedule._cron_match("0 10 * * 1-5", tm_of(2026, 12, d, 9, 0)) is False


def test_cron_dom_dow_or_semantics():
    # dom 与 dow 同时受限 → 取「或」：13 号 或 周五 命中
    expr = "0 0 13 * 5"
    hit_13_nonfri = hit_fri_non13 = hit_neither = None
    for mo in range(1, 13):
        ndays = calendar.monthrange(2026, mo)[1]
        for d in range(1, ndays + 1):
            wd = time.localtime(time.mktime((2026, mo, d, 0, 0, 0, 0, 0, -1))).tm_wday
            is13, isfri = (d == 13), (wd == 4)
            if is13 and not isfri and hit_13_nonfri is None:
                hit_13_nonfri = (mo, d)
            elif isfri and not is13 and hit_fri_non13 is None:
                hit_fri_non13 = (mo, d)
            elif not is13 and not isfri and hit_neither is None:
                hit_neither = (mo, d)
    assert schedule._cron_match(expr, tm_of(2026, *hit_13_nonfri, 0, 0)) is True
    assert schedule._cron_match(expr, tm_of(2026, *hit_fri_non13, 0, 0)) is True
    assert schedule._cron_match(expr, tm_of(2026, *hit_neither, 0, 0)) is False


def test_next_runs_sparse():
    now = time.mktime((2026, 11, 28, 12, 0, 0, 0, 0, -1))
    runs = schedule.next_runs("0 3 1 1 *", count=5, now_ts=now)
    assert len(runs) == 5
    assert runs[0] == "2027-01-01 03:00"
    leap = schedule.next_runs("0 0 29 2 *", count=5, now_ts=now)
    assert leap and leap[0].startswith("2028-02-29")
    monthly = schedule.next_runs("0 3 1 * *", count=5, now_ts=now)
    assert len(monthly) == 5 and monthly[0] == "2026-12-01 03:00"
