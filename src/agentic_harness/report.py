"""The report a person reads after, or during, a run."""

from __future__ import annotations

import json

from .state import DONE, NEEDS_HUMAN, QUEUED, RUNNING, Run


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
        lines += [f"### {t.id}: {t.title}\n\n```\n{t.note}\n```\n" for t in stuck]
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
    reviews = sorted(run.dir.glob("review-*.json"))
    if reviews:
        review = json.loads(reviews[-1].read_text())
        lines += ["## Last review", "", review["summary"], ""]
        lines += [
            f"- {f['severity']}: {f['title']} ({f['file']}). {f['problem']}"
            for f in review["findings"]
        ]
    return "\n".join(lines) + "\n"
