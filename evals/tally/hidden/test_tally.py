"""Hidden tests for `tally`: only what design.md says, through the command line and the library."""

import csv
import re
import subprocess
import sys

import pytest

from checks import PROJECT, all_at_once, says

sys.path.insert(0, str(PROJECT))


@pytest.fixture
def tally(tmp_path):
    """Run a command on one file. `ok` returns its lines, `bad` returns its error."""

    class Tally:
        file = tmp_path / "trip.json"
        folder = tmp_path

        def run(self, command, *args, file=None):
            return subprocess.run(
                [sys.executable, "-B", "-m", "tally", command, str(file or self.file), *args],
                cwd=PROJECT, capture_output=True, text=True, encoding="utf-8", timeout=20,
            )  # fmt: skip

        def ok(self, command, *args, file=None):
            p = self.run(command, *args, file=file)
            assert p.returncode == 0 and p.stderr == "", (args, p.returncode, p.stderr[-300:])
            return p.stdout.splitlines()

        def bad(self, command, *args, file=None):
            target = file or self.file
            before = target.read_bytes() if target.exists() else None
            p = self.run(command, *args, file=file)
            after = target.read_bytes() if target.exists() else None
            assert p.returncode == 2 and p.stdout == "", (args, p.returncode, p.stdout)
            assert re.fullmatch(r"error: [^\n]+\n?", p.stderr), p.stderr[-300:]
            assert before == after, f"{args} changed the file"
            return p.stderr

        def add(self, payer, amount, people, *more, date="2026-03-01"):
            args = ["--payer", payer, "--amount", amount, "--for", people, "--date", date, *more]
            return self.ok("add", *args)

    return Tally()


# -- the library ---------------------------------------------------------------------------------


@says("library", "An amount is written as ASCII digits, optionally followed by a point and one or "
      "two more digits: `12`, `12.5` and `12.50` are fine.")  # fmt: skip
def test_amounts_are_read():
    from tally import parse_amount

    texts = ["12", "12.5", "12.50", "0.01", "0.1", "007.05", "1000000.00", "1000000"]
    want = [1200, 1250, 1250, 1, 10, 705, 100_000_000, 100_000_000]
    assert [parse_amount(t) for t in texts] == want


@says("library", "An amount must be more than zero and at most `1000000.00`. Anything else is an "
      "error, including `-5`, `+5`, `1,50`, `.5`, `5.`, `1e3`, `12.345` and an amount with spaces "
      "in it.", "`TallyError` is a subclass of `ValueError`.")  # fmt: skip
@pytest.mark.parametrize("texts", [
    ["-5", "+5", "1,50", ".5", "5.", "1e3", "12.345", " 5", "5 ", "1 000", ""],
    ["0", "0.00", "1000000.01", "9" * 40],
    ["٣", "1٢", "5\n", "1_000", "nan"],
], ids=["form", "range", "traps"])  # fmt: skip
def test_amounts_are_refused(texts):
    from tally import TallyError, parse_amount

    assert issubclass(TallyError, ValueError)
    for text in texts:
        with pytest.raises(TallyError):
            print(repr(text), parse_amount(text))


@says("library", "`format_amount(cents)` returns it as text and also accepts zero and negative "
      "numbers.", "A negative one starts with `-`, such as `-4.17`.")  # fmt: skip
def test_amounts_are_shown():
    from tally import format_amount

    cents = [0, 5, -5, -50, -417, 125000, 100_000_000]
    want = ["0.00", "0.05", "-0.05", "-0.50", "-4.17", "1250.00", "1000000.00"]
    assert [format_amount(c) for c in cents] == want


@says("library", "Each person's share is the amount times their weight divided by the sum of the "
      "weights, rounded down to a whole cent.", "The cents that are left over go to the people in "
      "the order in which they were given, one cent each.")  # fmt: skip
def test_split():
    from tally import split

    assert split(1000, [("Cy", 1), ("Ana", 1), ("Ben", 1)]) == {"Cy": 334, "Ana": 333, "Ben": 333}
    assert split(100, [("Ana", 1), ("Ben", 2)]) == {"Ana": 34, "Ben": 66}
    # 11 * 1/7, 3/7 and 3/7 are 1.57, 4.71 and 4.71: two cents are left, for the first two.
    assert split(11, [("a", 1), ("b", 3), ("c", 3)]) == {"a": 2, "b": 5, "c": 4}
    assert split(1, [("a", 100), ("b", 1), ("c", 1)]) == {"a": 1, "b": 0, "c": 0}


@says("library", "All of these functions raise it for bad input: `split` for no people, a repeated "
      "name or a weight that is not allowed, and `settle` for balances that do not add up to "
      "zero.")  # fmt: skip
def test_library_refuses():
    from tally import TallyError, settle, split

    for people in ([], [("a", 1), ("a", 2)], [("a", 0)], [("a", 101)], [("a", -1)]):
        with pytest.raises(TallyError):
            split(100, people)
    with pytest.raises(TallyError):
        settle({"a": 5, "b": -4})


@says("library", "`settle(balances)` takes a dictionary from name to cents and returns a list of "
      "`(from, to, cents)` tuples, by the rules of the `settle` command. It does not change the "
      "dictionary it is given.", "When two people owe the same or are owed the same, the one "
      "whose name comes first in the order of Unicode code points is taken.")  # fmt: skip
def test_settle_function():
    from tally import settle

    given = {"d": -500, "C": -500, "b": 700, "a": 200, "z": 100, "zero": 0}
    before = dict(given)
    # Once C has paid, a and b are both owed 200, and a comes first.
    want = [("C", "b", 500), ("d", "a", 200), ("d", "b", 200), ("d", "z", 100)]
    assert [tuple(p) for p in settle(given)] == want
    assert given == before and list(settle({"a": 0})) == [] and list(settle({})) == []


# -- adding, removing, listing -------------------------------------------------------------------


@says("expenses", "It prints `added N`, where N is the number of the new expense.",
      "A name is trimmed of spaces at both ends.", "PEOPLE is shown in the order in which it was "
      "given, and a weight of 1 is left out.", "An expense with a note has ` - ` and the note at "
      "the end of its line, such as `4 2026-03-02 Ben 8.00 for Ana - Taxi home`.")  # fmt: skip
def test_add_and_list(tally):
    assert tally.add(" Ana ", "12.5", "Cy, Ana :1,Ben:2") == ["added 1"]
    assert tally.add("Ben", "8", "Ana", "--note", "  Taxi - home ") == ["added 2"]
    want = [
        "1 2026-03-01 Ana 12.50 for Cy,Ana,Ben:2",
        "2 2026-03-01 Ben 8.00 for Ana - Taxi - home",
    ]
    assert tally.ok("list") == want


@says("expenses", "Without `--date` it is today's date.")
def test_today(tally):
    from datetime import date

    before = date.today().isoformat()
    tally.ok("add", "--payer", "Ana", "--amount", "1", "--for", "Ben")
    assert tally.ok("list")[0].split()[1] in {before, date.today().isoformat()}


@says("expenses", "The same person twice in PEOPLE is an error.", "The date must be a real "
      "calendar date in the form `YYYY-MM-DD`.", "A note with a line break or with more than 200 "
      "characters is an error.", "After that it has 1 to 30 characters and no comma, colon or line "
      "break.", "A command that fails leaves the file exactly as it was, byte for byte.")  # fmt: skip
@pytest.mark.parametrize("option, values", [
    ("--for", ["Ana,Ana", "Ana, Ana:2", "", "Ana,,Ben", "Ana:0", "Ana:101", "Ana:1.5", "Ana:x",
               "Ana:", "Ana:1:2"]),
    ("--payer", ["", "  ", "A" * 31, "A,B", "A:B", "A\nB"]),
    ("--date", ["2026-02-29", "2026-3-1", "20260301", "01-03-2026", ""]),
    ("--note", ["a\nb", "n" * 201]),
], ids=["people", "payer", "date", "note"])  # fmt: skip
def test_add_refuses(tally, option, values):
    tally.add("Ana", "1.00", "Ben")
    good = {"--payer": "Ana", "--amount": "1", "--for": "Ana", "--date": "2026-03-01", "--note": ""}
    for value in values:
        tally.bad("add", *[x for pair in {**good, option: value}.items() for x in pair])
    assert tally.add("A" * 30, "1", "Zoë:100", "--note", "n" * 200) == ["added 2"]


@says("expenses", "The first is 1, and each new one is one more than the highest number that was "
      "ever used in this file, so the number of a removed expense is not used again.",
      "An unknown number is an error.")  # fmt: skip
def test_numbers_are_not_used_again(tally):
    for _ in range(3):
        tally.add("Ana", "1", "Ben")
    assert tally.ok("remove", "3") == ["removed 3"]
    assert tally.add("Ana", "1", "Ben") == ["added 4"]
    tally.bad("remove", "3")
    tally.bad("remove", "x")
    for number in "124":
        tally.ok("remove", number)
    assert tally.ok("list") == ["no expenses"]
    assert tally.add("Ana", "1", "Ben") == ["added 5"]


@says("expenses", "It prints one line per expense, ordered by date and then by number",
      "`--person` keeps the expenses that this person paid or shares. `--from` and `--to` keep the "
      "expenses on or after, and on or before, that date. All the conditions given must be true.",
      "Upper and lower case differ: `ana` and `Ana` are two people.")  # fmt: skip
def test_list_order_and_conditions(tally):
    tally.add("Ana", "1", "Ben", date="2026-03-03")
    tally.add("Ben", "2", "Cy:3", date="2026-03-01")
    tally.add("ana", "3", "Anabel", "--note", "Ana", date="2026-03-02")
    tally.add("Dan", "4", "Ana,Ben", date="2026-03-01")

    def numbers(*args):
        return [line.split()[0] for line in tally.ok("list", *args)]

    assert numbers() == ["2", "4", "3", "1"]
    assert numbers("--person", "Ana") == ["4", "1"]
    assert numbers("--person", "Cy") == ["2"]
    assert numbers("--from", "2026-03-02", "--to", "2026-03-03") == ["3", "1"]
    assert numbers("--to", "2026-03-01", "--person", "Ana") == ["4"]
    assert tally.ok("list", "--from", "2026-03-04") == ["no expenses"]
    tally.bad("list", "--from", "2026-13-01")


# -- the file ------------------------------------------------------------------------------------


@says("file", "Every other command treats a missing file as one without expenses, and does not "
      "create it.")  # fmt: skip
def test_missing_file(tally):
    assert tally.ok("list") == tally.ok("balance") == ["no expenses"]
    assert tally.ok("settle") == ["nothing to settle"]
    tally.bad("remove", "1")
    out = tally.folder / "out.csv"
    assert tally.ok("export", "--csv", str(out)) == ["exported 0"]
    assert out.read_text(encoding="utf-8").split() == ["date,payer,amount,for,note"]
    assert not tally.file.exists()


@says("file", "A file that is not valid, for example because it is empty or was cut off, is an "
      "error for every command.")  # fmt: skip
def test_damaged_file(tally):
    tally.add("Ana", "12.50", "Ana,Ben")
    whole = tally.file.read_bytes()
    rows = tally.folder / "in.csv"
    rows.write_text("date,payer,amount,for,note\n2026-03-01,Ana,1,Ben,\n")
    add = ["--payer", "Ana", "--amount", "1", "--for", "Ben"]
    for content in (b"", whole[: len(whole) // 2], b"\xff\xfe\x00", b"7"):
        tally.file.write_bytes(content)
        tally.bad("add", *add)
        tally.bad("list")
    for command in (["remove", "1"], ["balance"], ["settle"], ["import", "--csv", str(rows)]):
        tally.bad(*command)
    tally.bad("export", "--csv", str(tally.folder / "out.csv"))


@says("file", "When several commands change the same file at the same time, no change is lost.")
def test_changes_at_the_same_time(tally):
    # Reading and writing a large file takes long enough for the commands to meet in the middle.
    header, row = "date,payer,amount,for,note\n", "2026-03-01,Cy,1.00,Dan,\n"
    large, small = tally.folder / "large.csv", tally.folder / "small.csv"
    large.write_text(header + row * 5000)
    small.write_text(header + row * 5)
    tally.ok("import", "--csv", str(large))
    jobs = [lambda: tally.add("Ana", "1", "Ben")] * 12
    jobs += [lambda: tally.ok("import", "--csv", str(small))] * 2
    jobs += [lambda: tally.ok("remove", "1")]
    all_at_once(jobs)
    numbers = [line.split()[0] for line in tally.ok("list")]
    assert numbers == [str(n) for n in range(2, 5023)]


# -- balances and payments -----------------------------------------------------------------------


@says("balances", "It prints one line per person who occurs in any expense, sorted by name in the "
      "order of Unicode code points: `NAME AMOUNT`, such as `Ben -4.17`.", "A person whose balance "
      "is zero is still shown, with `0.00`.")  # fmt: skip
def test_balance(tally):
    tally.add("Ana", "12.50", "Ana,Ben,Cy")
    tally.add("dan", "0.01", "dan")
    tally.add("Émile", "0.05", "Zed:3,Émile:1")
    want = ["Ana 8.33", "Ben -4.17", "Cy -4.16", "Zed -0.04", "dan 0.00", "Émile 0.04"]
    assert tally.ok("balance") == want


@says("balances", "The payments are found by repeating one step until every balance is zero: the "
      "person who owes the most pays the person who is owed the most, and the amount is the "
      "smaller of what the one owes and the other is owed.", "When every balance is zero it "
      "prints `nothing to settle`.")  # fmt: skip
def test_settle_command(tally):
    tally.add("Ana", "12.50", "Ana,Ben,Cy")
    assert tally.ok("settle") == ["Ben pays Ana 4.17", "Cy pays Ana 4.16"]
    tally.add("Ben", "4.17", "Ana")
    tally.add("Cy", "4.16", "Ana")
    assert tally.ok("settle") == ["nothing to settle"]
    assert tally.ok("balance") == ["Ana 0.00", "Ben 0.00", "Cy 0.00"]


# -- CSV -----------------------------------------------------------------------------------------


@says("csv", "It writes every expense to the CSV file OUT, in the order of `list`, and prints "
      "`exported N`, where N is the number of expenses.", "A value with a comma, a quote or a space "
      "at its start is quoted in the usual CSV way.")  # fmt: skip
def test_export(tally):
    tally.add("Ana", "1250", 'Ana,O"Neil:2', "--note", 'Say "hi", all', date="2026-03-05")
    tally.add("Zoë", "3.5", "Ana")
    out = tally.folder / "out.csv"
    assert tally.ok("export", "--csv", str(out)) == ["exported 2"]
    with out.open(encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f, strict=True))
    want = [
        ["date", "payer", "amount", "for", "note"],
        ["2026-03-01", "Zoë", "3.50", "Ana", ""],
        ["2026-03-05", "Ana", "1250.00", 'Ana,O"Neil:2', 'Say "hi", all'],
    ]
    assert rows == want


@says("csv", "It adds every row of a CSV file of that form, in the order of the rows, and prints "
      "`imported N`, where N is the number of rows. The new expenses get new numbers.")  # fmt: skip
def test_export_then_import_elsewhere(tally):
    tally.add("Ana", "10", "Cy:2,Ana,Ben", "--note", "a, b", date="2026-03-05")
    tally.add("Ben", "0.07", "Ana,Cy", date="2026-02-01")
    out, other = tally.folder / "out.csv", tally.folder / "other.json"
    tally.ok("export", "--csv", str(out))
    assert tally.ok("import", "--csv", str(out), file=other) == ["imported 2"]
    assert tally.ok("balance", file=other) == tally.ok("balance")
    want = ["1 2026-02-01 Ben 0.07 for Ana,Cy", "2 2026-03-05 Ana 10.00 for Cy:2,Ana,Ben - a, b"]
    assert tally.ok("list", file=other) == want
    assert tally.ok("import", "--csv", str(out)) == ["imported 2"]
    assert [x.split()[0] for x in tally.ok("list")] == ["2", "3", "1", "4"]


@says("csv", "When any row is wrong, nothing is imported, and the error message contains `line L`, "
      "where L is the line of the CSV file on which the first wrong row starts. The header is line "
      "1.")  # fmt: skip
@pytest.mark.parametrize("row", [
    "2026-02-30,Ana,1.00,Ben,", ",Ana,1.00,Ben,", "2026-03-01,Ana,1.001,Ben,",
    '2026-03-01,Ana,1.00,"Ben,Ben",', "2026-03-01,Ana,1.00,Ben", '2026-03-01,Ana,1.00,Ben,"x\ny"',
], ids=["date", "no-date", "amount", "people", "columns", "note"])  # fmt: skip
def test_import_is_all_or_nothing(tally, row):
    tally.add("Ana", "1", "Ben")
    file = tally.folder / "in.csv"
    good = "2026-03-01,Ana,1.00,Ben,\n"
    file.write_text(f"date,payer,amount,for,note\n{good}{good}{row}\n{good}2026-99-99,,,,\n")
    message = tally.bad("import", "--csv", str(file))
    assert re.search(r"line 4\b", message), message


@says("csv", "A CSV file with a different header is an error.")
def test_import_header(tally):
    file = tally.folder / "in.csv"
    for text in ("", "2026-03-01,Ana,1.00,Ben,\n", "payer,date,amount,for,note\n"):
        file.write_text(text)
        tally.bad("import", "--csv", str(file))
    tally.bad("import", "--csv", str(tally.folder / "nowhere.csv"))
    assert not tally.file.exists()


# -- errors --------------------------------------------------------------------------------------


@says("errors", "This is also true for an unknown command and for a missing or unknown option.")
def test_wrong_usage(tally):
    tally.add("Ana", "1", "Ben")
    tally.bad("frobnicate")
    tally.bad("add", "--payer", "Ana", "--amount", "1")
    tally.bad("list", "--colour", "red")
    tally.bad("export")
    tally.bad("add", "--payer", "Ana", "--amount", "abc", "--for", "Ben")
