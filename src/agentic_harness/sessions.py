"""Sessions with a model: asking, waiting out trouble, and keeping count of what it cost."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .claude import Answer, NeedsPerson, Outage, UsageLimit
from .context import save_packet, shorten_log
from .network import SandboxError
from .sandbox import Look

if TYPE_CHECKING:
    from .engine import Engine


class Paused(RuntimeError):
    """The run stops here and keeps its place. `resume` carries on."""


STR = {"type": "string"}
STRS = {"type": "array", "items": STR}


def object_schema(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


def ask(e: Engine, role: str, prompt: str, schema: dict[str, Any], name: str) -> Answer:
    """One session, with waiting: for games to end, usage limits to reset, networks to heal."""
    save_packet(e.run, name, prompt)
    writable = role in {"tester", "builder", "escalation"}
    waited, delay = 0.0, 60.0
    while True:
        e.standby.wait(e.run.event)
        budget = e.run.state.budget_usd or e.cfg.run_budget_usd
        if e.run.state.spend_usd >= budget:
            raise Paused(f"estimated spend reached ${budget:g}")
        if e.paid_credits:
            raise Paused(
                "your plan's limit is reached and Claude is now using paid usage credits. Turn "
                "them off in Claude's usage settings, then approve the run again"
            )
        e.run.event("ask", role=role, packet=name)
        log = e.run.dir / "logs" / f"{name}.json"
        try:
            answer = e.agent.ask(e.cfg.roles[role], prompt, schema, log, writable=writable)
        except NeedsPerson as err:
            raise Paused(str(err)) from err
        except UsageLimit as err:
            # Asking again is free. It notices a limit that was reset early.
            left = err.resets_at - time.time()
            pause = min(max(left + 30, 60), 600) if err.resets_at else 600
            e.run.event("usage_limit", hours_left=round(max(left, 0) / 3600, 1),
                           reason=str(err)[:200])  # fmt: skip
            e.sleep(pause)
            continue
        except (Outage, SandboxError) as err:
            if e.standby.active():
                continue  # a pause for a game cut the session off
            if waited >= e.cfg.outage_hours * 3600:
                raise Paused(f"gave up waiting: {err}") from err
            e.run.event("waiting", minutes=round(delay / 60), reason=str(err)[:200])
            e.sleep(delay)
            waited += delay
            delay = min(delay * 2, 1800)
            continue
        e.run.state.spend_usd += answer.cost_usd
        e.run.save()
        e.paid_credits = answer.paid_credits
        if answer.plan_used:  # such as five_hour=12%
            shares = {name: f"{used:.0%}" for name, used in answer.plan_used.items()}
            e.run.event("plan_usage", spend=round(e.run.state.spend_usd, 2), **shares)
        return answer


def ask_scout[T](e: Engine, question: Callable[[], T], otherwise: T) -> T:
    """The scout is optional: a lost connection is retried, and nothing it does stops a run."""
    for _ in range(3):
        e.standby.wait(e.run.event)
        try:
            return question()
        except OSError as err:  # a game stops Ollama, and it needs a moment to come back
            reason = repr(err)
            e.sleep(10)
        except Exception as err:
            reason = repr(err)
            break
    e.run.event("scout_failed", reason=reason[:200])
    return otherwise


def answer_question(e: Engine, question: str, look: Look) -> str:
    """`scout "..."` from inside a session. Kept in the log, to judge how good it is."""
    start = time.monotonic()
    answer = e.scout.answer(question, look)
    seconds = round(time.monotonic() - start)
    with (e.run.dir / "logs" / "scout.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"question": question, "answer": answer, "s": seconds}) + "\n")
    e.run.event("scout", seconds=seconds, question=question[:100])
    return answer


def describe_failure(e: Engine, report: str) -> str:
    """The raw end of the log always goes in; the scout's summary only comes on top."""
    short = shorten_log(report)
    if len(report) <= len(short):
        return short
    summary = ask_scout(e, lambda: e.scout.shorten(report), "")
    return f"Summary by a small model, may be wrong:\n{summary}\n\n{short}" if summary else short
