"""What each route does. Every function gets the open transaction, so an error changes nothing."""

import csv
import io
import re
import sqlite3
from fractions import Fraction
from zoneinfo import ZoneInfo, available_timezones

from . import values
from .values import Wrong, show_amount, show_time

HEADER = ["ref", "account", "time", "amount", "currency", "description"]
TABLES = """
CREATE TABLE IF NOT EXISTS accounts (
  code TEXT PRIMARY KEY, name TEXT NOT NULL, currency TEXT NOT NULL, timezone TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rates (
  date TEXT, from_ TEXT, to_ TEXT, rate TEXT NOT NULL, PRIMARY KEY (from_, to_, date));
CREATE TABLE IF NOT EXISTS entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ref TEXT NOT NULL,
  account TEXT NOT NULL REFERENCES accounts, time TEXT NOT NULL, date TEXT NOT NULL,
  units INTEGER NOT NULL, original INTEGER NOT NULL, original_currency TEXT NOT NULL,
  description TEXT NOT NULL, reverses INTEGER UNIQUE, UNIQUE (source, ref));
CREATE INDEX IF NOT EXISTS by_date ON entries (account, date);
"""


def account(db, code: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM accounts WHERE code = ?", (code,)).fetchone()
    if not row:
        raise Wrong(f"there is no account {code[:40]!r}", 404)
    return row


def put_account(db, code: str, query: dict, data: dict):
    values.code(code, "the code of an account")
    name = values.text(data, "name").strip()
    if not 1 <= len(name) <= 100:
        raise Wrong("a name has 1 to 100 characters")
    cur, zone = values.currency(values.text(data, "currency")), values.text(data, "timezone")
    if zone not in available_timezones():
        raise Wrong(f"unknown time zone {zone[:60]!r}")
    old = db.execute("SELECT * FROM accounts WHERE code = ?", (code,)).fetchone()
    if not old:
        db.execute("INSERT INTO accounts VALUES (?, ?, ?, ?)", (code, name, cur, zone))
        return 201, dict(account(db, code))
    used = db.execute("SELECT 1 FROM entries WHERE account = ?", (code,)).fetchone()
    if used and (old["currency"], old["timezone"]) != (cur, zone):
        raise Wrong("an account with entries keeps its currency and time zone", 409)
    db.execute(
        "UPDATE accounts SET name = ?, currency = ?, timezone = ? WHERE code = ?",
        (name, cur, zone, code),
    )
    return 200, dict(account(db, code))


def get_account(db, code: str, query: dict, data: dict):
    return 200, dict(account(db, code))


def get_accounts(db, _: str, query: dict, data: dict):
    return 200, {"accounts": [dict(a) for a in db.execute("SELECT * FROM accounts ORDER BY code")]}


def put_rate(db, _: str, query: dict, data: dict):
    day = values.read_date(values.text(data, "date")).isoformat()
    pair = values.currency(values.text(data, "from")), values.currency(values.text(data, "to"))
    rate = values.read_rate(values.text(data, "rate"))
    if pair[0] == pair[1]:
        raise Wrong("a rate needs two different currencies")
    db.execute("REPLACE INTO rates VALUES (?, ?, ?, ?)", (day, *pair, rate))
    return 200, {"date": day, "from": pair[0], "to": pair[1], "rate": rate}


def converted(db, units: int, cur: str, to: str, day: str) -> int:
    if cur == to or not units:
        return units
    row = db.execute(
        "SELECT rate FROM rates WHERE from_ = ? AND to_ = ? AND date <= ?"
        " ORDER BY date DESC LIMIT 1", (cur, to, day),
    ).fetchone()  # fmt: skip
    if not row:
        raise Wrong(f"there is no rate from {cur} to {to} for {day}")
    return values.convert(units, cur, row["rate"], to)


# -- importing -----------------------------------------------------------------------------------


def post_import(db, _: str, query: dict, body: bytes):
    source = values.code(query.get("source", ""), "source")
    if source == "reversal":
        raise Wrong("the source `reversal` is taken")
    try:
        rows = csv.reader(io.StringIO(body.decode("utf-8"), newline=""), strict=True)
        header = next(rows, [])
    except (UnicodeDecodeError, csv.Error):
        header, rows = [], None
    if [h.strip() for h in header] != HEADER:
        raise Wrong(f"the header must be {','.join(HEADER)}", rows=[])
    added, duplicates, wrong = 0, 0, []
    line = rows.line_num + 1
    while True:
        try:
            row = next(rows, None)
            if row is None:
                break
            if row:
                new = add_row(db, source, [v.strip() for v in row])
                added, duplicates = added + new, duplicates + (not new)
        except Wrong as e:
            wrong.append({"line": line, "problem": str(e)})
        except csv.Error as e:
            wrong.append({"line": line, "problem": f"not valid CSV: {e}"})
        line = rows.line_num + 1
    if wrong:
        raise Wrong(f"{len(wrong)} rows are wrong, so nothing was imported", rows=wrong)
    return 200, {"added": added, "duplicates": duplicates}


def add_row(db, source: str, row: list[str]) -> bool:
    """True for a new entry, False for a duplicate."""
    if len(row) != len(HEADER):
        raise Wrong(f"a row has {len(HEADER)} values")
    ref, code, time, amount, cur, description = row
    if not 1 <= len(ref) <= 50 or len(description) > 200:
        raise Wrong("ref has 1 to 50 characters, and description at most 200")
    owner = account(db, code)
    zone = ZoneInfo(owner["timezone"])
    moment = values.read_time(time, zone)
    original = values.read_amount(amount, values.currency(cur))
    if not original:
        raise Wrong("an amount cannot be zero")
    old = db.execute(
        "SELECT * FROM entries WHERE source = ? AND ref = ?", (source, ref)
    ).fetchone()
    if old:
        names = ("account", "time", "original", "original_currency", "description")
        if [old[n] for n in names] != [code, show_time(moment), original, cur, description]:
            raise Wrong(f"{ref!r} was imported before with other values")
        return False
    day = values.local_date(moment, zone)
    units = converted(db, original, cur, owner["currency"], day)
    if not units:
        raise Wrong("the converted amount is zero")
    insert(db, source, ref, code, moment, day, units, original, cur, description, None)
    return True


def insert(db, source, ref, code, moment, day, units, original, cur, description, reverses) -> int:
    if abs(units) >= 2**62:
        raise Wrong("the converted amount is too large")
    return db.execute(
        "INSERT INTO entries (source, ref, account, time, date, units, original,"
        " original_currency, description, reverses) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (source, ref, code, show_time(moment), day, units, original, cur, description, reverses),
    ).lastrowid


# -- entries -------------------------------------------------------------------------------------


def shown(row: sqlite3.Row, cur: str) -> dict:
    return {
        **{n: row[n] for n in ("id", "source", "ref", "account", "time", "date")},
        "amount": show_amount(row["units"], cur),
        "original_amount": show_amount(row["original"], row["original_currency"]),
        **{n: row[n] for n in ("original_currency", "description", "reverses")},
    }


def get_entries(db, code: str, query: dict, data: dict):
    owner = account(db, code)
    first = values.read_date(query["from"]).isoformat() if "from" in query else ""
    last = values.read_date(query["to"]).isoformat() if "to" in query else "9999-12-31"
    rows = db.execute(
        "SELECT * FROM entries WHERE account = ? AND date BETWEEN ? AND ? ORDER BY time, id",
        (code, first, last),
    )
    return 200, {"entries": [shown(r, owner["currency"]) for r in rows]}


def reverse(db, ident: str, query: dict, data: dict):
    old = db.execute("SELECT * FROM entries WHERE CAST(id AS TEXT) = ?", (ident,)).fetchone()
    if not old:
        raise Wrong("there is no such entry", 404)
    owner = account(db, old["account"])
    zone = ZoneInfo(owner["timezone"])
    moment = values.read_time(values.text(data, "time").strip(), zone)
    if show_time(moment) < old["time"]:
        raise Wrong("an entry cannot be reversed before its own time")
    done = db.execute("SELECT 1 FROM entries WHERE reverses = ?", (old["id"],)).fetchone()
    if done or old["reverses"] is not None:
        raise Wrong("this entry cannot be reversed again", 409)
    new = insert(db, "reversal", str(old["id"]), old["account"], moment,
                 values.local_date(moment, zone), -old["units"], -old["original"],
                 old["original_currency"], old["description"], old["id"])  # fmt: skip
    row = db.execute("SELECT * FROM entries WHERE id = ?", (new,)).fetchone()
    return 201, shown(row, owner["currency"])


# -- balances ------------------------------------------------------------------------------------


def days_of(db, code: str) -> dict[str, list[int]]:
    """The amounts of each date. Added up here, because SQLite's sum() can overflow."""
    found: dict[str, list[int]] = {}
    for row in db.execute("SELECT date, units FROM entries WHERE account = ?", (code,)):
        found.setdefault(row["date"], []).append(row["units"])
    return found


def balance_on(days: dict[str, list[int]], day: str) -> int:
    return sum(sum(amounts) for d, amounts in days.items() if d <= day)


def needed(query: dict, name: str) -> str:
    if name not in query:
        raise Wrong(f"{name} is required")
    return query[name]


def get_balance(db, code: str, query: dict, data: dict):
    owner = account(db, code)
    day = values.read_date(needed(query, "date")).isoformat()
    balance = show_amount(balance_on(days_of(db, code), day), owner["currency"])
    return 200, {"account": code, "date": day, "currency": owner["currency"], "balance": balance}


def get_statement(db, code: str, query: dict, data: dict):
    owner = account(db, code)
    month = values.read_month(needed(query, "month"))
    days = days_of(db, code)
    first, last = month[0].isoformat(), month[-1].isoformat()
    amounts = [a for d, found in days.items() if first <= d <= last for a in found]
    closing = balance_on(days, last)
    numbers = {
        "opening": closing - sum(amounts), "in": sum(a for a in amounts if a > 0),
        "out": sum(a for a in amounts if a < 0), "closing": closing,
    }  # fmt: skip
    return 200, {
        "account": code, "month": query["month"], "currency": owner["currency"],
        **{k: show_amount(n, owner["currency"]) for k, n in numbers.items()},
        "entries": len(amounts),
    }  # fmt: skip


def get_interest(db, code: str, query: dict, data: dict):
    owner = account(db, code)
    month = values.read_month(needed(query, "month"))
    percent = needed(query, "percent")
    good = re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,4})?", percent)
    if not good or Fraction(percent) > 100:
        raise Wrong("percent is a number from 0 to 100 with at most 4 decimals")
    days = days_of(db, code)
    total = sum(max(0, balance_on(days, d.isoformat())) for d in month)
    leap = month[0].year % 4 == 0 and (month[0].year % 100 != 0 or month[0].year % 400 == 0)
    interest = round(total * Fraction(percent) / 100 / (366 if leap else 365))
    return 200, {
        "account": code, "month": query["month"], "currency": owner["currency"],
        "percent": percent, "interest": show_amount(interest, owner["currency"]),
    }  # fmt: skip


def get_totals(db, _: str, query: dict, data: dict):
    day = values.read_date(needed(query, "date")).isoformat()
    to = values.currency(needed(query, "currency"))
    total, found = 0, []
    for owner in db.execute("SELECT * FROM accounts ORDER BY code").fetchall():
        balance = balance_on(days_of(db, owner["code"]), day)
        try:
            worth = converted(db, balance, owner["currency"], to, day)
        except Wrong as e:
            raise Wrong(f"{owner['code']}: {e}", 409) from None
        total += worth
        found.append({
            "account": owner["code"], "balance": show_amount(balance, owner["currency"]),
            "converted": show_amount(worth, to),
        })  # fmt: skip
    return 200, {"date": day, "currency": to, "total": show_amount(total, to), "accounts": found}
