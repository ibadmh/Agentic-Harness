"""The review: a strong model reads the branch, and its blocking findings become tasks.

The reviewer only answers. Code decides which findings count, gives them ids that never repeat,
and keeps each one until its fix is done and a later review agrees.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from fnmatch import fnmatch
from itertools import count
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from .claude import Answer
from .context import packet, rules, template
from .gate import Verdict, clip
from .repo import git
from .sessions import STR, ask, object_schema
from .state import DONE, QUEUED, Case, Finding, RunState, Task, write_atomic

if TYPE_CHECKING:
    from .engine import Engine

REVIEW_SCHEMA = object_schema(
    summary=STR,
    earlier={
        "type": "array",
        "items": object_schema(
            id=STR, status={"type": "string", "enum": ["resolved", "still_there"]}, how=STR
        ),
    },
    findings={
        "type": "array",
        "items": object_schema(
            title=STR,
            severity={"type": "string", "enum": ["blocking", "minor"]},
            file=STR,
            problem=STR,
            evidence=STR,
            how_to_test=STR,
        ),
    },
)

LAST = (
    "This is the last review of the run and the diff is the whole branch. Look hardest at how the "
    "parts work together."
)
MILESTONE = (
    "The run is still going and the diff is only what changed since the last review. Do not "
    "report what an unfinished task will still add."
)
UNFINISHED = "The review did not finish"
TESTS_FAIL = "Tests of finished tasks fail"  # starts the title of every finding made by code
BIG_DIFF = 2000  # lines; more than a session reads in one go
STAT_CHARS = 8000
GENERATED = ("*.lock", "*-lock.*", "*.min.*", "*.snap")


def due(e: Engine) -> bool:
    """Whether enough tasks were finished since the last review to look at them now."""
    state = e.run.state
    if state.parent or e.cfg.review_every < 1:
        return False
    since = state.reviewed_commit or state.base
    new = set(git(f"--git-dir={e.repo.git_dir}", "rev-list", f"{since}..HEAD").split())
    return sum(t.status == DONE and t.commit in new for t in state.tasks) >= e.cfg.review_every


def review(e: Engine, milestone: bool = False) -> bool:
    """Review the whole branch, or at a milestone what is new. True when it added tasks."""
    state = e.run.state
    done = [t for t in state.tasks if t.status == DONE]
    if not done or (state.reviewed and not milestone):
        return False
    head, n, ids = e.repo.head(), next_number(e), new_ids(state)
    if state.review_round == 0:  # approved, perhaps again: every problem gets its rounds back
        for f in state.findings:
            f.round = 0
    state.review_round += 1
    take_over_old_findings(state, ids)
    still = rerun_tests(e, done, f"review-{n}", ids)
    commits = {t.id: t.commit for t in done}
    for f in state.findings:
        f.commit = commits.get(f.task, f.commit)
    state.open_findings = open_texts(state)
    e.run.save()

    answer = ask_reviewer(e, n, milestone)
    if answer.data is not None:
        still |= take_answer(e, answer.data, ids)
        write_atomic(e.run.dir / f"review-{n}.json", json.dumps(answer.data, indent=2))
        found = answer.data["findings"]
        blocking = sum(f["severity"] == "blocking" for f in found)
        e.run.event("reviewed", milestone=milestone, blocking=blocking, all=len(found))
    added = add_fixes(e, still, ids)
    state.open_findings = open_texts(state)
    if answer.data is None:
        reason = answer.problem[:300]
        state.open_findings.append(f"{UNFINISHED}: {reason}")
        e.run.event("review_unfinished", milestone=milestone, reason=reason)
    # A milestone that did not finish is not tried again after every task: the last review reads
    # the whole branch anyway.
    if answer.data is not None or milestone:
        state.reviewed_commit = head
    state.reviewed = answer.data is not None and not milestone and not added
    e.run.save()
    return added


def next_number(e: Engine) -> int:
    """Counted from the files, so that no review overwrites the record of an earlier one."""
    names = [p.name for d in (e.run.dir, e.run.dir / "packets") for p in d.glob("review-*")]
    return max((int(m[1]) for x in names if (m := re.match(r"review-(\d+)", x))), default=0) + 1


def new_ids(state: RunState) -> Iterator[str]:
    """R1-01, R1-02... and R2-01 in the next review. Never one that was used before."""
    # A fix's case has its finding's id, so the design's case ids count as used too.
    used = [t.id for t in state.tasks] + [c.id for c in state.cases]
    used += [i for f in state.findings for i in (f.id, f.task)]
    n = max((int(m[1]) for i in used if (m := re.match(r"R(\d+)[-_]", i, re.I))), default=0) + 1
    return (f"R{n}-{i:02d}" for i in count(1))


def text_of(f: Finding) -> str:
    return f"{f.title} ({f.file})" if f.file else f.title


def open_texts(state: RunState) -> list[str]:
    return [text_of(f) for f in state.findings if f.status == "open"]


def take_over_old_findings(state: RunState, ids: Iterator[str]) -> None:
    """Runs from 0.1 kept only the text of an open finding."""
    known = {text_of(f) for f in state.findings}
    for text in state.open_findings:
        if text in known or text.startswith(UNFINISHED):
            continue
        m = re.fullmatch(r"(.*) \(([^()]*)\)", text, re.DOTALL)
        title, file = (m[1], m[2]) if m else (text, "")
        state.findings.append(Finding(next(ids), title, file, problem=title))


def same_finding(state: RunState, title: str, file: str) -> Finding | None:
    key = (title.casefold(), file)
    return next((f for f in state.findings if (f.title.casefold(), f.file) == key), None)


def rerun_tests(e: Engine, done: list[Task], label: str, ids: Iterator[str]) -> set[str]:
    """Run finished tasks' tests again. Returns the ids of the findings that failures stand for."""
    still: set[str] = set()
    for failure in e.gate.finished_tests(done, label).failures:
        problem = Verdict([failure]).report(3000)
        title = f"{TESTS_FAIL} ({failure.name})"
        f = same_finding(e.run.state, title, "")
        if f is None:
            f = Finding(next(ids), title)
            e.run.state.findings.append(f)
        f.problem = f"{f.problem}\n\n{problem}" if f.id in still else problem
        f.how_to_test = f"`{clip(failure.command, 1000)}` passes again."
        if f.status != "dismissed":
            still.add(f.id)
    for f in e.run.state.findings:
        if f.title.startswith(TESTS_FAIL) and f.id not in still:
            settle(e, f)
    return still


def settle(e: Engine, f: Finding) -> None:
    """Something confirmed that the problem is gone. It counts once the fix itself is done too."""
    unfinished = {t.id for t in e.run.state.tasks if t.status != DONE}
    if f.status == "open" and f.task not in unfinished:
        f.status = "fixed"
        e.run.event("finding_fixed", id=f.id)


def ask_reviewer(e: Engine, n: int, milestone: bool) -> Answer:
    """One review session, and a second one when the first gives no answer."""
    state, shared = e.run.state, e.run.dir / "shared"
    base = (state.reviewed_commit if milestone else "") or state.base
    diff, stat = e.repo.diff(base), e.repo.diff(base, stat=True)
    # Every session can read shared/, and only the harness writes there.
    write_atomic(shared / "branch.diff", diff)
    write_atomic(shared / "branch.stat", stat)
    if len(stat) > STAT_CHARS:
        stat = f"[the start is cut; the full list is in /shared/branch.stat]\n{stat[-STAT_CHARS:]}"
    unfinished = [
        {"id": t.id, "title": t.title, "status": t.status} for t in state.tasks if t.status != DONE
    ]
    notes = [
        f"- {t.id} {t.title}: {t.note[:500]}" for t in state.tasks if t.status == DONE and t.note
    ]
    tests = [f for f in state.findings if f.title.startswith(TESTS_FAIL) and f.status == "open"]
    prompt = packet(
        template("review", diff="/shared/branch.diff", scope=MILESTONE if milestone else LAST),
        [
            ("project_rules", rules(e.repo)),
            ("design", e.run.design),
            ("changed_files", stat),
            ("where_to_start", where_to_start(state, diff)),
            ("unfinished_tasks", json.dumps(unfinished, indent=1) if unfinished else ""),
            ("notes_on_finished_tasks", "\n".join(notes)),
            ("earlier_findings", earlier_findings(state)),
            ("failing_tests_already_known", "\n\n".join(f.problem for f in tests)),
        ],
    )
    answer = ask(e, "reviewer", prompt, REVIEW_SCHEMA, f"review-{n}")
    if answer.data is None:
        e.run.event("review_repeated", reason=answer.problem[:200])
        answer = ask(e, "reviewer", prompt, REVIEW_SCHEMA, f"review-{n}-again")
    return answer


def earlier_findings(state: RunState) -> str:
    """What earlier reviews found. Failing tests are left out: running them settles those."""
    tasks = {t.id: t for t in state.tasks}
    entries = []
    for f in state.findings:
        if f.title.startswith(TESTS_FAIL):
            continue
        entry = {"id": f.id, "status": f.status, "title": f.title, "file": f.file,
                 "problem": f.problem, "note": f.note}  # fmt: skip
        if task := tasks.get(f.task):
            entry |= {"fix": f"task {task.id} is {task.status}", "fix_commit": f.commit,
                      "fix_note": task.note[:500]}  # fmt: skip
        entries.append({k: v for k, v in entry.items() if v})
    return json.dumps(entries, indent=1) if entries else ""


def where_to_start(state: RunState, diff: str) -> str:
    """For a diff too long to read in one go: the parts that matter most, and where they are."""
    lines = diff.split("\n")
    if len(lines) <= BIG_DIFF:
        return ""
    starts = [i for i, line in enumerate(lines, 1) if line.startswith("diff --git ")]
    parts = [
        (lines[start - 1].rpartition(" b/")[2], start, end - 1)
        for start, end in zip(starts, [*starts[1:], len(lines)], strict=True)
    ]
    tests = {p for t in state.tasks for p in t.acceptance}
    parts = [p for p in parts if p[0] not in tests and not any(fnmatch(p[0], g) for g in GENERATED)]
    if not parts:
        return ""
    users = Counter(f for t in state.tasks if t.status == DONE for f in set(t.files))
    parts.sort(key=lambda p: (users[p[0]] < 2, p[1] - p[2]))
    return (
        f"The diff has {len(lines)} lines. Read these parts of it first: files that several tasks "
        "share, then the largest changes. Then go through the rest of the list of changed files.\n"
        + "\n".join(f"- {path}: lines {start} to {end}" for path, start, end in parts[:12])
    )


def take_answer(e: Engine, data: dict[str, Any], ids: Iterator[str]) -> set[str]:
    """Save what the reviewer found. Returns the ids of the problems that are there now."""
    state = e.run.state
    asked = {
        f.id: f
        for f in state.findings
        if f.status != "dismissed" and not f.title.startswith(TESTS_FAIL)
    }
    still: set[str] = set()
    resolved: set[str] = set()
    for item in data.get("earlier", []):
        if f := asked.get(item["id"]):
            f.note = item["how"]
            (resolved if item["status"] == "resolved" else still).add(f.id)
    for item in data["findings"]:
        # The reviewer sees the project in /work and likes to add a line number.
        file = re.sub(r":\d+(-\d+)?$", "", item["file"].strip().removeprefix("/work/"))
        evidence = item.get("evidence", "").strip()
        if item["severity"] != "blocking":
            continue
        if not file or evidence.lower().rstrip(".") in {"", "none", "n/a"}:
            item["severity"] = "minor"  # nobody could check it, so it does not cost a task
            continue
        f = same_finding(state, item["title"], file)
        if f is None:
            problem = f"{item['problem']}\n\nHow this was confirmed: {evidence}"
            f = Finding(next(ids), item["title"], file, problem, item["how_to_test"])
            state.findings.append(f)
        elif f.status == "dismissed":
            continue
        else:
            f.note = f"{item['problem']} {evidence}"
        still.add(f.id)
    for ident in resolved - still:
        settle(e, asked[ident])
    return still


def add_fixes(e: Engine, still: set[str], ids: Iterator[str]) -> bool:
    """Make a task for each problem that has rounds left and nobody working on it."""
    state, added = e.run.state, False
    tasks = {t.id: t for t in state.tasks}
    for f in state.findings:
        if f.id not in still:
            continue
        if f.status == "fixed":
            f.status = "open"
            e.run.event("finding_returned", id=f.id)
        current = tasks.get(f.task)
        if (current and current.status != DONE) or f.round >= e.cfg.review_rounds:
            continue
        task = fix_task(e, next(ids) if f.id in tasks else f.id, f)
        if task is None:
            f.note = "No rule in gate.acceptance would run a new test for this."
            continue
        f.round, f.task, f.commit = f.round + 1, task.id, ""
        state.tasks.append(task)
        added = True
    return added


def fix_task(e: Engine, ident: str, f: Finding) -> Task | None:
    """A blocking finding becomes a normal task, with a test that shows the problem first."""
    test = new_test_file(e, ident, f)
    if not test:
        return None
    where = f" in {f.file}" if f.file else ""
    description = f"A review found this problem{where}: {f.problem}"
    if f.task:
        description += f"\n\nTask {f.task} should have fixed it, but it is still there: {f.note}"
    test_idea = f.how_to_test or f"This no longer happens: {f.title}"
    case = Case(
        id=f.id, feature=f.title, steps=test_idea, expected="The problem does not happen.",
        kind="error", source="planner",
    )  # fmt: skip
    return Task(
        id=ident,
        title=f.title,
        description=description,
        files=[f.file] if f.file else [],
        acceptance=[test],
        criteria=[test_idea],
        cases=[case] if e.run.state.cases else [],
        status=QUEUED,
    )


def new_test_file(e: Engine, ident: str, f: Finding) -> str:
    """A new test file that a rule in gate.acceptance runs. Empty when there can be none.

    It goes beside an existing test, named the same way: test_x.py, x_test.go, x.test.ts.
    """
    patterns = [rule.pattern for rule in e.cfg.acceptance]

    def rule(path: str) -> str:
        return next((p for p in patterns if fnmatch(path, p)), "")

    def closeness(path: str) -> tuple[bool, bool, int]:
        suffix, folders = PurePosixPath(f.file).suffix, set(PurePosixPath(f.file).parents)
        shared = len(folders & set(PurePosixPath(path).parents))
        return bool(suffix) and path.endswith(suffix), path in f.how_to_test, shared

    planned = [p for t in e.run.state.tasks for p in t.acceptance]
    word = f"review_{ident[1:].replace('-', '_')}"
    while any(word in path for path in (*planned, *e.repo.files())):
        word += "x"
    # A pattern can hold more than `*`, so what it turns into is only used if it is a plain path.
    filled = [re.sub(r"\*+", word, p) for p in patterns if "*" in p]
    filled = [p for p in filled if re.fullmatch(r"[\w./-]+", p) and rule(p)]
    if known := [p for p in planned if rule(p)]:
        beside = PurePosixPath(max(known, key=closeness))
        stem, _, rest = beside.name.partition(".")
        start = "test_" if stem.startswith("test_") else ""
        end = m[0] if (m := re.search(r"[_-](tests?|spec)$", stem)) else ""
        names = [f"{start}{word}{end}.{rest}", *(PurePosixPath(p).name for p in filled)]
        for path in (str(beside.with_name(name)) for name in names):
            if rule(path) == rule(str(beside)):
                return path
    return filled[0] if filled else ""
