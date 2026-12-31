"""What a person gets to read: how a run stands, or how it ended."""

from __future__ import annotations

from .config import Config
from .meter import read_untrusted
from .repo import Repo
from .state import Run

NOTES = 3000


def report_text(run: Run, cfg: Config) -> str:
    s, repo = run.state, Repo(run.dir)
    spent = sum(s.spend.values())
    by_model = ", ".join(f"{model} ${usd:.2f}" for model, usd in s.spend.items())
    text = [
        f"# {s.id}: {s.status}", s.note,
        f"- Branch: `{s.branch}`, from {s.base[:10]} ({repo.size(s.base) or 'no changes yet'})",
        f"- Sessions ran {clock(s.seconds)}, and stood still {clock(s.frozen)}",
        f"- Cost at API prices, estimated: ${spent:.2f} ({by_model or 'no sessions yet'})",
        f"- Sent back to the lead: {s.repairs} times by the checks. Reviews: {s.reviews}",
    ]  # fmt: skip
    if s.checks:
        text += ["", "## Checks", "Run on a fresh copy, after a new install, with no network.", ""]
        text += ["| Check | Result | Seconds |", "|---|---|---|"]
        text += [f"| {c['name']} | {c['how']} | {c['seconds']} |" for c in s.checks]
    if not cfg.checks:
        text += ["", "**harness.toml names no checks, so nothing but the lead tested this.**"]
    if changed := repo.older_tests_changed(s.base, cfg.protect):
        text += ["", "## Older tests that were changed or removed", "Look at these yourself.", ""]
        text += [f"- {name}" for name in changed]
    if s.summary:
        text += ["", "## What the lead says", s.summary]
    if s.review:
        text += ["", "## What the reviewer says", s.review, ""]
        text += [
            f"- **{f['severity']}** {f['title']} ({f['file']}): {f['problem']}" for f in s.findings
        ]
        if any(f["severity"] == "blocking" for f in s.findings):
            text += [
                "",
                "Blocking problems went back to the lead, and its summary says what it did about "
                "them. Nobody has confirmed those repairs unless a later review did.",
            ]
    return plain("\n".join(text)) + "\n"


def notes(run: Run) -> str:
    """The end of the lead's notes: the best view of a run that is under way."""
    try:
        text = read_untrusted(run.dir / "notes" / "NOTES.md", 1_000_000)
    except OSError:
        return ""
    return plain(text[-NOTES:])


def plain(text: str) -> str:
    """What a model wrote goes to a terminal, so it may not carry escape codes."""
    return "".join(c for c in text if c.isprintable() or c == "\n")


def clock(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
