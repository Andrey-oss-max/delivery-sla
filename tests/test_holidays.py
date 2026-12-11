"""Рабочий календарь на начальных данных базы (db/init.sql): праздники 2026 и 2027 годов, переносы."""
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from sla.calendar import WorkCalendar

INIT = (Path(__file__).resolve().parent.parent / "db" / "init.sql").read_text(encoding="utf-8")


def days(table):
    block = INIT.split(f"INSERT IGNORE INTO {table} (day, name) VALUES")[1:]
    text = "".join(b.split(";")[0] for b in block)
    return frozenset(date.fromisoformat(d) for d in re.findall(r"'(\d{4}-\d{2}-\d{2})'", text))


CAL = WorkCalendar(holidays=days("holiday"), workdays=days("working_weekend"))


def working_days(year):
    d, n = date(year, 1, 1), 0
    while d.year == year:
        n += CAL.is_working(d)
        d += timedelta(days=1)
    return n


@pytest.mark.parametrize("year, expected", [(2026, 247), (2027, 247)])
def test_working_days_match_production_calendar(year, expected):
    """Число рабочих дней совпадает с производственным календарём - праздники года заданы полностью."""
    assert working_days(year) == expected


def test_new_year_2027_is_not_working():
    for d in (date(2027, 1, 1), date(2027, 1, 4), date(2027, 1, 8)):
        assert not CAL.is_working(d), d
    assert CAL.is_working(date(2027, 1, 11))


def test_working_saturday_and_transferred_day_off_2027():
    assert CAL.is_working(date(2027, 2, 20))        # суббота, рабочая по переносу
    assert not CAL.is_working(date(2027, 2, 22))    # понедельник, выходной по переносу


def test_standard_order_before_new_year_waits_for_holidays():
    """Заказ 30.12.2026 после отсечки: 31.12 и 1-10 января нерабочие, в работу 11.01, срок - 12.01.2027."""
    assert CAL.start_day(datetime(2026, 12, 30, 15, 0)) == date(2027, 1, 11)
    assert CAL.standard_deadline(datetime(2026, 12, 30, 15, 0), 1) == datetime(2027, 1, 12, 21, 0)


def test_order_before_cutoff_on_last_working_day_of_2026():
    assert CAL.standard_deadline(datetime(2026, 12, 30, 10, 0), 1) == datetime(2027, 1, 11, 21, 0)


def test_express_order_over_new_year_counts_calendar_hours():
    assert CAL.express_deadline(datetime(2026, 12, 31, 22, 0), 4) == datetime(2027, 1, 1, 2, 0)
