"""One Claude Code session in a container: prompt in, structured answer out."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .config import Role
from .sandbox import Output, Sandbox

READ_ONLY = "Read,Grep,Glob"
WRITE = "Read,Grep,Glob,Edit,Write,Bash"


class Outage(RuntimeError):
    """A usage limit or network failure. The task did nothing wrong, so it is tried again."""


class NeedsPerson(RuntimeError):
    """Waiting will not help, for example when the sign-in has expired."""


@dataclass
class Answer:
    data: dict[str, Any] | None  # None when the session ended without a valid answer
    problem: str = ""
    cost_usd: float = 0.0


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
            "--output-format", "json",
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
        return read_answer(out)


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
