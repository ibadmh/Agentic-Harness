"""What the page shows of a run, gathered from its folder and those of its children.

Other versions of the harness wrote some of these files, so every field may be missing.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import usage
from ..config import ConfigError, parse
from ..state import DONE, QUEUED, RUNNING
from . import reading
from .folder import Folder
from .reading import Entry, items, number, table, when

WATCHED = ("run.json", "events.jsonl", "config.toml", "logs", "alerts", "shots", "children")
LOG_BYTES = 4 * 1024 * 1024  # of events and of the local model's log


class Runs:
    """Reads the runs folder. Keeps what it read until the file changes."""

    def __init__(self, home: Path):
        self.home, self.folder = home, home / "runs"
        self.kept: dict[tuple[str, ...], tuple[Any, Any]] = {}

    # -- files -------------------------------------------------------------------------------

    def read(self, make: Callable[[Any], Any], otherwise: Any, *names: str, keep: str = "") -> Any:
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

    def json(self, *names: str) -> Entry:
        return table(self.read(lambda f: reading.parse(f.read(LOG_BYTES * 4)), {}, *names))

    def lines(self, *names: str) -> list[Entry]:
        def make(f: Any) -> list[Entry]:
            _, _, data = reading.lines_before(f, reading.size_of(f), LOG_BYTES)
            return [e for raw in data.splitlines() if (e := reading.parse(raw))]

        return items(self.read(make, [], *names))

    def _bases(self, run: str) -> list[tuple[str, ...]]:
        """The run's folder and those of its children, as names below `runs`."""
        found = reading.listing(self.folder, run, "children")
        kids = [name for name, info in found.items() if stat.S_ISDIR(info.st_mode)]
        return [(run,), *((run, "children", kid) for kid in kids)]

    def base(self, run: str, child: str) -> tuple[str, ...]:
        return (run, "children", child) if child else (run,)

    def has(self, run: str) -> bool:
        info = reading.listing(self.folder).get(run)
        return info is not None and stat.S_ISDIR(info.st_mode)

    # -- the list of runs --------------------------------------------------------------------

    def all(self) -> list[Entry]:
        """Newest first: a run's name starts with the time it was made."""
        found = []
        for name, info in reversed(reading.listing(self.folder).items()):
            if not stat.S_ISDIR(info.st_mode):
                continue
            state = self.json(name, "run.json")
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
                marks.append(self.read(reading.size_of, 0, *base, "logs", name, keep="size"))
        return hashlib.sha256(repr(marks).encode()).hexdigest()[:16]

    def summary(self, run: str) -> Entry:
        bases = self._bases(run)
        folders = [Folder(self, base) for base in bases]
        top, kids = folders[0], folders[1:]
        state = top.state
        times = [t for f in folders for e in f.events if (t := when(e.get("at")))]
        for kid in kids:
            # The parent decides who works: a child that waits for another turn does not.
            if not top.active or top.task(kid.child).get("status") == QUEUED:
                kid.stop()
        busy = [d for f in kids if (d := f.doing())]
        # A parent with children at work only waits for them.
        if not any(f.active for f in kids) and (doing := top.doing()):
            busy.append(doing)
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
            "alerts": [{**self.json(*base, "alerts", name), "key": "/".join((*base, name))}
                       for base in bases for name in reading.listing(self.folder, *base, "alerts")
                       if name.endswith(".json")],
            "findings": [table(f) for f in items(state.get("findings"))],
            "open_findings": items(state.get("open_findings")),
            "reviews": [{**self.json(run, name), "name": name}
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
            now = self.read(reading.vitals, {}, *names, keep="vitals")
            seen = self.read(lambda f: os.fstat(f.fileno()).st_mtime, 0, *names, keep="at")
            found.append({"child": s["child"], "label": s["label"], "seen": seen, **now})
        return found

    # -- pieces ------------------------------------------------------------------------------

    def _limits(self, run: str, state: Entry) -> Entry:
        """Three numbers from the settings. Nothing else in them leaves this function."""
        try:
            machine = (self.home / "config.toml").read_text(encoding="utf-8")
        except OSError:
            machine = ""
        cfg = self.read(lambda f: parse(f.read().decode(), machine), None, run, "config.toml")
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
        shared = self.json("usage-window.json")  # every run on this machine writes it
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
                for e in self.lines(*f.base, "logs", "scout.jsonl")]  # fmt: skip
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
            for e in self.lines(*base, "logs", "network.jsonl"):
                host = str(e.get("host") or "")
                seen = hosts.setdefault(host, {"host": host, "count": 0, "refused": 0})
                seen["count"] += 1
                seen["refused"] += e.get("allowed") is False
        return sorted(hosts.values(), key=lambda h: (-h["refused"], -h["count"]))[:40]


def number_of(share: Any) -> float:
    """0.24, from 0.24 or from "24%"."""
    try:
        share = float(share[:-1]) / 100 if str(share).endswith("%") else float(share)
        return share if math.isfinite(share) else 0.0
    except (TypeError, ValueError):
        return 0.0
