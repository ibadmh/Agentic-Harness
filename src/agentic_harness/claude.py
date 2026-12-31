"""One Claude Code session in a container: prompt in, structured answer out."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Protocol

from .config import Config, Role, Writer
from .sandbox import Mounts, Output, Room, Sandbox, Watch, tail

LOOK = "Read,Grep,Glob,Bash"
MAKE = f"{LOOK},Edit,Write"
BUILT_IN = "Agent(general-purpose),Agent(Explore),Agent(Plan)"  # these would use the lead's model
# A lead waits for its writers. Seen on `tally`: it started them in the background and gave its
# answer twice before their files were there.
IN_FRONT = ("env", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1")


class CutOff(RuntimeError):
    """The session broke off, and can go on from its transcript."""


class Outage(CutOff):
    """A network failure, or trouble at Claude. It passes by itself."""


class UsageLimit(CutOff):
    """The plan's usage limit is reached. It resets by itself, after hours or days."""


class NeedsPerson(RuntimeError):
    """Waiting will not help, for example when the sign-in has expired."""


@dataclass
class Ask:
    prompt: str
    schema: dict[str, Any]
    session: str  # a session id
    resume: bool  # go on with that session, instead of starting it
    log: Path


class Agent(Protocol):
    def ask(self, ask: Ask, room: Room, mounts: Mounts, watch: Watch) -> dict[str, Any]: ...


class ClaudeCode:
    def __init__(self, cfg: Config, sandbox: Sandbox):
        self.cfg, self.sandbox = cfg, sandbox

    def ask(self, ask: Ask, room: Room, mounts: Mounts, watch: Watch) -> dict[str, Any]:
        """The lead gets every tool, and everything it may write to is in `mounts.write`.

        A review has nothing there. It may run commands, but only in a copy.
        """
        leads = bool(mounts.write)
        args = arguments(self.cfg.lead if leads else self.cfg.reviewer, ask, leads,
                         self.cfg.writer, web=self.cfg.internet == "open")  # fmt: skip
        out = self.sandbox.agent(args, ask.prompt, room, mounts, ask.log, watch)
        return read_answer(out, ask.log)


def arguments(role: Role, ask: Ask, leads: bool, writer: Writer, web: bool) -> list[str]:
    tools = (MAKE if leads else LOOK) + ",WebSearch,WebFetch" * (leads and web)
    helped = leads and bool(writer.model)
    tools += ",Agent" * helped
    args = [
        *IN_FRONT, "claude", "-p",
        "--output-format", "stream-json", "--verbose",  # says how much of the plan is used
        "--json-schema", json.dumps(ask.schema),
        "--model", role.model, "--effort", role.effort,
        "--tools", tools, "--allowedTools", tools, "--permission-prompts", "none",
        # The project may carry its own hooks and MCP servers. Do not run them.
        "--setting-sources", "user", "--strict-mcp-config",
        "--resume" if ask.resume else "--session-id", ask.session,
    ]  # fmt: skip
    if helped:
        args += ["--agents", writers(writer), "--disallowedTools", BUILT_IN]
    return args


def writers(role: Writer) -> str:
    """The `writer` subagent, as Claude Code's `--agents` takes it."""
    agent = {
        "description": "Writes the files that a brief describes. Start several at the same time.",
        "prompt": template("writer"),
        "tools": MAKE.split(","),
        "model": role.model,
        "effort": role.effort,
        "maxTurns": role.max_turns,
        "autoCompactWindow": role.context,
    }
    return json.dumps({"writer": agent})


def template(name: str, **values: str) -> str:
    text = resources.files(__package__).joinpath(f"prompts/{name}.md").read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text.strip()


def _result(text: str) -> dict[str, Any] | None:
    for line in reversed(text.split("\n")):
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict) and data.get("type") == "result":
                return data
    return None


def read_answer(out: Output, log: Path) -> dict[str, Any]:
    """The answer, or an error that says what kind of trouble it was."""
    if out.ended:
        raise CutOff(out.ended)
    # `out.text` is only the end of the log, and an answer can be longer than that.
    result = _result(out.text) or _result(tail(log, 20_000_000) if log.is_file() else "")
    if result is None:
        detail = out.text.strip()[-600:]
        if out.code == 137:
            raise CutOff("it was killed, most likely for using too much memory")
        if re.search(r"unknown option|invalid.*(model|schema|api key)|/login|not logged in",
                     detail, re.I):  # fmt: skip
            raise NeedsPerson(f"Claude Code could not start: {detail}")
        raise Outage(f"no result from Claude Code (exit {out.code}): {detail}")
    message = str(result.get("result") or "")[:600]
    if result.get("is_error"):
        if re.search(r"hit your .*limit|usage limit", message, re.I):
            raise UsageLimit(message)
        if re.search(r"log ?in|authenticat|api key|credit balance|oauth|not.*access", message,
                     re.I):  # fmt: skip
            raise NeedsPerson(message)
        raise Outage(message or f"Claude reported an error ({result.get('subtype')})")
    data = result.get("structured_output")
    if not isinstance(data, dict):
        raise CutOff(f"it ended without the answer that was asked for: {message}")
    return data
