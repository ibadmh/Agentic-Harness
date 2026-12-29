# Tally: a shared expense tool

## Goal

A small Python library and command line tool for friends who share costs. It records who paid what for whom, and works out who should pay whom so that everyone is even.

Python 3.12 or newer, standard library only. The code is one package, `tally/`, at the top of the repo. The tool runs from there as `python -m tally COMMAND FILE ...`.

## Features

### Amounts

- An amount is written as ASCII digits, optionally followed by a point and one or two more digits: `12`, `12.5` and `12.50` are fine.
- An amount must be more than zero and at most `1000000.00`. Anything else is an error, including `-5`, `+5`, `1,50`, `.5`, `5.`, `1e3`, `12.345` and an amount with spaces in it.
- Amounts are kept as whole cents and never as floating point numbers.
- An amount is always shown with two decimals, no thousands separator and no currency sign, such as `1250.00`. A negative one starts with `-`, such as `-4.17`.

### Names

- A name is trimmed of spaces at both ends. After that it has 1 to 30 characters and no comma, colon or line break.
- Upper and lower case differ: `ana` and `Ana` are two people.

### Splitting

- An expense is shared by one or more people, each with a weight, which is a whole number from 1 to 100. The weight is 1 unless something else is given.
- Each person's share is the amount times their weight divided by the sum of the weights, rounded down to a whole cent.
- The cents that are left over go to the people in the order in which they were given, one cent each.
- The payer does not have to be one of the people who share the expense.

### The file

- All expenses are in one JSON file, whose path is the FILE argument. The layout of the JSON is free.
- `add` and `import` create the file when it does not exist. Every other command treats a missing file as one without expenses, and does not create it.
- A file that is not valid, for example because it is empty or was cut off, is an error for every command.
- A command that fails leaves the file exactly as it was, byte for byte.
- When several commands change the same file at the same time, no change is lost.
- Each expense gets a number. The first is 1, and each new one is one more than the highest number that was ever used in this file, so the number of a removed expense is not used again.

### Commands

`add FILE --payer NAME --amount AMOUNT --for PEOPLE [--note TEXT] [--date YYYY-MM-DD]`

- PEOPLE is a list of names separated by commas. A name can have a weight after a colon, such as `Ana,Ben:2,Cy`.
- The same person twice in PEOPLE is an error.
- The date must be a real calendar date in the form `YYYY-MM-DD`. Without `--date` it is today's date.
- A note is trimmed of spaces at both ends. A note with a line break or with more than 200 characters is an error.
- It prints `added N`, where N is the number of the new expense.

`remove FILE N`

- It removes the expense with number N and prints `removed N`. An unknown number is an error.

`list FILE [--person NAME] [--from YYYY-MM-DD] [--to YYYY-MM-DD]`

- It prints one line per expense, ordered by date and then by number: `N DATE PAYER AMOUNT for PEOPLE`, such as `3 2026-03-01 Ana 12.50 for Ana,Ben:2,Cy`.
- PEOPLE is shown in the order in which it was given, and a weight of 1 is left out.
- An expense with a note has ` - ` and the note at the end of its line, such as `4 2026-03-02 Ben 8.00 for Ana - Taxi home`.
- `--person` keeps the expenses that this person paid or shares. `--from` and `--to` keep the expenses on or after, and on or before, that date. All the conditions given must be true.
- When no expense is left it prints `no expenses`.

`balance FILE`

- It prints one line per person who occurs in any expense, sorted by name in the order of Unicode code points: `NAME AMOUNT`, such as `Ben -4.17`.
- A balance is everything the person paid minus all of their shares, so a positive balance means that the others owe them money. The balances always add up to zero.
- A person whose balance is zero is still shown, with `0.00`.
- Without expenses it prints `no expenses`.

`settle FILE`

- It prints the payments that bring every balance to zero, one per line, in the order in which they are found: `FROM pays TO AMOUNT`, such as `Ben pays Ana 4.17`.
- The payments are found by repeating one step until every balance is zero: the person who owes the most pays the person who is owed the most, and the amount is the smaller of what the one owes and the other is owed.
- When two people owe the same or are owed the same, the one whose name comes first in the order of Unicode code points is taken.
- When every balance is zero it prints `nothing to settle`.

`export FILE --csv OUT`

- It writes every expense to the CSV file OUT, in the order of `list`, and prints `exported N`, where N is the number of expenses.
- The CSV file is UTF-8 and starts with the header `date,payer,amount,for,note`. The `for` column looks like PEOPLE in `list`. A value with a comma, a quote or a space at its start is quoted in the usual CSV way.

`import FILE --csv IN`

- It adds every row of a CSV file of that form, in the order of the rows, and prints `imported N`, where N is the number of rows. The new expenses get new numbers.
- Every value follows the same rules as in `add`, but the date must be present. The `note` may be empty.
- When any row is wrong, nothing is imported, and the error message contains `line L`, where L is the line of the CSV file on which the first wrong row starts. The header is line 1.
- A CSV file with a different header is an error.

### Errors

- Every error ends the command with exit code 2, prints one single line to standard error that starts with `error: `, and prints nothing to standard output. This is also true for an unknown command and for a missing or unknown option.
- A command that succeeds ends with exit code 0 and prints nothing to standard error.

### The library

`from tally import parse_amount, format_amount, split, settle, TallyError` works.

- `parse_amount(text)` returns an amount as whole cents, by the rules under "Amounts". `format_amount(cents)` returns it as text and also accepts zero and negative numbers.
- `split(cents, people)` takes whole cents and a list of `(name, weight)` pairs, and returns a dictionary from name to share, by the rules under "Splitting".
- `settle(balances)` takes a dictionary from name to cents and returns a list of `(from, to, cents)` tuples, by the rules of the `settle` command. It does not change the dictionary it is given.
- `TallyError` is a subclass of `ValueError`. All of these functions raise it for bad input: `split` for no people, a repeated name or a weight that is not allowed, and `settle` for balances that do not add up to zero.

## Out of scope

Several currencies, accounts, and a graphical interface.

## Test cases

| ID | Feature | Steps or input | Expected | Kind | How |
|---|---|---|---|---|---|
| TC-01 | Amounts | `parse_amount("12.5")`, then `format_amount(1250)` | 1250 and `12.50` | normal | unit |
| TC-02 | Amounts | `parse_amount` of `1,50`, `-5`, `12.345` and `0` | each raises `TallyError` | error | unit |
| TC-03 | Splitting | 10.00 for Ana, Ben and Cy | 3.34, 3.33 and 3.33 | normal | unit |
| TC-04 | Splitting | 1.00 for Ana:1 and Ben:2 | 0.34 and 0.66 | edge | unit |
| TC-05 | Splitting | the same name twice | raises `TallyError` | error | unit |
| TC-06 | Adding | add an expense to a file that does not exist | prints `added 1` and creates the file | normal | unit |
| TC-07 | Adding | add with the amount `abc` to a file with one expense | exit code 2, one `error: ` line, file unchanged | error | unit |
| TC-08 | Adding | 10 `add` commands at the same time | 10 expenses with the numbers 1 to 10 | edge | unit |
| TC-09 | Removing | remove number 2 of 2, then add another | the new one gets number 3 | edge | unit |
| TC-10 | Removing | remove an expense | prints `removed 1`, and `list` no longer shows it | normal | unit |
| TC-11 | Listing | two expenses, the later date added first | sorted by date, in the documented form | normal | unit |
| TC-12 | Listing | `--person` with a name that never occurs | prints `no expenses` | edge | unit |
| TC-13 | Balances | Ana pays 12.50 for Ana, Ben and Cy | `Ana 8.33`, `Ben -4.17`, `Cy -4.16` | normal | unit |
| TC-14 | Balances | a damaged file | exit code 2 and one `error: ` line | error | unit |
| TC-15 | Settling | the balances of TC-13 | `Ben pays Ana 4.17`, then `Cy pays Ana 4.16` | normal | unit |
| TC-16 | Settling | two people who owe the same amount | the name that comes first pays first | edge | unit |
| TC-17 | CSV | export, then import into a new file | `list` shows the same expenses | normal | unit |
| TC-18 | CSV | import a file whose third line has a wrong date | the message has `line 3`, and nothing is imported | error | unit |
