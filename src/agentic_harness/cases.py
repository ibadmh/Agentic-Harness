"""The test cases a design must list, and the rules for spreading them over tasks."""

from __future__ import annotations

import re
from typing import Any

from .state import Case, Task

KINDS = ("normal", "edge", "error")
HOWS = ("unit", "api", "browser")

TEMPLATE = """\
# Design: name of the project

## Goal

What should exist at the end, for whom, and why.

## Features

What each feature does, with exact names, limits and messages where they matter.

## Out of scope

What should not be built or changed.

## Test cases

Each row is one thing that must be true at the end. Kind: normal, edge or error.
How: unit, api or browser (browser needs the `[app]` settings in harness.toml).

| ID | Feature | Steps or input | Expected | Kind | How |
|---|---|---|---|---|---|
| TC-01 | Sign in | correct password | a session that lasts 7 days | normal | unit |
| TC-02 | Sign in | wrong password 5 times | locked for 15 minutes | edge | api |
| TC-03 | Sign in | empty password | refused with status 400 | error | api |
"""

# Every spelling of a column that is accepted, after lower case and without punctuation.
COLUMNS = {
    "id": "id", "case id": "id", "test id": "id", "test case id": "id",
    "feature": "feature",
    "steps or input": "steps", "steps input": "steps", "steps": "steps", "input": "steps",
    "expected": "expected", "expected result": "expected", "expected outcome": "expected",
    "kind": "kind",
    "how": "how",
}  # fmt: skip
NAMES = {"id": "ID", "feature": "Feature", "steps": "Steps or input", "expected": "Expected",
         "kind": "Kind", "how": "How"}  # fmt: skip


class CaseError(ValueError):
    pass


def key(ident: str) -> str:
    """TC-01, tc_01 and TC01 are one id, because a test's name cannot contain a dash."""
    return re.sub(r"[-_]", "", ident).lower()


def parse_cases(design: str) -> list[Case]:
    """Read the test case table of a design. Raises CaseError with a message for the person."""
    problems: list[str] = []
    cases: list[Case] = []
    tables = _tables(design, problems)
    for header, rows in tables:
        cases += _read_rows(header, rows, problems)
    if not tables:
        problems.append('there is no test case table under a heading that contains "Test cases"')
    elif not cases and not problems:
        problems.append("the test case table has no rows")
    alike: dict[str, list[str]] = {}
    for c in cases:
        problems += case_problems(c)
        alike.setdefault(key(c.id), []).append(c.id)
    for ids in alike.values():
        if len(ids) > 1 and ids[0]:
            problems.append(
                f"{' and '.join(ids)}: every case needs an id of its own"
                + ("" if len(set(ids)) == 1 else ", and these look the same in a test's name")
            )
    if problems:
        listed = "\n".join(f"- {p}" for p in problems)
        raise CaseError(f"The design's test cases need work:\n{listed}\n\nTemplate:\n\n{TEMPLATE}")
    return cases


def _tables(design: str, problems: list[str]) -> list[tuple[list[str], list[str]]]:
    """Every case table, as its header's cells and its lines. Code blocks are skipped."""
    tables: list[tuple[list[str], list[str]]] = []
    level = 0  # of the "Test cases" heading we are under, or 0
    fence = ""
    rows: list[str] | None = None
    # A file saved on Windows may start with a byte order mark, and several files are joined.
    for line in re.split(r"\r\n?|\n", design.replace("\ufeff", "")):
        mark = re.match(r"\s*(`{3,}(?!.*`)|~{3,})", line)
        if fence:
            if mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            continue
        heading = re.match(r" {0,3}(#{1,6})(?:\s+(.*))?$", line)
        if mark or heading or not line.strip():
            rows = None
        if mark:
            fence = mark[1]
        elif heading:
            depth = len(heading[1])
            if re.search(r"test[\s-]*cases?\b", heading[2] or "", re.IGNORECASE):
                level = min(level, depth) if level else depth
            elif depth <= level:
                level = 0
        elif rows is not None:
            rows.append(line)
        elif level and "|" in line:
            header = [_column(cell) for cell in _split(line)]
            # A legend for `Kind` is not a case table. Anything with ids is, so that a table with
            # other wrong names is refused rather than dropped in silence.
            if "id" in header or sum(bool(name) for name in header) >= 2:
                rows = []
                tables.append((header, rows))
    if fence:
        problems.append("a code block is never closed, so everything after it would be ignored")
    return tables


def _split(line: str) -> list[str]:
    """The cells of a table row. A pipe inside a cell is written as \\|."""
    text = re.sub(r"^\|", "", line.strip())
    text = re.sub(r"(?<!\\)\|$", "", text)
    return [cell.replace("\\|", "|").strip() for cell in re.split(r"(?<!\\)\|", text)]


def _column(cell: str) -> str:
    """The field a header cell stands for, or nothing."""
    words = re.sub(r"\(.*?\)", " ", cell.lower())
    return COLUMNS.get(" ".join(re.findall(r"[a-z]+", words)), "")


def _read_rows(header: list[str], rows: list[str], problems: list[str]) -> list[Case]:
    missing = [name for field, name in NAMES.items() if field not in header]
    twice = [name for field, name in NAMES.items() if header.count(field) > 1]
    if missing:
        problems.append(f"a test case table has no column {', '.join(missing)}")
    if twice:
        problems.append(f"a test case table has more than one column {', '.join(twice)}")
    if missing or twice:
        return []  # every row would only repeat the same problem
    cases = []
    for line in rows:
        cells = _split(line)
        while len(cells) > len(header) and not cells[-1]:
            cells.pop()
        if not any(cells) or all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        if len(cells) > len(header):
            problems.append(f"{cells[0]}: more cells than columns; write a | in a cell as \\|")
            continue
        found = dict(zip(header, [*cells, *[""] * len(header)], strict=False))
        plain = {f: found[f].strip("*` ") for f in ("id", "kind", "how")}
        case = Case(plain["id"], found["feature"], found["steps"], found["expected"],
                    plain["kind"].lower(), plain["how"].lower())  # fmt: skip
        if not case.id:
            problems.append(f"a row has no id: {line.strip()[:80]}")
        cases.append(case)
    return cases


def case_problems(c: Case) -> list[str]:
    """What is wrong with one case on its own, whoever wrote it."""
    found = []
    if c.id and not (
        re.fullmatch(r"[A-Za-z0-9_-]{1,32}", c.id)
        and re.search(r"[A-Za-z]", c.id)
        and re.search(r"[0-9]", c.id)
    ):
        # A bare number or word would turn up in a test file by chance.
        found.append(f"{c.id!r} is not an id such as TC-01 (letters and digits, - and _)")
    name = c.id or "the case without an id"
    if c.kind not in KINDS:
        found.append(f"{name}: kind is {c.kind!r}, but must be {', '.join(KINDS)}")
    if c.how not in HOWS:
        found.append(f"{name}: how is {c.how!r}, but must be {', '.join(HOWS)}")
    if not c.expected.strip(" -–—.?"):
        found.append(f"{name}: the expected result is empty")
    return found


def fill_in(named: list[list[Any]], cases: list[Case]) -> list[list[Case]]:
    """Turn what the planner listed for each task into cases.

    An entry is the id of a case, or a new case in full. The design's own words always win, so
    the planner cannot reword a case that the person wrote.
    """
    known = {key(c.id): c for c in cases}
    for entry in [x for entries in named for x in entries if isinstance(x, dict)]:
        known.setdefault(key(entry["id"]), Case(**{**entry, "source": "planner"}))
    filled = []
    for entries in named:
        task: list[Case] = []
        for entry in entries:
            full = isinstance(entry, dict)
            ident = entry["id"] if full else entry
            case = known.get(key(ident), Case(ident))
            # A new case written out twice stays twice, so that check_cases sees it.
            if case not in task or (full and case.source == "planner"):
                task.append(case)
        filled.append(task)
    return filled


def check_cases(tasks: list[Task], cases: list[Case]) -> str:
    """What is wrong with how a plan spreads the cases, for the planner. Empty when it is fine."""
    problems = []
    design = {key(c.id) for c in cases}
    used: dict[str, list[str]] = {}
    added: dict[str, Case] = {}
    for t in tasks:
        kinds = set()
        for c in t.cases:
            used.setdefault(key(c.id), []).append(t.id)
            if key(c.id) in design or c.source == "planner":
                kinds.add(c.kind)
            if key(c.id) in design:
                continue
            if c.source == "planner":
                added.setdefault(key(c.id), c)
            else:
                problems.append(f"{t.id} names {c.id!r}, which is not a case of the design")
        if "normal" not in kinds:
            problems.append(f"{t.id} has no normal case")
        if not kinds & {"edge", "error"}:
            problems.append(f"{t.id} has no edge or error case")
    for ident, c in added.items():
        problems += case_problems(c) if c.id else ["an added case has no id"]
        if len(used[ident]) > 1:
            problems.append(f"the added case {c.id} is used {len(used[ident])} times "
                            f"({', '.join(used[ident])}); give each its own id")  # fmt: skip
    left = [c.id for c in cases if key(c.id) not in used]
    if left:
        problems.append(f"no task has these cases of the design: {', '.join(left)}")
    return "\n".join(problems)


def missing_ids(task: Task, tests: dict[str, str]) -> list[str]:
    """The ids of this task's cases that its test files (path -> text) never mention."""
    if not task.cases:
        return []
    # The longest id first, so that a test for TC-1-2 does not also count for TC-1.
    parts = [re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", c.id) for c in task.cases]
    names = sorted(("[-_]?".join(p) for p in parts), key=len, reverse=True)
    mention = re.compile(rf"(?<![A-Za-z0-9])(?:{'|'.join(names)})(?![A-Za-z0-9])", re.IGNORECASE)
    found = set()
    for text in tests.values():
        # testTC01Locks: a capital letter starts a new word there.
        words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=\d)(?=[A-Z][a-z])", "_", text)
        found |= {key(m[0]) for m in mention.finditer(f"{text}\n{words}")}
    return [c.id for c in task.cases if key(c.id) not in found]
