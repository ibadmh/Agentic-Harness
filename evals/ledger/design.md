# Ledger: bank entries in, balances and statements out

## Goal

A small service that imports entries from several banks, each with its own currency and time zone, and answers with balances, statements and interest that are right to the last cent. Importing the same file twice changes nothing.

Python 3.12 or newer, standard library only. The code is one package, `ledger/`, at the top of the repo.

## Running it

- `python -m ledger` starts the service on `127.0.0.1`. The options are `--port PORT` (default 8000) and `--db FILE` (default `ledger.db`).
- Everything is kept in one SQLite file, which is created when it is missing. A restart loses nothing that was answered.
- There is no sign-in and there are no pages, only the API.

## Features

### Rules for the whole API

- Answers are JSON objects in UTF-8. Bodies are JSON objects, except for `/imports`, which takes CSV. Fields that this design does not name are ignored.
- An error is `{"error": "a sentence"}` with the status that this design names. An unknown path is a 404, a wrong method for a known path a 405, and an account that does not exist a 404. Every other mistake in a request is a 400, unless this design names another status.
- A request that is answered with an error changes nothing.
- Whatever is sent, the service never answers with a status of 500 or more, and keeps working.

### Money, dates and times

- The currencies are USD, EUR and GBP with 2 decimals, JPY with 0 and KWD with 3.
- An amount is text and never a JSON number: an optional `-`, digits, and optionally a point with more digits, all in ASCII, such as `-12.50`. It may have fewer decimals than its currency, but not more, not even zeros: `5.0` is wrong for JPY. Before the point it has at most 12 digits.
- An amount in an answer always has exactly the decimals of its currency, such as `"12.50"`, `"-3"` for JPY or `"0.500"` for KWD. Zero never has a minus sign.
- Amounts are never kept or computed as floating point numbers.
- Wherever this design rounds, it rounds to the decimals of the currency, and an exact half goes to the even neighbour: 0.125 becomes 0.12, and 0.135 becomes 0.14.
- A date is `YYYY-MM-DD` and a month is `YYYY-MM`, both real ones.
- A time in an answer is in UTC in the form `2026-03-01T09:30:00Z`.

### Accounts

- `PUT /accounts/CODE` with `{"name", "currency", "timezone"}` creates an account and returns 201 and `{"code", "name", "currency", "timezone"}`. CODE has 2 to 20 characters, each a lower case ASCII letter, a digit or `-`. The name has 1 to 100 characters after it is trimmed. The time zone is a name from the IANA database, such as `Europe/Berlin`.
- For an account that exists it returns 200 and the account with the new values. The currency and the time zone cannot change once the account has an entry: that is a 409. The name always can.
- `GET /accounts/CODE` returns 200 and the account. `GET /accounts` returns 200 and `{"accounts"}`, all of them in the order of their code.
- Every account has its own calendar: the date of an entry is the date in the account's time zone at the time of the entry.

### Exchange rates

- `PUT /rates` with `{"date", "from", "to", "rate"}` sets how many units of `to` one unit of `from` is worth, and returns 200 and the same four fields. `rate` is text with a number above zero, at most 6 digits before the point and at most 8 after it. `from` and `to` are two different currencies. Setting the same date and pair again replaces the rate.
- The rate for a date is the one with the latest date that is not after it, for exactly this pair and direction. A rate is never turned around or combined from others.
- A new or changed rate does not change entries that were already imported.

### Importing entries

- `POST /imports?source=NAME` takes a CSV file in UTF-8 with the header `ref,account,time,amount,currency,description` and returns 200 and `{"added", "duplicates"}`, two numbers. NAME follows the rules for an account's CODE. Values may be quoted in the usual CSV way, and lines may end with `\n` or `\r\n`.
- `ref` has 1 to 50 characters, and is the bank's own number of the entry. `account` is the code of an account. `description` has at most 200 characters and may be empty. All values are trimmed.
- `amount` is an amount in `currency`. A positive one is money that comes in, a negative one is money that goes out, and zero is an error.
- When `currency` is not the account's own, the amount is multiplied by the rate from `currency` to the account's currency for the date of the entry, and rounded once. A missing rate is an error in the row, and so is a result of zero.
- `time` is `YYYY-MM-DDTHH:MM:SS`, followed by nothing, by `Z`, or by an offset such as `+02:00`. The hour is from 00 to 23. Without anything after it, it is the local time of the account.
- A local time that does not exist, because the clock was put forward, is an error. A local time that occurs twice, because the clock was put back, means the first of the two.
- An entry is known by its source and its `ref` together. The same `ref` from another source is another entry.
- A row whose source and `ref` are known already, from an earlier import or from a row above it, is a duplicate when it means the same: the same account, the same moment, the same amount as a number, the same currency and the same description. It is counted and otherwise ignored, so sending a file again adds nothing. This is also true when the rates have changed or are missing since then.
- A row whose source and `ref` are known, but which does not mean the same, is an error.
- When one or more rows are wrong, nothing at all is imported, and the answer is a 400 with `{"error", "rows": [{"line", "problem"}, ...]}`, with one item for each wrong row in the order of the file. `line` is the line on which the row starts, and the header is line 1. `problem` is a sentence. A file with a wrong header is a 400 with an empty `rows`.
- When the same file is sent several times at once, each entry is still added once.

### Entries

- An entry is `{"id", "source", "ref", "account", "time", "date", "amount", "original_amount", "original_currency", "description", "reverses"}`. `id` is a whole number. `amount` is in the account's currency, `original_amount` and `original_currency` are what was imported, and `reverses` is null or the id of the entry that this one reverses.
- `GET /accounts/CODE/entries` returns 200 and `{"entries"}`, the earliest first, and entries of the same moment in the order in which they were added. `from=DATE` and `to=DATE` keep the entries on or after, and on or before, that date in the account's calendar.
- `POST /entries/ID/reverse` with `{"time"}` adds an entry that takes the entry back, and returns 201 and the new entry. `time` has the same form and meaning as in an import, and may not be before the time of the entry: that is a 400.
- The new entry has the source `reversal`, the entry's id as text as its `ref`, the opposite of both amounts, and the same description. Its amount is exactly the opposite, whatever the rates are now.
- An unknown id is a 404. An entry that was reversed already, and an entry that is itself a reversal, cannot be reversed: that is a 409. The source `reversal` is refused in `/imports` with a 400.

### Balances and statements

- `GET /accounts/CODE/balance?date=DATE` returns 200 and `{"account", "date", "currency", "balance"}`. The balance is the sum of all entries up to the end of that date in the account's calendar. `date` is required.
- `GET /accounts/CODE/statement?month=MONTH` returns 200 and `{"account", "month", "currency", "opening", "in", "out", "closing", "entries"}`. `opening` is the balance at the end of the day before the month, `in` is the sum of the positive amounts of the month, `out` is the sum of its negative amounts and so never above zero, `closing` is the balance at the end of the month, and `entries` is the number of entries in the month. `month` is required.
- `GET /accounts/CODE/interest?month=MONTH&percent=P` returns 200 and `{"account", "month", "currency", "percent", "interest"}`. P is the yearly interest in percent, a number from 0 to 100 with at most 4 decimals, and is returned as it was sent.
- The interest is the sum over all days of the month of the balance at the end of the day, times P, divided by 100 and by the number of days in that year, which is 365 or 366. A day with a negative balance counts as zero. It is rounded once, at the very end.
- `GET /totals?date=DATE&currency=CUR` returns 200 and `{"date", "currency", "total", "accounts"}`. `accounts` is a list of `{"account", "balance", "converted"}` for every account in the order of the code: its balance at the end of that date in its own calendar, and that balance in CUR with the rate for that date, rounded. An account already in CUR needs no rate, and a balance of zero needs none either and is zero in CUR. `total` is the sum of the converted balances, after rounding.
- When a rate for `/totals` is missing, the answer is a 409 whose `error` contains the code of the first account that needs it.

## Out of scope

Sign-in, moving money between accounts, and changing or deleting entries.

## Test cases

| ID | Feature | Steps or input | Expected | Kind | How |
|---|---|---|---|---|---|
| TC-01 | Accounts | create an account, then change its name | 201, then 200 with the new name | normal | api |
| TC-02 | Accounts | change the currency of an account with an entry | 409 | error | api |
| TC-03 | Accounts | the time zone `Mars/Base` | 400 | error | api |
| TC-04 | Rates | rates for 1 and 10 March, an entry on 9 March | the rate of 1 March is used | normal | api |
| TC-05 | Rates | only the rate in the other direction exists | the row is an error | error | api |
| TC-06 | Import | a file with 3 good rows | `added` 3, `duplicates` 0 | normal | api |
| TC-07 | Import | the same file again | `added` 0, `duplicates` 3 | edge | api |
| TC-08 | Import | a known `ref` with another amount | 400 with the line, and nothing is imported | error | api |
| TC-09 | Import | 1.25 USD at a rate of 0.1 into an EUR account | 0.12 | edge | api |
| TC-10 | Import | a local time of `2026-03-29T02:30:00` in Berlin | the row is an error | error | api |
| TC-11 | Import | a local time of `2026-10-25T02:30:00` in Berlin | `2026-10-25T00:30:00Z` | edge | api |
| TC-12 | Entries | an entry at 23:30 UTC in a Tokyo account | has the date of the next day | edge | api |
| TC-13 | Entries | `from` and `to` | only the entries between them, both included | normal | api |
| TC-14 | Reversal | reverse an entry after its rate has changed | exactly the opposite amount | normal | api |
| TC-15 | Reversal | reverse the same entry twice | 409 | error | api |
| TC-16 | Statement | a month with entries before, in and after it | right `opening`, `in`, `out` and `closing` | normal | api |
| TC-17 | Statement | a month without entries | `opening` equals `closing` | edge | api |
| TC-18 | Interest | 1000.00 for all of March 2026 at 3.65 percent | 3.10 | normal | api |
| TC-19 | Interest | a balance below zero for half of the month | those days count as zero | edge | api |
| TC-20 | Totals | accounts in two currencies | each is rounded, then added up | normal | api |
| TC-21 | Totals | a missing rate | 409 with the code of the account | error | api |
| TC-22 | Restart | restart the service after an import and send the file again | only duplicates | edge | api |
