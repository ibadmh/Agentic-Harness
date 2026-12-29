"""One Claude Code session in a container: prompt in, structured answer out."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from importlib import resources
from pathlib import Path
from typing import Any, Protocol

from .config import Role
from .sandbox import Output, Sandbox

READ_ONLY = "Read,Grep,Glob"
WRITE = "Read,Grep,Glob,Edit,Write,Bash"
WEB = ",WebSearch,WebFetch"
WEB_ROLES = {"planner", "tester", "builder", "escalation"}
LEADS = {"builder", "escalation"}  # may hand the typing to writers
BUILT_IN = "Agent(general-purpose),Agent(Explore),Agent(Plan)"  # these would use the lead's model
# A lead waits for its writers. Seen on `tally`: it started them in the background and gave its
# answer twice before their files were there.
IN_FRONT = ("env", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1")

# Dollars per million tokens: input, cache read, output. The first name found in the model's id
# counts. From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-27.
PRICES = (
    ("fable-5-2", 8.0, 0.2, 40.0),
    ("fable-5-1", 10.0, 0.25, 50.0),
    ("opus-5-6", 4.0, 0.2, 20.0),
    ("opus-5-5", 4.0, 0.2, 20.0),
    ("opus", 5.0, 0.5, 25.0),
    ("sonnet-5-6", 2.0, 0.1, 10.0),
    ("sonnet-5-5", 2.0, 0.1, 10.0),
    ("sonnet-5", 2.0, 0.2, 10.0),
    ("sonnet", 3.0, 0.3, 15.0),
    ("haiku-5", 0.1, 0.01, 0.5),  # five times as much for a prompt over 100,000 tokens
    ("haiku", 1.0, 0.1, 5.0),
    ("", 10.0, 1.0, 50.0),  # unknown: the dearest, so that a limit is met early and not late
)
Used = tuple[float, int, int, int]  # dollars; new, cache and output tokens
NOTHING: Used = (0.0, 0, 0, 0)
WRITE_5M, WRITE_1H = 1.25, 2.0  # writing to the cache, as a multiple of the input price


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
    resets_at: float = 0.0  # when the 5-hour window starts again; 0 when not known
    estimated: bool = False  # the cost was worked out from the stream, and is on the low side
    outcome: str = ""  # ok, no_answer, timed_out, out_of_memory, stopped_early, outage, usage_limit
    input_tokens: int = 0
    cache_tokens: int = 0  # written and read
    output_tokens: int = 0
    turns: int = 0
    context_tokens: int = 0  # how full the main session's context was at its last message
    context_window: int = 0  # 0 when Claude Code did not say
    label: str = ""  # the name of its packet and log; `sessions.ask` fills this and `seconds`
    seconds: float = 0.0
    session: str = ""  # the id to go on with, when its transcript was kept
    session_used: Used = NOTHING  # by that session since it first started


@dataclass
class Session:
    """A session whose transcript is kept in `folder`, so that a later one can go on from it."""

    id: str
    folder: Path
    prompt: str = ""  # what to tell the session when it goes on; empty starts it
    used: Used = NOTHING  # by the session so far


class Agent(Protocol):
    def ask(
        self, role: Role, prompt: str, schema: dict[str, Any], log: Path, *, writable: bool,
        session: Session | None = None,
    ) -> Answer: ...  # fmt: skip


class ClaudeCode:
    def __init__(
        self,
        sandbox: Sandbox,
        *,
        internet: bool = False,
        plan: bool = True,
        writer: Role | None = None,
    ):
        self.sandbox = sandbox
        self.writer = writer if writer and writer.provider == "claude" else None
        self.internet = internet  # the sandbox lets sessions reach any public site
        self.plan = plan  # signed in with a plan, which has usage windows; an API key has none

    def ask(
        self, role: Role, prompt: str, schema: dict[str, Any], log: Path, *, writable: bool,
        session: Session | None = None,
    ) -> Answer:  # fmt: skip
        used = session.used if session else NOTHING
        tools = WRITE if writable else READ_ONLY
        if role.name == "reviewer":
            tools += ",Bash"  # to run tests; its folders are mounted read-only
        if self.internet and role.name in WEB_ROLES:
            tools += WEB
        leads = self.writer if role.name in LEADS else None
        if leads:
            tools += ",Agent"
        args = [
            "claude", "-p",
            "--output-format", "stream-json", "--verbose",  # says how much of the plan is used
            "--json-schema", json.dumps(schema),
            "--model", role.model,
            "--max-turns", str(role.max_turns),
            "--max-budget-usd", str(role.max_budget_usd + used[0]),
            "--tools", tools,
            "--allowedTools", tools,
            "--permission-prompts", "none",
            # The repo being worked on may carry its own hooks and MCP servers. Do not run them.
            "--setting-sources", "user",
            "--strict-mcp-config",
        ]  # fmt: skip
        if session:
            args += ["--resume" if session.prompt else "--session-id", session.id]
        else:
            args += ["--no-session-persistence"]
        if role.effort:
            args += ["--effort", role.effort]
        if leads:
            args = [*IN_FRONT, *args, "--agents", writers(leads), "--disallowedTools", BUILT_IN]
        out = self.sandbox.agent(
            args, prompt, log, writable=writable, minutes=role.timeout_minutes,
            **({"keep": session.folder} if session else {}),
        )  # fmt: skip
        # Read the log itself: `out.text` is only its end, and a plan can be longer than that.
        lines = read_lines(log)
        if last := next((x for x in reversed(lines) if _result(x)), ""):
            out.text = last
        try:
            answer = read_answer(out)
        except UsageLimit as e:
            raise UsageLimit(str(e), _number(plan_usage(lines).get("resetsAt"))) from e
        return replace(
            measure(lines, used), data=answer.data, problem=answer.problem, outcome=answer.outcome
        )


def writers(role: Role) -> str:
    """The `writer` subagent, as Claude Code's `--agents` takes it."""
    agent = {
        "description": "Writes the files that a brief describes. Start several at the same time.",
        "prompt": resources.files(__package__).joinpath("prompts/writer.md").read_text(),
        "tools": WRITE.split(","),
        "model": role.model,
        "maxTurns": role.max_turns,
        **({"effort": role.effort} if role.effort else {}),
    }
    return json.dumps({"writer": agent})


def read_lines(log: Path) -> list[str]:
    """Only real line ends count: an answer may hold others, such as U+2028, inside a string."""
    return log.read_text(encoding="utf-8", errors="replace").split("\n")


def _number(value: Any) -> float:
    """A positive number, or 0. The stream comes out of a container, so it can hold anything."""
    return float(value) if isinstance(value, int | float) and 0 < value < 1e15 else 0.0


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _events(lines: Iterable[str], kinds: tuple[str, ...]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if line.startswith("{") and any(f'"{kind}"' in line for kind in kinds):
            with contextlib.suppress(ValueError, RecursionError):  # such as a line cut by a kill
                data = json.loads(line)
                if data.get("type") in kinds:
                    yield data


def plan_usage(lines: Iterable[str]) -> dict[str, Any]:
    """The last thing Claude Code said about the plan's usage limit, if it said anything."""
    usage: dict[str, Any] = {}
    for data in _events(lines, ("rate_limit_event",)):
        usage = {**usage, **_table(data.get("rate_limit_info"))}
    if "resetsAt" in usage:
        usage["resetsAt"] = _seconds(usage["resetsAt"])
    return usage


def _seconds(moment: Any) -> float:
    at = _number(moment)
    return at / 1000 if at > 1e11 else at  # milliseconds in some versions


def price(model: str, usage: dict[str, Any]) -> float:
    """What one message cost, in dollars."""
    name, fresh, read, output = next(row for row in PRICES if row[0] in model)
    new, written, cached = _prompt(usage)
    short = min(_number(_table(usage.get("cache_creation")).get("ephemeral_5m_input_tokens")),
                written)  # fmt: skip
    dollars = (
        (new + short * WRITE_5M + (written - short) * WRITE_1H) * fresh
        + cached * read
        + _number(usage.get("output_tokens")) * output
    ) / 1e6
    return dollars * 5 if name == "haiku-5" and new + written + cached > 100_000 else dollars


def _prompt(usage: dict[str, Any]) -> tuple[float, float, float]:
    """Tokens sent with one message: new, written to the cache, and read from it."""
    return (
        _number(usage.get("input_tokens")),
        _number(usage.get("cache_creation_input_tokens")),
        _number(usage.get("cache_read_input_tokens")),
    )


def measure(lines: list[str], before: Used = NOTHING) -> Answer:
    """What a session used, from its stream, so that a killed one is counted as well.

    A `result` line has the exact cost so far. Messages after the last one are estimated from
    their tokens, once per message id, because parallel tool calls repeat it. That estimate is
    low: `output_tokens` is often only a placeholder there, and the message being written when
    the session ended is missing, as are the calls that Claude Code's own web search makes.
    On 197 real sessions it came to two thirds of the true cost.

    `before` is what a session that goes on had used already: Claude Code counts that in again.
    """
    total = Answer(None, estimated=True)
    counted: set[str] = set()
    fresh: dict[str, tuple[str, bool, dict[str, Any]]] = {}  # messages since the last result
    model = ""

    def add_tokens() -> None:
        for _, _, usage in fresh.values():
            new, written, cached = _prompt(usage)
            total.input_tokens += int(new)
            total.cache_tokens += int(written + cached)
            total.output_tokens += int(_number(usage.get("output_tokens")))

    for data in _events(lines, ("assistant", "result")):
        if data["type"] == "assistant":
            message = _table(data.get("message"))
            ident, usage = str(message.get("id")), _table(message.get("usage"))
            if ident in counted:
                continue
            main = not data.get("parent_tool_use_id")
            fresh[ident] = (str(message.get("model")), main, usage)
            if main and (context := int(sum(_prompt(usage)))):
                total.context_tokens, model = context, fresh[ident][0]
            continue
        if data.get("total_cost_usd") is None:
            continue
        # Cost and `modelUsage` cover the whole session, `num_turns` only the part since the last
        # result: a background command that ends can wake the session for another round.
        cost = _number(data.get("total_cost_usd"))
        total.cost_usd, total.estimated = max(cost - before[0], 0.0), False
        total.turns += int(_number(data.get("num_turns")))
        if models := {k: _table(v) for k, v in _table(data.get("modelUsage")).items()}:
            used = list(models.values())
            total.input_tokens = int(sum(_number(u.get("inputTokens")) for u in used))
            total.output_tokens = int(sum(_number(u.get("outputTokens")) for u in used))
            total.cache_tokens = int(
                sum(_number(u.get("cacheCreationInputTokens")) for u in used)
                + sum(_number(u.get("cacheReadInputTokens")) for u in used)
            )
            total.input_tokens = max(total.input_tokens - before[1], 0)
            total.cache_tokens = max(total.cache_tokens - before[2], 0)
            total.output_tokens = max(total.output_tokens - before[3], 0)
        else:
            add_tokens()
        for name, used_by in models.items():
            if model in (name, used_by.get("canonicalModel")):
                total.context_window = int(_number(used_by.get("contextWindow")))
        counted |= fresh.keys()
        fresh.clear()

    add_tokens()
    total.cost_usd += sum(price(name, usage) for name, _, usage in fresh.values())
    total.turns += sum(main for _, main, _ in fresh.values())
    total.estimated = total.estimated or bool(fresh)

    plan = plan_usage(lines)
    windows = {k: _table(v) for k, v in _table(plan.get("unifiedWindows")).items()}
    total.plan_used = {
        k: _number(w["utilization"]) for k, w in windows.items() if "utilization" in w
    }
    total.resets_at = _seconds(windows.get("five_hour", {}).get("resetsAt"))
    if not total.resets_at and plan.get("rateLimitType") == "five_hour":
        total.resets_at = _number(plan.get("resetsAt"))
    total.paid_credits = plan.get("isUsingOverage") is True
    return total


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


def read_answer(out: Output) -> Answer:
    """Sort what came back into an answer, a failed attempt, an outage or a job for a person."""
    if out.timed_out:
        return Answer(None, "the session ran out of time", outcome="timed_out")
    result = _result(out.text)
    if result is None:
        detail = out.text.strip()[-600:]
        if out.code == 137:  # waiting would not give the container more memory
            problem = "the session was killed, most likely for using too much memory"
            return Answer(None, problem, outcome="out_of_memory")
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
        problem = f"the session stopped early ({subtype})"
        return Answer(None, problem, cost, outcome="stopped_early")
    if result.get("is_error"):
        if re.search(r"log ?in|authenticat|api key|credit balance|oauth|not.*access", message,
                     re.I):  # fmt: skip
            raise NeedsPerson(message)
        raise Outage(message or "Claude reported an error")
    data = result.get("structured_output")
    if not isinstance(data, dict):
        return Answer(None, f"no structured answer: {message}", cost, outcome="no_answer")
    return Answer(data, "", cost, outcome="ok")
