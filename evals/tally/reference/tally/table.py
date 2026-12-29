"""Expenses as CSV."""

import csv
from pathlib import Path

from .money import (
    TallyError,
    format_amount,
    format_people,
    parse_amount,
    parse_date,
    parse_name,
    parse_note,
    parse_people,
)
from .store import append

HEADER = ["date", "payer", "amount", "for", "note"]


def write(path: Path, expenses: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(HEADER)
        for e in expenses:
            people = format_people(e["people"])
            out.writerow([e["date"], e["payer"], format_amount(e["cents"]), people, e["note"]])


def read(path: Path, data: dict) -> int:
    count = 0
    with path.open(encoding="utf-8", newline="") as f:
        rows = csv.reader(f, strict=True)
        line = 1
        try:
            if next(rows, None) != HEADER:
                raise TallyError(f"line 1: the header must be {','.join(HEADER)}")
            line = rows.line_num + 1
            for row in rows:
                if len(row) != len(HEADER):
                    raise TallyError(f"a row has {len(HEADER)} values")
                date, payer, amount, people, note = row
                append(data, parse_date(date), parse_name(payer), parse_amount(amount),
                       parse_people(people), parse_note(note))  # fmt: skip
                count += 1
                line = rows.line_num + 1
        except (TallyError, csv.Error) as e:
            raise TallyError(f"line {line}: {e}") from None
    return count
