"""python -m tally COMMAND FILE ..."""

import argparse
import sys
from datetime import date
from pathlib import Path

from . import table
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
from .shares import balances, settle
from .store import append, changing, load, ordered


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise TallyError(message)


def add(args) -> list[str]:
    when = parse_date(args.date) if args.date is not None else date.today().isoformat()
    people = parse_people(args.people)
    payer, cents, note = parse_name(args.payer), parse_amount(args.amount), parse_note(args.note)
    with changing(args.file) as data:
        number = append(data, when, payer, cents, people, note)
    return [f"added {number}"]


def remove(args) -> list[str]:
    with changing(args.file) as data:
        left = [e for e in data["expenses"] if str(e["id"]) != args.number]
        if len(left) == len(data["expenses"]):
            raise TallyError(f"there is no expense {args.number!r}")
        data["expenses"] = left
    return [f"removed {args.number}"]


def show(args) -> list[str]:
    first = parse_date(args.first) if args.first is not None else ""
    last = parse_date(args.last) if args.last is not None else "9999-12-31"
    person = parse_name(args.person) if args.person is not None else None
    lines = []
    for e in ordered(load(args.file)):
        if not first <= e["date"] <= last:
            continue
        if person is not None and person not in {e["payer"], *(n for n, _ in e["people"])}:
            continue
        line = f"{e['id']} {e['date']} {e['payer']} {format_amount(e['cents'])}"
        line += f" for {format_people(e['people'])}"
        lines.append(line + (f" - {e['note']}" if e["note"] else ""))
    return lines or ["no expenses"]


def balance(args) -> list[str]:
    found = sorted(balances(load(args.file)["expenses"]).items())
    return [f"{name} {format_amount(cents)}" for name, cents in found] or ["no expenses"]


def pay(args) -> list[str]:
    payments = settle(balances(load(args.file)["expenses"]))
    lines = [f"{a} pays {b} {format_amount(cents)}" for a, b, cents in payments]
    return lines or ["nothing to settle"]


def export(args) -> list[str]:
    expenses = ordered(load(args.file))
    table.write(args.csv, expenses)
    return [f"exported {len(expenses)}"]


def take_in(args) -> list[str]:
    with changing(args.file) as data:
        count = table.read(args.csv, data)
    return [f"imported {count}"]


def main() -> int:
    parser = Parser(prog="tally", allow_abbrev=False)
    commands = parser.add_subparsers(required=True, dest="command")

    def command(name, run):
        p = commands.add_parser(name, allow_abbrev=False)
        p.add_argument("file", type=Path)
        p.set_defaults(run=run)
        return p

    p = command("add", add)
    p.add_argument("--payer", required=True)
    p.add_argument("--amount", required=True)
    p.add_argument("--for", dest="people", required=True)
    p.add_argument("--note", default="")
    p.add_argument("--date")
    command("remove", remove).add_argument("number")
    p = command("list", show)
    p.add_argument("--person")
    p.add_argument("--from", dest="first")
    p.add_argument("--to", dest="last")
    command("balance", balance)
    command("settle", pay)
    command("export", export).add_argument("--csv", type=Path, required=True)
    command("import", take_in).add_argument("--csv", type=Path, required=True)
    try:
        args = parser.parse_args()
        print("\n".join(args.run(args)))
        return 0
    except (TallyError, OSError, UnicodeError) as e:
        print("error: " + " ".join(str(e).split()), file=sys.stderr)
        return 2


sys.exit(main())
