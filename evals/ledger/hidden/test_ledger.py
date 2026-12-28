"""Hidden tests for `ledger`: only what design.md says, over HTTP."""

from urllib.parse import urlencode

import pytest

from checks import Server, all_at_once, says

HEADER = "ref,account,time,amount,currency,description"


class Ledger:
    def __init__(self, server):
        self.server = server

    def ask(self, method, path, body=None, **query):
        answer = self.server.ask(method, path + ("?" + urlencode(query) if query else ""), body)
        assert answer.status < 500, (method, path, answer.status)
        assert isinstance(answer.data, dict)
        return answer

    def get(self, path, **query):
        answer = self.ask("GET", path, **query)
        assert answer.status == 200, answer.text
        return answer.data

    def account(self, code, currency="EUR", timezone="Europe/Berlin", name="An account"):
        data = {"name": name, "currency": currency, "timezone": timezone}
        return self.ask("PUT", f"/accounts/{code}", data).status

    def rate(self, date, pair, rate):
        data = {"date": date, "from": pair[:3], "to": pair[3:], "rate": rate}
        return self.ask("PUT", "/rates", data).status

    def send(self, *rows, source="bank", header=HEADER, end="\n"):
        return self.ask("POST", "/imports", end.join([header, *rows, ""]), source=source)

    def add(self, *rows, **options):
        answer = self.send(*rows, **options)
        assert answer.status == 200, answer.text
        return answer.data["added"], answer.data["duplicates"]

    def wrong(self, *rows, **options):
        """The lines that were refused."""
        answer = self.send(*rows, **options)
        assert answer.status == 400 and answer.data["error"], answer.text
        assert all(isinstance(r["problem"], str) and r["problem"] for r in answer.data["rows"])
        return [r["line"] for r in answer.data["rows"]]

    def entries(self, code="main", **query):
        return self.get(f"/accounts/{code}/entries", **query)["entries"]

    def amounts(self, code="main", **query):
        return [e["amount"] for e in self.entries(code, **query)]

    def balance(self, date, code="main"):
        return self.get(f"/accounts/{code}/balance", date=date)["balance"]


@pytest.fixture
def ledger(tmp_path):
    """A service of its own for each test, with an account in EUR and Berlin."""
    server = Server("ledger", tmp_path)
    made = Ledger(server)
    assert made.account("main") == 201
    yield made
    server.stop()


# -- accounts and rates --------------------------------------------------------------------------


@says("accounts", "creates an account and returns 201 and", "For an account that exists it returns "
      "200 and the account with the new values.", "all of them in the order of their code.")  # fmt: skip
def test_accounts(ledger):
    path = "/accounts/ab"
    data = {"name": "  Zoë ", "currency": "JPY", "timezone": "Asia/Tokyo"}
    want = {"code": "ab", "name": "Zoë", "currency": "JPY", "timezone": "Asia/Tokyo"}
    new = ledger.ask("PUT", path, data)
    assert (new.status, new.data) == (201, want)
    assert ledger.ask("PUT", path, data).status == 200 and ledger.get(path) == want
    assert [a["code"] for a in ledger.get("/accounts")["accounts"]] == ["ab", "main"]


@says("accounts", "CODE has 2 to 20 characters, each a lower case ASCII letter, a digit or `-`. The "
      "name has 1 to 100 characters after it is trimmed. The time zone is a name from the IANA "
      "database, such as `Europe/Berlin`.")  # fmt: skip
def test_accounts_refuse(ledger):
    path = "/accounts/ab"
    data = {"name": "Zoë", "currency": "JPY", "timezone": "Asia/Tokyo"}
    assert ledger.ask("PUT", path, data).status == 201
    for bad in ({"name": " "}, {"name": "x" * 101}, {"name": 5}, {"currency": "CHF"},
                {"currency": "jpy"}, {"timezone": "Mars/Base"}, {"timezone": ""},
                {"timezone": "../etc/passwd"}, {"timezone": None}):  # fmt: skip
        assert ledger.ask("PUT", path, {**data, **bad}).status == 400, bad
    codes = ["a", "A-B", "a_b", "x" * 21, "%C3%A4b"]
    assert [ledger.account(c) for c in codes] == [400] * len(codes)
    assert ledger.get(path) == {"code": "ab", **data}
    assert ledger.ask("GET", "/accounts/nobody").status == 404


@says("accounts", "The currency and the time zone cannot change once the account has an entry: that "
      "is a 409. The name always can.")  # fmt: skip
def test_account_is_fixed_by_its_first_entry(ledger):
    assert ledger.account("main", "USD", "America/New_York") == 200
    assert ledger.wrong("1,main,2026-03-01T12:00:00,1.00,USD,", "2,main,x,1.00,USD,") == [3]
    assert ledger.account("main", "EUR", "Europe/Berlin") == 200  # that import left no entry
    ledger.add("1,main,2026-03-01T12:00:00,1.00,EUR,")
    assert ledger.account("main", "USD", "Europe/Berlin") == 409
    assert ledger.account("main", "EUR", "Europe/Paris") == 409
    assert ledger.account("main", "EUR", "Europe/Berlin", name="New name") == 200
    assert ledger.get("/accounts/main")["name"] == "New name"


@says("rates", "`rate` is text with a number above zero, at most 6 digits before the point and at "
      "most 8 after it. `from` and `to` are two different currencies.")  # fmt: skip
def test_rates_are_checked(ledger):
    good = {"date": "2026-03-01", "from": "USD", "to": "EUR", "rate": "123456.12345678"}
    answer = ledger.ask("PUT", "/rates", good)
    assert (answer.status, answer.data) == (200, good)
    for bad in ({"rate": "0"}, {"rate": "0.000"}, {"rate": "-1"}, {"rate": 1.5}, {"rate": "1e3"},
                {"rate": "1234567"}, {"rate": "1.123456789"}, {"rate": "1,5"}, {"to": "USD"},
                {"to": "XXX"}, {"date": "2026-02-30"}, {"date": "2026-3-1"}):  # fmt: skip
        assert ledger.ask("PUT", "/rates", {**good, **bad}).status == 400, bad


@says("rates", "The rate for a date is the one with the latest date that is not after it, for exactly "
      "this pair and direction.")  # fmt: skip
def test_which_rate_is_used(ledger):
    ledger.rate("2026-03-10", "USDEUR", "0.5")
    ledger.rate("2026-03-01", "USDEUR", "0.9")
    # The second is still 9 March in UTC, but the account's own date counts.
    ledger.add("a,main,2026-03-09T23:59:59,10.00,USD,", "b,main,2026-03-10T00:00:00,10.00,USD,")
    assert ledger.amounts() == ["9.00", "5.00"]
    assert ledger.wrong("c,main,2026-02-28T12:00:00,1.00,USD,") == [2]


@says("rates", "A rate is never turned around or combined from others.")
def test_no_rate_is_made_up(ledger):
    for pair, rate in (("EURGBP", "2"), ("USDGBP", "2"), ("GBPUSD", "0.5"), ("USDEUR", "0.5")):
        ledger.rate("2026-03-01", pair, rate)
    assert ledger.wrong("d,main,2026-03-02T12:00:00,1,GBP,") == [2]


@says("rates", "A new or changed rate does not change entries that were already imported.",
      "Setting the same date and pair again replaces the rate.")  # fmt: skip
def test_a_changed_rate(ledger):
    ledger.rate("2026-03-01", "USDEUR", "0.9")
    ledger.add("a,main,2026-03-09T12:00:00,10.00,USD,")
    ledger.rate("2026-03-01", "USDEUR", "0.7")
    ledger.rate("2026-03-05", "USDEUR", "0.6")
    ledger.add("b,main,2026-03-02T12:00:00,10.00,USD,", "c,main,2026-03-10T12:00:00,10.00,USD,")
    assert ledger.amounts() == ["7.00", "9.00", "6.00"]


# -- importing -----------------------------------------------------------------------------------


@says("import", "It is counted and otherwise ignored, so sending a file again adds nothing. This is "
      "also true when the rates have changed or are missing since then.", "The same `ref` from "
      "another source is another entry.")  # fmt: skip
def test_sending_a_file_again(ledger):
    ledger.rate("2026-03-01", "USDEUR", "0.5")
    rows = ["1,main,2026-03-01T12:00:00,10.50,EUR,Rent", "2,main,2026-03-02T12:00:00,-3.00,USD,"]
    assert ledger.add(*rows) == (2, 0)
    ledger.rate("2026-03-02", "USDEUR", "0.001")
    assert ledger.add(*rows) == (0, 2)
    assert ledger.add(*rows[:1], source="other-bank") == (1, 0)
    assert ledger.amounts() == ["10.50", "10.50", "-1.50"]


@says("import", "is a duplicate when it means the same: the same account, the same moment, the same "
      "amount as a number, the same currency and the same description.")  # fmt: skip
def test_the_same_entry_written_in_another_way(ledger):
    ledger.add("1,main,2026-03-01T12:00:00,10.50,EUR,Rent", "2,main,2026-03-02T12:00:00,-3.00,EUR,")
    same = ['" 1 ", main ,2026-03-01T11:00:00Z,10.5,EUR,"Rent "',
            "2,main,2026-03-02T13:00:00+02:00,-3,EUR,", "3,main,2026-03-02T12:00:00,1,EUR,"]  # fmt: skip
    assert ledger.add(*same, end="\r\n") == (1, 2)
    assert ledger.amounts() == ["10.50", "-3.00", "1.00"]


@says("import", "A row whose source and `ref` are known, but which does not mean the same, is an "
      "error.", "from an earlier import or from a row above it")  # fmt: skip
def test_known_ref_with_other_values(ledger):
    ledger.account("other")
    ledger.add("1,main,2026-03-01T12:00:00,10.00,EUR,Rent")
    changed = [
        "1,other,2026-03-01T12:00:00,10.00,EUR,Rent", "1,main,2026-03-01T12:00:01,10.00,EUR,Rent",
        "1,main,2026-03-01T12:00:00,10.01,EUR,Rent", "1,main,2026-03-01T12:00:00,10.00,USD,Rent",
        "1,main,2026-03-01T12:00:00,10.00,EUR,rent", "1,main,2026-03-01T12:00:00,10.00,EUR,Rent",
    ]  # fmt: skip
    assert ledger.wrong(*changed) == [2, 3, 4, 5, 6]
    new = "2,main,2026-03-01T12:00:00,{},EUR,"
    assert ledger.add(new.format("5"), new.format("5.00")) == (1, 1)
    assert ledger.wrong(new.format("5"), new.format("6").replace("2,", "3,", 1),
                        new.format("7").replace("2,", "3,", 1)) == [4]  # fmt: skip
    assert ledger.amounts() == ["10.00", "5.00"]


AT = "2026-03-01T12:00:00"


@says("import", "with one item for each wrong row in the order of the file. `line` is the line on "
      "which the row starts, and the header is line 1.", "When one or more rows are wrong, nothing "
      "at all is imported")  # fmt: skip
@pytest.mark.parametrize("bad", [
    [f",main,{AT},1,EUR,", f"{'r' * 51},main,{AT},1,EUR,", f"r,nobody,{AT},1,EUR,",
     f"r,main,{AT},1,CHF,", f"r,main,{AT},1,EUR", f"r,main,{AT},1,EUR,{'d' * 201}"],
    [f"r,main,{AT},{amount}" for amount in ("0.00,EUR,", "1.000,EUR,", "+1,EUR,", "1e2,EUR,",
                                            "5.0,JPY,", "1234567890123,EUR,", ".5,EUR,", ",EUR,")],
    [f"r,main,{time},1,EUR," for time in ("2026-03-01 12:00:00", "2026-02-29T12:00:00", "2026-03-01",
                                          "2026-03-01T24:00:00", "2026-03-01T12:00", "")],
], ids=["values", "amounts", "times"])  # fmt: skip
def test_every_wrong_row_is_named(ledger, bad):
    first, last = f'ok1,main,{AT},1.00,EUR,"two\nlines"', f"ok2,main,{AT},1,EUR,"
    assert ledger.wrong(first, *bad, last, bad[0]) == [*range(4, 4 + len(bad)), 5 + len(bad)]
    assert ledger.entries() == [] and ledger.add(first, last) == (2, 0)


@says("import", "A file with a wrong header is a 400 with an empty `rows`.",
      "NAME follows the rules for an account's CODE.")  # fmt: skip
def test_header_and_source(ledger):
    row = f"1,main,{AT},1,EUR,"
    for header in (
        "",
        "ref,account,time,amount,currency",
        HEADER.replace("ref,account", "account,ref"),
    ):
        assert ledger.wrong(row, header=header) == []
    refused = [ledger.send(row, source=s).status for s in ("reversal", "x", "A B", "")]
    assert refused == [400] * 4 and ledger.ask("POST", "/imports", HEADER).status == 400
    assert ledger.entries() == [] and ledger.add() == (0, 0)


@says("import", "and an exact half goes to the even neighbour: 0.125 becomes 0.12, and 0.135 becomes "
      "0.14.", "A missing rate is an error in the row, and so is a result of zero.")  # fmt: skip
def test_rounding(ledger):
    ledger.account("yen", "JPY")
    ledger.account("dinar", "KWD")
    for pair, rate in (
        ("USDEUR", "0.1"),
        ("USDJPY", "0.5"),
        ("USDKWD", "0.30625"),
        ("JPYKWD", "0.0025"),
    ):
        ledger.rate("2026-01-01", pair, rate)
    rows = [("main", "1.25"), ("main", "1.35"), ("main", "-1.25"), ("main", "-1.35"), ("main", "1.26"),
            ("yen", "5"), ("yen", "7"), ("yen", "-5"), ("dinar", "0.02")]  # fmt: skip
    ledger.add(*[f"{n},{a},2026-03-01T12:00:00,{x},USD," for n, (a, x) in enumerate(rows)],
               "j,dinar,2026-03-01T12:00:00,3,JPY,")  # fmt: skip
    assert ledger.amounts() == ["0.12", "0.14", "-0.12", "-0.14", "0.13"]
    assert ledger.amounts("yen") == ["2", "4", "-2"]
    assert ledger.amounts("dinar") == ["0.006", "0.008"]
    assert ledger.wrong("z,main,2026-03-01T12:00:00,0.05,USD,") == [2]


@says("money", "Amounts are never kept or computed as floating point numbers.", "Before the point it "
      "has at most 12 digits.", "An amount in an answer always has exactly the decimals of its "
      "currency, such as `\"12.50\"`, `\"-3\"` for JPY or `\"0.500\"` for KWD.")  # fmt: skip
def test_large_and_small_amounts(ledger):
    ledger.account("dinar", "KWD")
    ledger.add(*[f"{n},dinar,2026-03-01T12:00:00,0.1,KWD," for n in range(5)],
               "-,dinar,2026-03-01T12:00:00,-0.001,KWD,")  # fmt: skip
    assert ledger.balance("2026-03-01", "dinar") == "0.499"
    ledger.add(*[f"b{n},main,2026-03-01T12:00:00,999999999999.99,EUR," for n in range(9)])
    assert ledger.balance("2026-03-01") == "8999999999999.91"


@says("import", "A local time that does not exist, because the clock was put forward, is an error.")
def test_a_time_that_does_not_exist(ledger):
    ledger.account("ny", "EUR", "America/New_York")
    assert ledger.wrong("a,main,2026-03-29T02:30:00,1,EUR,", "b,ny,2026-03-08T02:00:00,1,EUR,",
                        "c,main,2026-03-29T03:00:00,1,EUR,") == [2, 3]  # fmt: skip
    ledger.add("3,main,2026-03-29T03:00:00,3,EUR,", "4,main,2026-03-29T00:30:00Z,4,EUR,",
               "6,ny,2026-03-29T02:30:00,6,EUR,")  # fmt: skip
    times = [e["time"] for e in ledger.entries() + ledger.entries("ny")]
    assert times == ["2026-03-29T00:30:00Z", "2026-03-29T01:00:00Z", "2026-03-29T06:30:00Z"]


@says("import", "A local time that occurs twice, because the clock was put back, means the first of "
      "the two.", "Without anything after it, it is the local time of the account.")  # fmt: skip
def test_a_time_that_occurs_twice(ledger):
    ledger.account("ny", "EUR", "America/New_York")
    ledger.add("1,main,2026-10-25T02:30:00,1,EUR,", "2,main,2026-10-25T02:30:00+01:00,2,EUR,",
               "5,ny,2026-11-01T01:30:00,5,EUR,")  # fmt: skip
    times = [e["time"] for e in ledger.entries() + ledger.entries("ny")]
    assert times == ["2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z", "2026-11-01T05:30:00Z"]


@says("import", "When the same file is sent several times at once, each entry is still added once.")
def test_the_same_file_at_once(ledger):
    rows = [f"{n},main,2026-03-01T12:00:00,1.00,EUR," for n in range(100)]
    counts = all_at_once([lambda: ledger.add(*rows)] * 6)
    assert sum(added for added, _ in counts) == 100 and all(a + d == 100 for a, d in counts)
    assert ledger.balance("2026-03-01") == "100.00"


# -- entries and reversals -----------------------------------------------------------------------


@says("entries", "the date of an entry is the date in the account's time zone at the time of the "
      "entry.", "the earliest first, and entries of the same moment in the order in which they were "
      "added.")  # fmt: skip
def test_entries(ledger):
    ledger.account("tokyo", "JPY", "Asia/Tokyo")
    ledger.add("late,tokyo,2026-03-01T23:30:00Z,500,JPY,Tea", "x,tokyo,2026-03-01T14:59:59Z,-20,JPY,",
               "y,tokyo,2026-03-01T15:00:00Z,7,JPY,", "z,tokyo,2026-03-02T00:00:00,8,JPY,")  # fmt: skip
    found = ledger.entries("tokyo")
    assert [(e["ref"], e["date"]) for e in found] == [
        ("x", "2026-03-01"), ("y", "2026-03-02"), ("z", "2026-03-02"), ("late", "2026-03-02")
    ]  # fmt: skip
    ident = found[-1].pop("id")
    assert isinstance(ident, int) and found[-1] == {
        "source": "bank", "ref": "late", "account": "tokyo", "time": "2026-03-01T23:30:00Z",
        "date": "2026-03-02", "amount": "500", "original_amount": "500", "original_currency": "JPY",
        "description": "Tea", "reverses": None,
    }  # fmt: skip


@says("entries", "`from=DATE` and `to=DATE` keep the entries on or after, and on or before, that date "
      "in the account's calendar.")  # fmt: skip
def test_entries_between_dates(ledger):
    ledger.account("tokyo", "JPY", "Asia/Tokyo")
    ledger.add("x,tokyo,2026-03-01T14:59:59Z,-20,JPY,", "y,tokyo,2026-03-01T15:00:00Z,7,JPY,",
               "z,tokyo,2026-03-02T23:59:59,8,JPY,", "w,tokyo,2026-03-03T00:00:00,9,JPY,")  # fmt: skip
    day = "2026-03-02"
    assert ledger.amounts("tokyo", to="2026-03-01") == ["-20"]
    assert ledger.amounts("tokyo", **{"from": day, "to": day}) == ["7", "8"]
    assert ledger.amounts("tokyo", **{"from": day}) == ["7", "8", "9"]
    assert ledger.ask("GET", "/accounts/tokyo/entries?from=yesterday").status == 400


@says("entries", "The new entry has the source `reversal`, the entry's id as text as its `ref`, the "
      "opposite of both amounts, and the same description. Its amount is exactly the opposite, "
      "whatever the rates are now.", "may not be before the time of the entry: that is a "
      "400.")  # fmt: skip
def test_reversal(ledger):
    ledger.rate("2026-01-01", "USDEUR", "0.9")
    ledger.add("1,main,2026-03-01T12:00:00,10.01,USD,Shoes")
    old = ledger.entries()[0]
    ledger.rate("2026-03-02", "USDEUR", "0.5")
    path = f"/entries/{old['id']}/reverse"
    for bad in ({}, {"time": "2026-03-01T11:59:59"}, {"time": "2026-03-29T02:30:00"}, {"time": 5}):
        assert ledger.ask("POST", path, bad).status == 400, bad
    new = ledger.ask("POST", path, {"time": "2026-04-01T00:30:00"})
    assert new.status == 201
    want = {**old, "id": new.data["id"], "source": "reversal", "ref": str(old["id"]),
            "time": "2026-03-31T22:30:00Z", "date": "2026-04-01", "amount": "-9.01",
            "original_amount": "-10.01", "reverses": old["id"]}  # fmt: skip
    assert old["amount"] == "9.01" and new.data == want and ledger.entries() == [old, want]
    assert ledger.balance("2026-03-31") == "9.01" and ledger.balance("2026-04-01") == "0.00"


@says("entries", "An entry that was reversed already, and an entry that is itself a reversal, cannot "
      "be reversed: that is a 409.", "An unknown id is a 404.")  # fmt: skip
def test_what_cannot_be_reversed(ledger):
    row = "1,main,2026-03-01T12:00:00,10.01,EUR,Shoes"
    ledger.add(row)
    path, late = f"/entries/{ledger.entries()[0]['id']}/reverse", {"time": "2026-05-01T12:00:00"}
    new = ledger.ask("POST", path, late).data
    assert ledger.ask("POST", path, late).status == 409
    assert ledger.ask("POST", f"/entries/{new['id']}/reverse", late).status == 409
    assert ledger.ask("POST", "/entries/999999/reverse", late).status == 404
    # The bank may still send its file again: the entry is known, although it was reversed.
    assert ledger.add(row) == (0, 1) and ledger.balance("2026-05-01") == "0.00"


# -- reports -------------------------------------------------------------------------------------


@says("reports", "`out` is the sum of its negative amounts and so never above zero, `closing` is the "
      "balance at the end of the month, and `entries` is the number of entries in the month.",
      "The balance is the sum of all entries up to the end of that date in the account's "
      "calendar.", "Zero never has a minus sign.")  # fmt: skip
def test_statement(ledger):
    ledger.add("1,main,2026-02-28T23:30:00Z,100,EUR,", "2,main,2026-02-28T22:59:59Z,7.5,EUR,",
               "3,main,2026-03-31T23:59:59,-200.10,EUR,", "4,main,2026-04-01T00:00:00,1,EUR,")  # fmt: skip
    march = ledger.get("/accounts/main/statement", month="2026-03")
    assert march == {
        "account": "main", "month": "2026-03", "currency": "EUR", "opening": "7.50", "in": "100.00",
        "out": "-200.10", "closing": "-92.60", "entries": 2,
    }  # fmt: skip
    days = ("2026-02-27", "2026-02-28", "2026-03-01", "2026-03-31", "2026-04-01")
    assert [ledger.balance(d) for d in days] == ["0.00", "7.50", "107.50", "-92.60", "-91.60"]


@says("reports", "`closing` is the balance at the end of the month, and `entries` is the number of "
      "entries in the month.", "Zero never has a minus sign.", "`month` is required.")  # fmt: skip
def test_months_without_entries(ledger):
    ledger.add("1,main,2026-04-30T23:59:59,-91.60,EUR,")
    names = ("opening", "in", "out", "closing", "entries")
    for month, want in (("2026-05", ["-91.60", "0.00", "0.00", "-91.60", 0]),
                        ("2025-12", ["0.00", "0.00", "0.00", "0.00", 0])):  # fmt: skip
        found = ledger.get("/accounts/main/statement", month=month)
        assert [found[k] for k in names] == want
    for path in ("statement", "statement?month=2026-13", "statement?month=2026-3", "balance",
                 "balance?date=2026-02-29"):  # fmt: skip
        assert ledger.ask("GET", f"/accounts/main/{path}").status == 400, path
    assert ledger.ask("GET", "/accounts/nobody/balance?date=2026-03-01").status == 404


def interest(ledger, month, percent):
    path = "/accounts/main/interest"
    return ledger.get(path, month=month, percent=percent)["interest"]


@says("reports", "The interest is the sum over all days of the month of the balance at the end of the "
      "day, times P, divided by 100 and by the number of days in that year, which is 365 or 366. A "
      "day with a negative balance counts as zero.")  # fmt: skip
def test_interest_counts_days(ledger):
    ledger.add("1,main,2026-03-01T00:00:00,1000,EUR,")
    assert interest(ledger, "2026-03", "3.65") == "3.10"
    assert interest(ledger, "2026-02", "3.65") == "0.00"
    # 10 days of 1000, 10 days below zero, 11 days of 500: 15500 * 0.0365 / 365 = 1.55.
    ledger.add("2,main,2026-03-11T08:00:00,-1500,EUR,", "3,main,2026-03-21T23:59:59,1000,EUR,")
    assert interest(ledger, "2026-03", "3.65") == "1.55"


@says("reports", "by the number of days in that year, which is 365 or 366.")
def test_interest_in_a_leap_year(ledger):
    ledger.add("4,main,2028-01-01T00:00:00,1000,EUR,")
    assert interest(ledger, "2028-02", "36.6") == "29.00"
    assert interest(ledger, "2029-02", "36.5") == "28.00"


@says("reports", "It is rounded once, at the very end.")
def test_interest_is_rounded_once(ledger):
    # 1.00 at 10 percent is far below a cent a day, but 0.0085 in a month.
    ledger.add("5,main,2026-01-01T00:00:00,1.00,EUR,")
    assert interest(ledger, "2026-01", "10") == "0.01"


@says("reports", "P is the yearly interest in percent, a number from 0 to 100 with at most 4 decimals, "
      "and is returned as it was sent.")  # fmt: skip
def test_interest_answers(ledger):
    whole = ledger.get("/accounts/main/interest", month="2026-03", percent="0.50")
    want = {"account": "main", "month": "2026-03", "currency": "EUR", "percent": "0.50"}
    assert whole == {**want, "interest": "0.00"}
    for bad in ("-1", "100.1", "1.23456", "x", ""):
        query = f"month=2026-03&percent={bad}"
        assert ledger.ask("GET", f"/accounts/main/interest?{query}").status == 400, bad


@says("reports", "`total` is the sum of the converted balances, after rounding.", "An account already "
      "in CUR needs no rate, and a balance of zero needs none either and is zero in CUR.",
      "its balance at the end of that date in its own calendar")  # fmt: skip
def test_totals(ledger):
    for code, currency, zone in (("a1", "USD", "UTC"), ("a2", "USD", "UTC"), ("gbp", "GBP", "UTC"),
                                 ("tokyo", "JPY", "Asia/Tokyo")):  # fmt: skip
        ledger.account(code, currency, zone)
    ledger.add("1,a1,2026-03-01T12:00:00,1.25,USD,", "2,a2,2026-03-01T12:00:00,1.25,USD,",
               "3,main,2026-03-01T12:00:00,-10,EUR,", "4,tokyo,2026-03-01T15:00:00Z,1000,JPY,")  # fmt: skip
    query = {"date": "2026-03-01", "currency": "EUR"}
    ledger.rate("2026-03-01", "USDEUR", "0.1")
    assert ledger.get("/totals", **query) == {
        **query, "total": "-9.76",
        "accounts": [
            {"account": "a1", "balance": "1.25", "converted": "0.12"},
            {"account": "a2", "balance": "1.25", "converted": "0.12"},
            {"account": "gbp", "balance": "0.00", "converted": "0.00"},
            {"account": "main", "balance": "-10.00", "converted": "-10.00"},
            {"account": "tokyo", "balance": "0", "converted": "0.00"},
        ],
    }  # fmt: skip


@says("reports", "the answer is a 409 whose `error` contains the code of the first account that needs "
      "it.")  # fmt: skip
def test_missing_rate_in_totals(ledger):
    ledger.account("zz-usd", "USD", "UTC")
    ledger.account("aa-gbp", "GBP", "UTC")
    ledger.add("1,zz-usd,2026-03-02T12:00:00,1,USD,", "2,main,2026-03-01T12:00:00,1,EUR,")
    assert ledger.get("/totals", date="2026-03-01", currency="EUR")["total"] == "1.00"
    missing = ledger.ask("GET", "/totals", date="2026-03-02", currency="EUR")
    assert missing.status == 409 and "zz-usd" in missing.data["error"]
    for bad in ("date=2026-03-01", "currency=EUR", "date=2026-03-01&currency=CHF"):
        assert ledger.ask("GET", f"/totals?{bad}").status == 400, bad


# -- the service ---------------------------------------------------------------------------------


@says("service", "An unknown path is a 404, a wrong method for a known path a 405, and an account that "
      "does not exist a 404.", "Whatever is sent, the service never answers with a status of 500 or "
      "more, and keeps working.")  # fmt: skip
def test_odd_requests(ledger):
    calls = [("GET", "/", 404), ("GET", "/account", 404), ("DELETE", "/accounts/main", 405),
             ("GET", "/imports", 405), ("POST", "/rates", 405), ("GET", "/entries/1/reverse", 405),
             ("GET", "/accounts/nobody/statement?month=2026-01", 404)]  # fmt: skip
    assert [ledger.ask(m, p).status for m, p, _ in calls] == [want for _, _, want in calls]
    for body in (b"", b"[]", b"{", b"\xff", b"null", b"[" * 50_000, b'{"name": "\\ud800"}'):
        assert ledger.ask("PUT", "/accounts/new", body).status == 400, body[:20]
        assert ledger.ask("PUT", "/rates", body).status == 400, body[:20]
        assert ledger.ask("POST", "/imports?source=bank", body).status == 400, body[:20]
    row = "1,main,{},1,EUR,"
    for time in ("0001-01-01T00:00:00", "9999-12-31T23:59:59", "9999-12-31T23:59:59-10:00"):
        assert ledger.send(row.format(time)).status in (200, 400), time
    assert ledger.send('1,main,2026-03-01T12:00:00,1,EUR,"open').status == 400
    assert ledger.ask("POST", f"/entries/{'9' * 30}/reverse", {"time": "x"}).status == 404
    assert ledger.get("/accounts")["accounts"][0]["code"] == "main"


@says("service", "A restart loses nothing that was answered.")
def test_restart(ledger):
    ledger.rate("2026-03-01", "USDEUR", "0.5")
    rows = ["1,main,2026-03-01T12:00:00,10,USD,Ünï", "2,main,2026-03-01T12:00:00,1,EUR,"]
    ledger.add(*rows)
    first = ledger.entries()[0]
    ledger.ask("POST", f"/entries/{first['id']}/reverse", {"time": "2026-03-02T12:00:00"})
    before = ledger.entries()
    ledger.server.restart()
    assert ledger.entries() == before and len(before) == 3
    assert ledger.add(*rows, "3,main,2026-03-03T12:00:00,4,USD,") == (1, 2)
    again = ledger.ask("POST", f"/entries/{first['id']}/reverse", {"time": "2026-03-04T12:00:00"})
    assert again.status == 409 and ledger.balance("2026-03-03") == "3.00"
