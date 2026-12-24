"""The context packet: everything a fresh session is told, always in the same order.

Every packet is saved, so a bad result can be traced to what the model actually saw. A new source
of context (the second brain, later) becomes one more section here and changes nothing else.
"""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path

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


def commands(cfg: Config, task: Task) -> str:
    from .gate import acceptance_commands

    lines = [*acceptance_commands(cfg, task), *(c.run for c in cfg.checks)]
    return "\n".join(f"  - `{line}`" for line in lines)


def shorten_log(text: str) -> str:
    """Drop colour codes and keep both ends: the first error and the summary matter most."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).strip()
    if len(text) <= FAILURE_CHARS:
        return text
    head, end = FAILURE_CHARS // 3, FAILURE_CHARS * 2 // 3
    return f"{text[:head]}\n[... {len(text) - head - end} characters cut ...]\n{text[-end:]}"


def packet(instructions: str, sections: list[tuple[str, str]]) -> str:
    parts = [instructions]
    parts += [f"<{name}>\n{body.strip()}\n</{name}>" for name, body in sections if body.strip()]
    return "\n\n".join(parts) + "\n"


def task_packet(
    kind: str,
    cfg: Config,
    run: Run,
    repo: Repo,
    task: Task,
    files: dict[str, str],
    failure: str = "",
) -> str:
    has_scout = cfg.roles["scout"].provider != "none"
    instructions = template(
        kind,
        acceptance=", ".join(task.acceptance),
        commands=commands(cfg, task),
        scout=template("scout") + "\n" if has_scout else "",
    )
    return packet(
        instructions,
        [
            ("project_rules", rules(repo)),
            ("goal", run.state.goal),
            ("task", json.dumps(task.contract(), indent=1)),
            ("relevant_files", "\n".join(f"{p}: {why}" for p, why in files.items())),
            ("recent_progress", run.recent_progress()),
            ("previous_attempt_failed", failure),
        ],
    )


def save_packet(run: Run, name: str, text: str) -> Path:
    path = run.dir / "packets" / f"{name}.md"
    write_atomic(path, text)
    return path
