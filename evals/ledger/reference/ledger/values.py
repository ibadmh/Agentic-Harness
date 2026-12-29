"""Money, dates and times. Amounts are whole numbers of the smallest unit of their currency."""

import re
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo

DECIMALS = {"USD": 2, "EUR": 2, "GBP": 2, "JPY": 0, "KWD": 3}


class Wrong(ValueError):
    def __init__(self, message: str, status: int = 400, **more: object):
        super().__init__(message)
        self.status, self.more = status, more


def text(data: dict, name: str) -> str:
    if not isinstance(data.get(name), str):
        raise Wrong(f"{name} is missing or not text")
    return data[name]


def code(value: str, what: str) -> str:
    if not re.fullmatch(r"[a-z0-9-]{2,20}", value):
        raise Wrong(f"{what} has 2 to 20 characters: a-z, 0-9 and -")
    return value


def currency(value: str) -> str:
    if value not in DECIMALS:
        raise Wrong(f"unknown currency {value[:20]!r}")
    return value


def read_amount(value: str, cur: str) -> int:
    match = re.fullmatch(r"(-?)([0-9]{1,12})(?:\.([0-9]+))?", value)
    if not match or len(match[3] or "") > DECIMALS[cur]:
        raise Wrong(f"not an amount in {cur}: {value[:40]!r}")
    units = int(match[2] + (match[3] or "").ljust(DECIMALS[cur], "0"))
    return -units if match[1] else units


def show_amount(units: int, cur: str) -> str:
    places = DECIMALS[cur]
    digits = str(abs(units)).rjust(places + 1, "0")
    whole = digits if not places else f"{digits[:-places]}.{digits[-places:]}"
    return f"-{whole}" if units < 0 else whole


def convert(units: int, cur: str, rate: str, to: str) -> int:
    return round(Fraction(units) * Fraction(rate) * Fraction(10) ** (DECIMALS[to] - DECIMALS[cur]))


def read_rate(value: str) -> str:
    if not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,8})?", value) or not Fraction(value):
        raise Wrong(f"not a rate: {value[:40]!r}")
    return value


def read_date(value: str) -> date:
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise Wrong(f"not a date: {value[:40]!r}")


def read_month(value: str) -> list[date]:
    """All days of the month."""
    first = read_date(f"{value}-01")
    days = [
        first + timedelta(n) for n in range(31) if first.toordinal() + n <= date.max.toordinal()
    ]
    return [d for d in days if d.month == first.month]


def read_time(value: str, zone: ZoneInfo) -> datetime:
    form = (
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T(?!24)[0-9]{2}:[0-9]{2}:[0-9]{2})(Z|[+-][0-9]{2}:[0-9]{2})?"
    )
    match = re.fullmatch(form, value)
    try:
        if not match:
            raise ValueError
        moment = datetime.fromisoformat(value)
        if match[2]:
            return moment.astimezone(UTC)
        utc = moment.replace(tzinfo=zone).astimezone(UTC)
        back = utc.astimezone(zone).replace(tzinfo=None)
    except (ValueError, OverflowError):
        raise Wrong(f"not a time: {value[:40]!r}") from None
    if back != moment:
        raise Wrong(f"{value} does not exist in {zone.key}, because the clock was put forward")
    return utc


def show_time(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def local_date(moment: datetime, zone: ZoneInfo) -> str:
    try:
        return moment.astimezone(zone).date().isoformat()
    except OverflowError:
        raise Wrong("this time is outside the calendar") from None
