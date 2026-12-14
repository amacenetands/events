import datetime
from src.normalize.dates import parse_date_specs

T = datetime.date(2026, 11, 18)


def test_hyphenated_day_month_year():
    s = parse_date_specs("19-Nov-2026", T)
    assert [(x.kind, x.start) for x in s] == [("one_off", datetime.date(2026, 11, 19))]


def test_hyphenated_range_and_list():
    r = parse_date_specs("13 to 21-Nov-2026", T)[0]
    assert (r.start, r.end) == (datetime.date(2026, 11, 13), datetime.date(2026, 11, 21))
    m = parse_date_specs("24-Oct, 21-Nov, 5-Dec-2026", T)[0]
    assert m.instances == (datetime.date(2026, 10, 24), datetime.date(2026, 11, 21), datetime.date(2026, 12, 5))
