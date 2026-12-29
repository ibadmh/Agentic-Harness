"""Amounts, names, dates and notes: what a person may type, and how it is shown."""

import re
from datetime import date


class TallyError(ValueError):
    pass


def parse_amount(text: str) -> int:
    match = re.fullmatch(r"([0-9]+)(?:\.([0-9]{1,2}))?", text) if isinstance(text, str) else None
    if not match or len(match[1].lstrip("0")) > 7:
        raise TallyError(f"not an amount: {text!r}")
    cents = int(match[1]) * 100 + int((match[2] or "0").ljust(2, "0"))
    if not 0 < cents <= 100_000_000:
        raise TallyError(f"an amount must be more than 0 and at most 1000000.00: {text!r}")
    return cents


def format_amount(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02}"


def one_line(text: str) -> bool:
    return len(text.splitlines()) <= 1 and not text.endswith(("\n", "\r"))


def parse_name(text: str) -> str:
    name = text.strip(" ")
    if not 1 <= len(name) <= 30 or "," in name or ":" in name or not one_line(name):
        raise TallyError(f"not a name: {text!r}")
    return name


def parse_people(text: str) -> list[tuple[str, int]]:
    people = []
    for part in text.split(","):
        name, colon, weight = part.partition(":")
        if colon and not re.fullmatch(r" *[0-9]{1,3} *", weight):
            raise TallyError(f"not a weight: {weight!r}")
        people.append((parse_name(name), int(weight) if colon else 1))
    return people


def format_people(people: list[tuple[str, int]]) -> str:
    return ",".join(name if weight == 1 else f"{name}:{weight}" for name, weight in people)


def parse_date(text: str) -> str:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            raise ValueError
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise TallyError(f"not a date: {text!r}") from None


def parse_note(text: str) -> str:
    note = text.strip(" ")
    if len(note) > 200 or not one_line(note):
        raise TallyError("a note is one line of at most 200 characters")
    return note
