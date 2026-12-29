"""The report a person reads after, or during, a run."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from typing import Any

from .state import DONE, NEEDS_HUMAN, QUEUED, RUNNING, Run, Task

HOSTS = 10  # how many the report names


def read_lines(run: Run, name: str) -> Iterator[dict[str, Any]]:
    """The entries of a JSON lines file, of the run and of the children that built its tasks.

    The file may be missing, and its last line may be half written.
    """
    for path in [run.dir / name, *sorted(run.dir.glob(f"children/*/{name}"))]:
        if not path.is_file():
            continue
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    yield entry


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def costs(run: Run) -> list[str]:
    sessions, guessed = Counter[str](), Counter[str]()
    cost: dict[str, float] = defaultdict(float)
    for entry in read_lines(run, "events.jsonl"):
        if entry.get("event") == "session":
            role = str(entry.get("role", "unknown"))
            sessions[role] += 1
            cost[role] += entry.get("cost_usd") or 0
            guessed[role] += bool(entry.get("estimated"))
    if not sessions:
        return []
    lines = [f"## Cost: {plural(sessions.total(), 'session')}", ""]
    for role, dollars in sorted(cost.items(), key=lambda x: -x[1]):
        note = f", {guessed[role]} of them cut off and estimated" if guessed[role] else ""
        lines.append(f"- {role}: ${dollars:.2f} in {plural(sessions[role], 'session')}{note}")
    return [*lines, ""]


def failed_attempts(tasks: list[Task]) -> list[str]:
    lines = []
    for t in tasks:
        if not t.history:
            continue
        checks = Counter(str(name) for h in t.history for name in h.get("checks") or [])
        parts = [f"{name} {n}x" for name, n in checks.most_common()]
        if late := sum(bool(h.get("timed_out")) for h in t.history):
            parts.append(f"ran out of time {late}x")
        what = f": {', '.join(parts)}" if parts else ""
        lines.append(f"- {t.id}: {plural(len(t.history), 'failed attempt')}{what}")
    return ["## Failed attempts", "", *lines, ""] if lines else []


def findings(run: Run) -> list[str]:
    found = run.state.findings
    if not found:
        return []
    counts = Counter(f.status for f in found)
    lines = [f"## Review findings: {', '.join(f'{n} {k}' for k, n in counts.items())}", ""]
    for f in found:
        if f.status != "fixed":
            place = f" ({f.file})" if f.file else ""
            lines.append(f"- {f.status}: {f.title}{place}{'. ' + f.note if f.note else ''}")
    return [*lines, ""] if lines[-1] else lines


def case_list(tasks: list[Task]) -> list[str]:
    lines = [
        f"- {t.id} ({t.status.replace('_', ' ')}): {', '.join(c.id for c in t.cases)}"
        for t in tasks
        if t.cases
    ]
    return ["## Test cases", "", *lines, ""] if lines else []


def internet(run: Run) -> list[str]:
    hosts = Counter(str(x["host"]) for x in read_lines(run, "logs/network.jsonl") if x.get("host"))
    if not hosts:
        return []
    # A session chooses these names, so nothing but a plain host name is shown.
    shown = [
        f"- {host if re.fullmatch(r'[A-Za-z0-9.:_-]{1,253}', host) else '(not a host name)'}: {n}"
        for host, n in hosts.most_common(HOSTS)
    ]
    more = [f"- and {plural(len(hosts) - HOSTS, 'other host')}"] if len(hosts) > HOSTS else []
    return [f"## Internet: {plural(hosts.total(), 'request')}", "", *shown, *more, ""]


def report_text(run: Run) -> str:
    s = run.state
    done = [t for t in s.tasks if t.status == DONE]
    lines = [f"# Report for {s.id}", "", f"Status: {s.status}. {len(done)} of {len(s.tasks)} "
             f"tasks done, about ${s.spend_usd:.2f} at API prices.", ""]  # fmt: skip
    if s.note:
        lines += [s.note, ""]
    if s.open_findings:
        lines += ["## Not ready: blocking problems from the last review", ""]
        lines += [f"- {f}" for f in s.open_findings] + [""]
    if s.baseline_failing:
        names = ", ".join(s.baseline_failing)
        lines += [f"These checks already failed before the run, so they were not used: {names}", ""]
    if stuck := [t for t in s.tasks if t.status == NEEDS_HUMAN]:
        lines += ["## Needs you", ""]
        for t in stuck:
            lines += [f"### {t.id}: {t.title}", ""]
            if t.blocked:
                lines += [f"The builder says it cannot be done as written: {t.blocked}", ""]
            lines += ["```", t.note, "```", ""]
    if now := [t for t in s.tasks if t.status == RUNNING]:
        lines += ["## Working on", ""] + [f"- {t.id}: {t.title}" for t in now] + [""]
    if waiting := [t for t in s.tasks if t.status == QUEUED]:
        lines += ["## Not started", ""] + [f"- {t.id}: {t.title}" for t in waiting] + [""]
    if done:
        lines += ["## Done", ""]
        for t in done:
            extra = f" {t.note}" if t.note else ""
            lines.append(f"- {t.id}: {t.title} ({t.attempts} tries, {t.commit[:8]}).{extra}")
        lines.append("")
    lines += case_list(s.tasks) + failed_attempts(s.tasks) + findings(run)
    lines += costs(run) + internet(run)
    reviews = sorted(run.dir.glob("review-*.json"), key=lambda p: (len(p.name), p.name))
    if reviews:
        review = json.loads(reviews[-1].read_text())
        lines += ["## Last review", "", review["summary"], ""]
        lines += [
            f"- {f['severity']}: {f['title']} ({f['file']}). {f['problem']}"
            for f in review["findings"]
        ]
    return "\n".join(lines) + "\n"
