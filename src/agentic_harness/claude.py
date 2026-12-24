"""One Claude Code session in a container: prompt in, structured answer out."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import Role
from .sandbox import Output, Sandbox

READ_ONLY = "Read,Grep,Glob"
WRITE = "Read,Grep,Glob,Edit,Write,Bash"


class Outage(RuntimeError):
    """A usage limit or network failure. The task did nothing wrong, so it is tried again."""


class UsageLimit(Outage):
    """The plan's usage limit is reached. It resets by itself, after hours or days."""

    def __init__(self, message: str, resets_at: float = 0.0):
        super().__init__(message)
        self.resets_at = resets_at  # 0 when Claude Code did not say


class NeedsPerson(RuntimeError):
    """Waiting will not help, for example when the sign-in has expired."""


@dataclass
class Answer:
    data: dict[str, Any] | None  # None when the session ended without a valid answer
    problem: str = ""
    cost_usd: float = 0.0
    paid_credits: bool = False  # the plan ran out, and paid usage credits took over
    plan_used: dict[str, float] = field(default_factory=dict)  # by window, from 0 to 1


class Agent(Protocol):
    def ask(
        self, role: Role, prompt: str, schema: dict[str, Any], log: Path, *, writable: bool
    ) -> Answer: ...


class ClaudeCode:
    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox

    def ask(
        self, role: Role, prompt: str, schema: dict[str, Any], log: Path, *, writable: bool
    ) -> Answer:
        tools = WRITE if writable else READ_ONLY
        args = [
            "claude", "-p",
            "--output-format", "stream-json", "--verbose",  # says how much of the plan is used
            "--json-schema", json.dumps(schema),
            "--model", role.model,
            "--max-turns", str(role.max_turns),
            "--max-budget-usd", str(role.max_budget_usd),
            "--tools", tools,
            "--allowedTools", tools,
            "--permission-prompts", "none",
            # The repo being worked on may carry its own hooks and MCP servers. Do not run them.
            "--setting-sources", "user",
            "--strict-mcp-config",
            "--no-session-persistence",
        ]  # fmt: skip
        if role.effort:
            args += ["--effort", role.effort]
        out = self.sandbox.agent(args, prompt, log, writable=writable, minutes=role.timeout_minutes)
        # Read the log itself: `out.text` is only its end, and a plan can be longer than that.
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        usage = plan_usage(lines)
        if last := next((x for x in reversed(lines) if _result(x)), ""):
            out.text = last
        try:
            answer = read_answer(out)
        except UsageLimit as e:
            raise UsageLimit(str(e), usage.get("resetsAt", 0.0)) from e
        answer.paid_credits = usage.get("isUsingOverage") is True
        answer.plan_used = {
            name: window["utilization"]
            for name, window in (usage.get("unifiedWindows") or {}).items()
            if "utilization" in window
        }
        return answer


def plan_usage(lines: Iterable[str]) -> dict[str, Any]:
    """The last thing Claude Code said about the plan's usage limit, if it said anything."""
    usage: dict[str, Any] = {}
    for line in lines:
        if line.startswith("{") and '"rate_limit_event"' in line:
            with contextlib.suppress(json.JSONDecodeError):
                data = json.loads(line)
                if data.get("type") == "rate_limit_event":
                    usage = {**usage, **(data.get("rate_limit_info") or {})}
    if (resets := usage.get("resetsAt") or 0) > 1e11:  # milliseconds in some versions
        usage["resetsAt"] = resets / 1000
    return usage


def _result(text: str) -> dict[str, Any] | None:
    for line in reversed(text.splitlines()):
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("type") == "result":
                return data
    return None


def read_answer(out: Output) -> Answer:
    """Sort what came back into an answer, a failed attempt, an outage or a job for a person."""
    if out.timed_out:
        return Answer(None, "the session ran out of time")
    result = _result(out.text)
    if result is None:
        detail = out.text.strip()[-600:]
        if out.code == 137:  # waiting would not give the container more memory
            return Answer(None, "the session was killed, most likely for using too much memory")
        if re.search(r"unknown option|invalid.*(model|schema|api key)|/login|not logged in",
                     detail, re.I):  # fmt: skip
            raise NeedsPerson(f"Claude Code could not start: {detail}")
        raise Outage(f"no result from Claude Code (exit {out.code}): {detail}")
    cost = float(result.get("total_cost_usd") or 0.0)
    subtype = str(result.get("subtype", ""))
    message = str(result.get("result") or "")[:600]
    if result.get("is_error") and re.search(r"hit your .*limit|usage limit", message, re.I):
        raise UsageLimit(message)
    if subtype.startswith("error"):  # ran out of turns or budget, or broke off
        return Answer(None, f"the session stopped early ({subtype})", cost)
    if result.get("is_error"):
        if re.search(r"log ?in|authenticat|api key|credit balance|oauth|not.*access", message,
                     re.I):  # fmt: skip
            raise NeedsPerson(message)
        raise Outage(message or "Claude reported an error")
    data = result.get("structured_output")
    if not isinstance(data, dict):
        return Answer(None, f"no structured answer: {message}", cost)
    return Answer(data, "", cost)
