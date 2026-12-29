"""The context packet: everything a fresh session is told, always in the same order.

Every packet is saved, so a bad result can be traced to what the model actually saw. A new source
of context (the second brain, later) becomes one more section here and changes nothing else.
"""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path

from . import app
from .config import Config
from .repo import Repo
from .state import Run, Task, write_atomic

RULE_FILES = ("AGENTS.md", "CLAUDE.md")
RULE_LINES = 100
FAILURE_CHARS = 6000


def template(name: str, **values: str) -> str:
    text = resources.files(__package__).joinpath(f"prompts/{name}.md").read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text.strip()


def rules(repo: Repo) -> str:
    """The project's own rules file, kept short: it should point to docs, not contain them."""
    for name in RULE_FILES:
        path = repo.work / name
        if path.is_file() and path.resolve() == path.absolute():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            text = "\n".join(lines[:RULE_LINES])
            if len(lines) > RULE_LINES:
                text += f"\n[{len(lines) - RULE_LINES} more lines in {name}]"
            return text
    return ""


def commands(cfg: Config, run: Run, task: Task) -> str:
    from .gate import acceptance_commands

    lines = [f"  - `{command}`" for command in acceptance_commands(cfg, task)]
    for c in cfg.checks:
        off = c.name in (run.state.baseline_failing or [])
        why = " (failed before this work began; it does not count, so do not repair it)"
        lines.append(f"  - `{c.run}`" + why * off)
    return "\n".join(lines)


def network(cfg: Config) -> str:
    if cfg.internet == "open":
        return "Any public site can be reached over the network; every request is logged."
    return f"Only these hosts can be reached over the network: {', '.join(cfg.allow_hosts)}."


def shorten_log(text: str, limit: int = FAILURE_CHARS) -> str:
    """Drop colour codes and keep both ends: the first error and the summary matter most."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).strip()
    if len(text) <= limit:
        return text
    head, end = limit // 3, limit * 2 // 3
    return f"{text[:head]}\n[... {len(text) - head - end} characters cut ...]\n{text[-end:]}"


def packet(instructions: str, sections: list[tuple[str, str]]) -> str:
    parts = [instructions]
    parts += [f"<{name}>\n{body.strip()}\n</{name}>" for name, body in sections if body.strip()]
    return "\n\n".join(parts) + "\n"


def dependencies(run: Run, task: Task) -> str:
    """What the task builds on, however long ago that was finished. The contract has only ids."""
    notes = (run.dir / "progress.md").read_text(encoding="utf-8").split("\n\n")
    items = []
    for t in run.state.tasks:
        if t.id in task.depends_on:
            start = f"{t.id} {t.title}: "
            note = next((n[len(start) :] for n in reversed(notes) if n.startswith(start)), t.note)
            items.append({"id": t.id, "title": t.title, "interface": t.interface, "note": note})
    return json.dumps(items, indent=1) if items else ""


def writes_own_tests(cfg: Config, task: Task) -> bool:
    """Without a tester the builder writes the task's tests, and may change them until it is done.

    They are committed earlier only when an older test is in dispute. From then on they are fixed.
    """
    return cfg.roles["tester"].provider == "none" and not task.tests_ready


def task_packet(
    kind: str,
    cfg: Config,
    run: Run,
    repo: Repo,
    task: Task,
    failure: str = "",
) -> str:
    has_scout = cfg.roles["scout"].provider != "none"
    instructions = template(
        kind,
        tests=template("tests_own" if writes_own_tests(cfg, task) else "tests_given"),
        acceptance=", ".join(task.acceptance),
        commands=commands(cfg, run, task),
        network=network(cfg),
        scout=template("scout") + "\n" if has_scout else "",
    )
    if kind == "build" and cfg.roles["writer"].provider == "claude":
        instructions = f"{instructions}\n\n{template('lead')}"
    return packet(
        instructions,
        [
            ("project_rules", rules(repo)),
            ("goal", run.state.goal),
            ("design", run.design if cfg.task_lines else ""),
            ("task", json.dumps(task.contract(), indent=1)),
            ("depends_on", dependencies(run, task)),
            ("app", app.notes(cfg, task)),
            ("recent_progress", run.recent_progress()),
            ("previous_attempt_failed", failure),
        ],
    )


def repair_packet(failure: str) -> str:
    """For a builder that goes on after a failed check. It still knows everything else."""
    return packet(template("again"), [("previous_attempt_failed", failure)])


def save_packet(run: Run, name: str, text: str) -> Path:
    path = run.dir / "packets" / f"{name}.md"
    write_atomic(path, text)
    return path
