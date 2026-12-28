"""What the page shows of a run, gathered from its folder and those of its children.

Other versions of the harness wrote some of these files, so every field may be missing.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .. import usage
from ..cases import missing_ids
from ..config import ConfigError, parse
from ..state import DONE, NEEDS_HUMAN, RUNNING, Case, Task
from . import reading
from .reading import Entry, items, number, table, when

ACTIVE = {"planning", "approved"}
# After one of these, the session before it is over. Runs from 0.1 have no `session` event.
SESSION_OVER = {
    "session", "plan_usage", "waiting", "usage_limit", "usage_pause", "paused", "finished", "done",
    "attempt_failed", "needs_human", "reviewed", "review_unfinished", "planned", "plan_rejected",
    "tests_disputed", "recovered", "task", "setup", "standby",
}  # fmt: skip
WATCHED = ("run.json", "events.jsonl", "config.toml", "logs", "alerts", "shots", "children")
LOG_BYTES = 4 * 1024 * 1024  # of events and of the local model's log
FAIL_LINE = re.compile(r"\b(FAILED|FAIL|ERROR|not ok)\b|[✗✘✖×]")
PASS_LINE = re.compile(r"\b(PASSED|PASS)\b|[✓✔]")


class Runs:
    """Reads the runs folder. Keeps what it read until the file changes."""

    def __init__(self, home: Path):
        self.home, self.folder = home, home / "runs"
        self.kept: dict[tuple[str, ...], tuple[Any, Any]] = {}

    # -- files -------------------------------------------------------------------------------

    def _read(
        self, make: Callable[[Any], Any], otherwise: Any, *names: str, keep: str = ""
    ) -> Any:
        """`make` of an open file, or what it gave last time if the file is still the same."""
        try:
            with reading.open_file(self.folder, *names) as f:
                info = os.fstat(f.fileno())
                stamp = (info.st_ino, info.st_size, info.st_mtime_ns)
                old = self.kept.get((keep, *names))
                if old and old[0] == stamp:
                    return old[1]
                value = make(f)
        except (OSError, ValueError, ConfigError, RecursionError):
            return otherwise
        if len(self.kept) > 2000:
            self.kept.clear()
        self.kept[(keep, *names)] = (stamp, value)
        return value

    def _json(self, *names: str) -> Entry:
        return table(self._read(lambda f: reading.parse(f.read(LOG_BYTES * 4)), {}, *names))

    def _lines(self, *names: str) -> list[Entry]:
        def make(f: Any) -> list[Entry]:
            _, _, data = reading.lines_before(f, reading.size_of(f), LOG_BYTES)
            return [e for raw in data.splitlines() if (e := reading.parse(raw))]

        return items(self._read(make, [], *names))

    def _bases(self, run: str) -> list[tuple[str, ...]]:
        """The run's folder and those of its children, as names below `runs`."""
        found = reading.listing(self.folder, run, "children")
        kids = [name for name, info in found.items() if stat.S_ISDIR(info.st_mode)]
        return [(run,), *((run, "children", kid) for kid in kids)]

    def base(self, run: str, child: str) -> tuple[str, ...]:
        return (run, "children", child) if child else (run,)

    # -- the list of runs --------------------------------------------------------------------

    def all(self) -> list[Entry]:
        """Newest first: a run's name starts with the time it was made."""
        found = []
        for name, info in reversed(reading.listing(self.folder).items()):
            if not stat.S_ISDIR(info.st_mode):
                continue
            state = self._json(name, "run.json")
            tasks = [table(t) for t in items(state.get("tasks"))]
            found.append({"id": name, "status": state.get("status") or "unreadable",
                          "goal": str(state.get("goal") or "")[:200], "tasks": len(tasks),
                          "done": sum(t.get("status") == DONE for t in tasks)})  # fmt: skip
        return found

    # -- one run -----------------------------------------------------------------------------

    def version(self, run: str) -> str:
        """Changes when a file does that `summary` reads."""
        marks: list[Any] = []
        for base in self._bases(run):
            here = reading.listing(self.folder, *base)
            marks += [(base, n, i.st_ino, i.st_size, i.st_mtime_ns) for n, i in here.items()
                      if n in WATCHED or n.startswith("review-")]  # fmt: skip
            folders = reading.listing(self.folder, *base, "shots")
            marks += [(base, n, i.st_mtime_ns) for n, i in folders.items()]
            for name in ("scout.jsonl", "network.jsonl"):
                marks.append(self._read(reading.size_of, 0, *base, "logs", name, keep="size"))
        return hashlib.sha256(repr(marks).encode()).hexdigest()[:16]

    def summary(self, run: str) -> Entry:
        bases = self._bases(run)
        folders = [Folder(self, base) for base in bases]
        top, kids = folders[0], folders[1:]
        state = top.state
        times = [t for f in folders for e in f.events if (t := when(e.get("at")))]
        busy = [d for f in kids if (d := f.doing())]
        # A parent with children at work only waits for them.
        if not any(f.active for f in kids) and (doing := top.doing()):
            busy.append(doing)
        # A child works under the parent: when that has stopped, no child is running.
        if not top.active:
            busy = []
            for s in (s for f in folders for s in f.sessions):
                s["running"] = False
        return {
            "run": {
                **{k: state.get(k) for k in ("id", "goal", "note", "branch", "spend_usd",
                                             "review_round", "baseline_failing")},
                "status": state.get("status") or "unreadable", "active": top.active,
                "start": min(times, default=0), "end": max(times, default=0),
                "plan": self._plan(top), **self._limits(run, state),
            },
            "tasks": [self._task(table(t), top, kids) for t in items(state.get("tasks"))],
            "sessions": [s for f in folders for s in f.sessions],
            "checks": [c for f in folders for c in f.checks()],
            "doing": busy,
            "shots": self._shots(bases),
            "alerts": [{**self._json(*base, "alerts", name), "key": "/".join((*base, name))}
                       for base in bases for name in reading.listing(self.folder, *base, "alerts")
                       if name.endswith(".json")],
            "findings": [table(f) for f in items(state.get("findings"))],
            "open_findings": items(state.get("open_findings")),
            "reviews": [{**self._json(run, name), "name": name}
                        for name in top.names if re.fullmatch(r"review-[\w.-]+\.json", name)],
            "local": self._local(folders, run),
            "web": self._web(bases),
            "events": sorted(({**e, "at": when(e.get("at")), "child": f.child} for f in folders
                              for e in f.events[-60:]), key=lambda e: e["at"])[-60:],
        }  # fmt: skip

    def live(self, run: str, sessions: list[Entry]) -> list[Entry]:
        """What changes all the time while a session works, and nothing else does."""
        found = []
        for s in (s for s in sessions if s["running"]):
            names = (*self.base(run, s["child"]), "logs", f"{s['label']}.json")
            now = self._read(reading.vitals, {}, *names, keep="vitals")
            seen = self._read(lambda f: os.fstat(f.fileno()).st_mtime, 0, *names, keep="at")
            found.append({"child": s["child"], "label": s["label"], "seen": seen, **now})
        return found

    # -- pieces ------------------------------------------------------------------------------

    def _limits(self, run: str, state: Entry) -> Entry:
        """Three numbers from the settings. Nothing else in them leaves this function."""
        try:
            machine = (self.home / "config.toml").read_text(encoding="utf-8")
        except OSError:
            machine = ""
        cfg = self._read(lambda f: parse(f.read().decode(), machine), None, run, "config.toml")
        budget = number(state.get("budget_usd")) or (cfg.run_budget_usd if cfg else 0)
        return {"budget_usd": budget, "workers": cfg.workers if cfg else 0,
                "pause_at": cfg.pause_at_usage if cfg else 0}  # fmt: skip

    def _plan(self, top: Folder) -> Entry:
        """The plan's usage windows, as the last session heard about them."""
        plan: Entry = {}
        for e in reversed(top.events):
            if e.get("event") == "plan_usage":
                plan = {k: number_of(e.get(k)) for k in ("five_hour", "seven_day") if k in e}
                plan["at"] = when(e.get("at"))
                break
        used = table(top.state.get("plan_used"))
        plan |= {k: number(v) for k, v in used.items() if k in ("five_hour", "seven_day")}
        shared = self._json("usage-window.json")  # every run on this machine writes it
        if top.active and number(shared.get("seen_at")) > plan.get("at", 0):
            plan |= {"five_hour": number(shared.get("used")), "at": number(shared.get("seen_at")),
                     "resets": number(shared.get("resets_at"))}  # fmt: skip
        return plan

    def _task(self, task: Entry, top: Folder, kids: list[Folder]) -> Entry:
        """The parent's word counts for the status; a child knows more about the attempts."""
        home, own = top, task
        ident = str(task.get("id"))
        for kid in kids:
            if kid.child == ident and (inside := kid.task(ident)):
                home, own = kid, inside
        merged = {**task, "child": home.child}
        for name in ("attempts", "history", "note", "blocked"):
            merged[name] = task.get(name) or own.get(name)
        if task.get("status") == RUNNING and home is not top and own.get("status") == DONE:
            merged["status"] = "merging"
        merged["cases"] = home.case_results(merged)
        return merged

    def _shots(self, bases: list[tuple[str, ...]]) -> list[Entry]:
        """The newest screenshot of each case. Both a child and the merge check may have one."""
        newest: dict[tuple[str, str], Entry] = {}
        for base in bases:
            for task in reading.listing(self.folder, *base, "shots"):
                for name, info in reading.listing(self.folder, *base, "shots", task).items():
                    old = newest.get((task, name))
                    if name.endswith(".png") and (not old or old["at"] < info.st_mtime):
                        newest[(task, name)] = {"child": base[2] if len(base) > 1 else "",
                                                "task": task, "name": name,
                                                "at": info.st_mtime}  # fmt: skip
        return list(newest.values())

    def _local(self, folders: list[Folder], run: str) -> Entry:
        uses = [{**e, "child": f.child} for f in folders
                for e in self._lines(*f.base, "logs", "scout.jsonl")]  # fmt: skip
        uses.sort(key=lambda e: when(e.get("at")))
        totals = None
        if uses and (count := getattr(usage, "totals", None)):
            try:
                totals = count(self.folder / run)
            except Exception:  # its numbers are extra, and must not take the page down
                totals = None
        seconds = sum(number(e.get("seconds", e.get("s"))) for e in uses)
        return {"uses": len(uses), "seconds": seconds, "totals": totals,
                "last": [{**e, "at": when(e.get("at"))} for e in uses[-12:]][::-1]}  # fmt: skip

    def _web(self, bases: list[tuple[str, ...]]) -> list[Entry]:
        hosts: dict[str, Entry] = {}
        for base in bases:
            for e in self._lines(*base, "logs", "network.jsonl"):
                host = str(e.get("host") or "")
                seen = hosts.setdefault(host, {"host": host, "count": 0, "refused": 0})
                seen["count"] += 1
                seen["refused"] += e.get("allowed") is False
        return sorted(hosts.values(), key=lambda h: (-h["refused"], -h["count"]))[:40]


def number_of(share: Any) -> float:
    """0.24, from 0.24 or from "24%"."""
    try:
        return float(share[:-1]) / 100 if str(share).endswith("%") else float(share)
    except (TypeError, ValueError):
        return 0.0


class Folder:
    """One run folder: the run a person started, or the child that builds one of its tasks."""

    def __init__(self, runs: Runs, base: tuple[str, ...]):
        self.runs, self.base = runs, base
        self.child = base[2] if len(base) > 1 else ""
        self.names = reading.listing(runs.folder, *base)
        self.logs = reading.listing(runs.folder, *base, "logs")
        self.packets = reading.listing(runs.folder, *base, "packets")
        self.state = runs._json(*base, "run.json")
        self.events = runs._lines(*base, "events.jsonl")
        self.active = self.state.get("status") in ACTIVE
        self.tasks = [table(t) for t in items(self.state.get("tasks"))]
        self.sessions = list(self._sessions())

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
            kind, at = e.get("event"), when(e.get("at"))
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
        builds = [s for s in self.sessions if s["role"] in {"builder", "escalation"}]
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
                    text = self.runs._read(lambda f: reading.text_part(f)["text"], "",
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
