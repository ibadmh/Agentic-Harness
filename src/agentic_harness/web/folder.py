"""One folder of a run, and what its events and logs say about sessions, checks and cases."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING

from ..cases import missing_ids
from ..state import DONE, NEEDS_HUMAN, RUNNING, Case, Task
from . import reading
from .reading import Entry, items, number, table, when

if TYPE_CHECKING:
    from .summary import Runs

ACTIVE = {"planning", "approved"}
# After one of these, the session before it is over. Runs from 0.1 have no `session` event.
SESSION_OVER = {
    "session", "plan_usage", "waiting", "usage_limit", "usage_pause", "paused", "finished", "done",
    "attempt_failed", "needs_human", "reviewed", "review_unfinished", "planned", "plan_rejected",
    "tests_disputed", "recovered", "task", "setup", "standby",
}  # fmt: skip
FAIL_LINE = re.compile(r"\b(FAILED|FAIL|ERROR|not ok)\b|[✗✘✖×]")
PASS_LINE = re.compile(r"\b(PASSED|PASS)\b|[✓✔]")


class Folder:
    """One run folder: the run a person started, or the child that builds one of its tasks."""

    def __init__(self, runs: Runs, base: tuple[str, ...]):
        self.runs, self.base = runs, base
        self.child = base[2] if len(base) > 1 else ""
        self.names = reading.listing(runs.folder, *base)
        self.logs = reading.listing(runs.folder, *base, "logs")
        self.packets = reading.listing(runs.folder, *base, "packets")
        self.state = runs.json(*base, "run.json")
        self.events = runs.lines(*base, "events.jsonl")
        self.active = self.state.get("status") in ACTIVE
        self.tasks = [table(t) for t in items(self.state.get("tasks"))]
        self.sessions = list(self._sessions())

    def stop(self) -> None:
        self.active = False
        for s in self.sessions:
            s["running"] = False

    def task(self, ident: str) -> Entry:
        return next((t for t in self.tasks if t.get("id") == ident), {})

    def task_of(self, label: str) -> str:
        """`a-1-builder` can be attempt 1 of task `a`, or belong to a task called `a-1`."""
        ids = [str(t.get("id")) for t in self.tasks]
        if (m := re.match(r"(.+)-(?:\d+-[a-z]+|tests-\d+)", label)) and m[1] in ids:
            return m[1]
        return max((i for i in ids if label.startswith(f"{i}-")), key=len, default="")

    def _sessions(self) -> Iterator[Entry]:
        found: dict[str, Entry] = {}
        now: Entry | None = None
        for e in self.events:
            kind, at = str(e.get("event")), when(e.get("at"))
            if now and kind in SESSION_OVER | {"ask"}:
                now["running"], now["end"] = False, at
                now = None
            if kind == "ask":
                label = str(e.get("packet"))
                tries = found.pop(label, {}).get("tries", 0) + 1  # it wrote over that transcript
                now = found[label] = {"label": label, "role": e.get("role"), "start": at,
                                      "end": 0, "running": True, "tries": tries}  # fmt: skip
            elif kind == "session":
                label = str(e.get("label"))
                s = found.setdefault(label, {"label": label, "running": False, "tries": 1,
                                             "start": at - number(e.get("seconds"))})  # fmt: skip
                s |= {k: v for k, v in e.items() if k not in {"at", "event", "label"}}
                s["end"] = at
        for s in found.values():
            label = s["label"]
            attempt = re.search(r"-(\d+)-(?:builder|escalation)", label)
            yield {
                **s, "child": self.child, "running": s["running"] and self.active,
                "task": s.get("task") or self.task_of(label) or self.child,
                "attempt": int(attempt[1]) if attempt else 0,
                "log": f"{label}.json" in self.logs, "packet": f"{label}.md" in self.packets,
            }  # fmt: skip

    def checks(self) -> list[Entry]:
        """Every check's log, with what is known about its result. An old run does not say."""
        history = {str(h.get("label")): h for t in self.tasks
                   for h in map(table, items(t.get("history")))}  # fmt: skip
        known = {s["label"] for s in self.sessions} | set(history)
        # A merge check has no session, and a check that is run again is not the attempt's own.
        known |= {f"{x}-recheck" for x in history}
        known |= {m[0] for n in self.logs if (m := re.match(r".+-merge-\d+(?=-)", n))}
        labels = sorted(known, key=len, reverse=True)
        off = items(self.state.get("baseline_failing"))
        running = any(s["running"] for s in self.sessions)
        builds = [s for s in self.sessions if s.get("role") in {"builder", "escalation"}]
        latest = {s["task"]: s["label"] for s in builds}
        found = []
        for name, info in self.logs.items():
            if not name.endswith(".log"):
                continue
            stem = name.removesuffix(".log")
            label = next((x for x in labels if stem.startswith(f"{x}-")), "")
            check = stem.removeprefix(f"{label}-")
            if not label and stem.startswith("baseline-"):
                label, check = "baseline", stem.removeprefix("baseline-")
            task = self.task_of(f"{label or stem}-") if label != "baseline" else ""
            status = self.task(task).get("status")
            if label == "baseline":
                result = "failed" if check in off else "passed"
            elif "-tests-" in f"-{label}":
                result = "proof"  # the new tests, before there is any code for them
            elif label in history:
                failed = [str(c) for c in items(history[label].get("checks"))]
                result = "failed" if check in failed else "off" if check in off else "passed"
            elif label and latest.get(task) == label and status == DONE:
                result = "off" if check in off else "passed"
            elif self.active and not running and label and latest.get(task) == label:
                result = "running"
            else:
                result = ""
            err = self.logs.get(f"{name}.err")
            found.append({"child": self.child, "label": label, "check": check, "name": name,
                          "task": task or self.child, "size": info.st_size, "at": info.st_mtime,
                          "err": err.st_size if err else 0, "result": result})  # fmt: skip
        return sorted(found, key=lambda c: c["at"])

    def doing(self) -> Entry | None:
        """What an active run does between sessions, which is mostly running checks."""
        if not self.active or any(s["running"] for s in self.sessions) or not self.events:
            return None
        last = self.events[-1]
        logs = {n: i.st_mtime for n, i in self.logs.items() if n.endswith(".log")}
        newest = max(logs, key=lambda n: logs[n], default="")
        at = when(last.get("at"))
        task = next((str(t.get("id")) for t in self.tasks if t.get("status") == RUNNING), "")
        return {"child": self.child, "task": task or self.child, "event": last, "since": at,
                "log": newest if logs.get(newest, 0) >= at - 2 else ""}  # fmt: skip

    def case_results(self, task: Entry) -> list[Entry]:
        """A finished task proved its cases. Before that, its test logs may name some of them."""
        cases = [{**table(c), "id": str(table(c).get("id"))} for c in items(task.get("cases"))]
        history = [h for h in map(table, items(task.get("history"))) if h.get("role") != "merge"]
        if task.get("status") in {DONE, "merging"} or not cases:
            return [{**c, "result": "passed"} for c in cases]
        failed: set[str] = set()
        passed: set[str] = set()
        if history or task.get("status") == NEEDS_HUMAN:
            label = str(history[-1].get("label")) if history else ""
            for name in self.logs:
                if label and re.fullmatch(rf"{re.escape(label)}-accept\d+\.log", name):
                    text = self.runs.read(lambda f: reading.text_part(f)["text"], "",
                                           *self.base, "logs", name, keep="text")  # fmt: skip
                    lines = text.splitlines()
                    failed |= named(cases, [x for x in lines if FAIL_LINE.search(x)])
                    passed |= named(cases, [x for x in lines if PASS_LINE.search(x)])
        return [{**c, "result": "failed" if c["id"] in failed
                 else "passed" if c["id"] in passed else ""} for c in cases]  # fmt: skip


def named(cases: list[Entry], lines: list[str]) -> set[str]:
    """The ids of the cases that these lines of a test log name."""
    ids = [c["id"] for c in cases if re.search(r"[A-Za-z0-9]", c["id"])]
    if not ids or not lines:
        return set()
    task = Task(id="", title="", description="", cases=[Case(id=i) for i in ids])
    return set(ids) - set(missing_ids(task, {"log": "\n".join(lines)}))
