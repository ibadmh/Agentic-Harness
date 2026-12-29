"""Sessions with a model: asking, waiting out trouble, and keeping count of what it cost."""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import re
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import usage
from .claude import Answer, NeedsPerson, Outage, Session, UsageLimit, Used, measure, read_lines
from .context import FAILURE_CHARS, save_packet, shorten_log
from .network import SandboxError
from .sandbox import Look
from .state import RUNNING, Run, write_atomic

if TYPE_CHECKING:
    from .engine import Engine


class Paused(RuntimeError):
    """The run stops here and keeps its place. `resume` carries on."""


WINDOW_SECONDS = 5 * 3600
FIND_OUT_SECONDS = 1800  # when Claude Code did not say when the window resets
NAP_SECONDS = 600

STR = {"type": "string"}
STRS = {"type": "array", "items": STR}


def object_schema(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


def ask(
    e: Engine, role: str, prompt: str, schema: dict[str, Any], name: str,
    session: Session | None = None,
) -> Answer:  # fmt: skip
    """One session, with waiting: for games to end, usage limits to reset, networks to heal.

    With a `session` that has a prompt, that earlier session goes on and gets only that prompt.
    When it breaks off, a new one starts with the full `prompt`, as it does without one.
    """
    writable = role in {"tester", "builder", "escalation"}
    waited, delay = 0.0, 60.0
    label, told = "", False
    while True:
        e.standby.wait(e.run.event)
        budget = e.run.state.budget_usd or e.cfg.run_budget_usd
        if e.run.state.spend_usd >= budget:
            raise Paused(f"estimated spend reached ${budget:g}")
        if e.paid_credits or on_paid_credits(e):
            raise Paused(
                "your plan's limit is reached and Claude is now using paid usage credits. Turn "
                "them off in Claude's usage settings, then approve the run again"
            )
        if left := window_left(e):
            if not told:
                with shared_window(e) as window:
                    used = window.used
                e.run.event("usage_pause", used=f"{used:.0%}", minutes=math.ceil(left / 60))
                told = True
            e.sleep(min(left, NAP_SECONDS))
            continue
        told = False
        if not label:
            label = unused_label(e.run, name)
            save_packet(e.run, label, session.prompt if session and session.prompt else prompt)
        e.run.event("ask", role=role, packet=label)
        e.asking = (role, label)
        log = e.run.dir / "logs" / f"{label}.json"
        start = time.monotonic()
        error: BaseException | None = None
        try:
            kept: dict[str, Any] = {"session": session} if session else {}
            text = session.prompt if session and session.prompt else prompt
            answer = e.agent.ask(e.cfg.roles[role], text, schema, log, writable=writable, **kept)
            if session:
                now = (answer.cost_usd, answer.input_tokens, answer.cache_tokens,
                       answer.output_tokens)  # fmt: skip
                answer.session = session.id
                answer.session_used = add(session.used, now)
        except BaseException as err:  # what it spent is in its log, even when it was interrupted
            error = err
            answer = measure(read_lines(log)) if log.is_file() else Answer(None)
            answer.outcome = (
                "usage_limit" if isinstance(err, UsageLimit)
                else "outage" if isinstance(err, Outage | SandboxError)
                else "no_answer" if isinstance(err, NeedsPerson)
                else "stopped_early"
            )  # fmt: skip
        answer.label, answer.seconds = label, time.monotonic() - start
        book(e, role, name, answer)
        if error is None:
            return answer
        if session:  # its transcript may end anywhere, and an id cannot be used twice
            label = "" if session.prompt else label
            session = Session(str(uuid.uuid4()), session.folder)
        if answer.cost_usd or answer.context_tokens:
            label = ""  # keep this transcript; one that was refused at once is written over

        if isinstance(error, NeedsPerson):
            raise Paused(str(error)) from error
        if isinstance(error, UsageLimit):
            # Asking again is free. It notices a limit that was reset early.
            left = error.resets_at - time.time()
            pause = min(max(left + 30, 60), NAP_SECONDS) if error.resets_at else NAP_SECONDS
            e.run.event("usage_limit", hours_left=round(max(left, 0) / 3600, 1),
                        reason=str(error)[:200])  # fmt: skip
            e.sleep(pause)
        elif isinstance(error, Outage | SandboxError):
            if e.standby.active():
                continue  # a pause for a game cut the session off
            if waited >= e.cfg.outage_hours * 3600:
                raise Paused(f"gave up waiting: {error}") from error
            e.run.event("waiting", minutes=round(delay / 60), reason=str(error)[:200])
            e.sleep(delay)
            waited += delay
            delay = min(delay * 2, 1800)
        else:
            raise error


def add(a: Used, b: Used) -> Used:
    return a[0] + b[0], a[1] + b[1], a[2] + b[2], a[3] + b[3]


def unused_label(run: Run, name: str) -> str:
    """A second approval counts attempts from 1 again. It must not write over the first one's."""
    label, n = name, 1
    while (run.dir / "logs" / f"{label}.json").exists():
        n += 1
        label = f"{name}.{n}"
    return label


def book(e: Engine, role: str, name: str, answer: Answer) -> None:
    """Count what a session used and record it, whether or not it gave an answer."""
    state = e.run.state
    state.spend_usd += answer.cost_usd
    if answer.plan_used:
        state.plan_used = answer.plan_used
    e.run.save()
    e.paid_credits = answer.paid_credits
    share_usage(e, answer)
    task = task_of(e, role, name)
    e.run.event(
        "session",
        role=role,
        label=answer.label,
        **({"task": task} if task else {}),
        model=e.cfg.roles[role].model,
        cost_usd=round(answer.cost_usd, 4),
        estimated=answer.estimated,
        seconds=round(answer.seconds),
        outcome=answer.outcome or ("no_answer" if answer.data is None else "ok"),
        input_tokens=answer.input_tokens,
        cache_tokens=answer.cache_tokens,
        output_tokens=answer.output_tokens,
        turns=answer.turns,
        context_tokens=answer.context_tokens,
        context_window=answer.context_window,
    )
    if answer.plan_used:  # such as five_hour=12%
        shares = {window: f"{used:.0%}" for window, used in answer.plan_used.items()}
        e.run.event("plan_usage", spend=round(state.spend_usd, 2), **shares)


def task_of(e: Engine, role: str, name: str) -> str:
    """The task a label belongs to. `a-1-builder` fits task `a` and also a task called `a-1`."""
    if role in {"planner", "reviewer"}:
        return ""
    fits = [t for t in e.run.state.tasks if re.search(rf"(^|-){re.escape(t.id)}(-|$)", name)]
    return max(fits, key=lambda t: (t.status == RUNNING, len(t.id))).id if fits else ""


@dataclass
class Window:
    """The plan's 5-hour window, as the last session of any run on this machine saw it."""

    used: float = 0.0
    resets_at: float = 0.0  # 0 when not known
    seen_at: float = 0.0
    paid_credits: list[str] = field(default_factory=list)  # runs that went on to paid credits


def top_folder(e: Engine) -> Path:
    """The folder of the run a person started. A child's is `<run>/children/<task id>`."""
    folder = e.run.dir
    while folder.parent.name == "children":
        folder = folder.parent.parent
    return folder


@contextlib.contextmanager
def shared_window(e: Engine) -> Iterator[Window]:
    """The window file beside the run folders, for reading and changing.

    Children are separate processes with one plan between them, so each change is made under a
    lock. A file that makes no sense is ignored: the next session reports the window again.
    """
    path = top_folder(e).parent / "usage-window.json"
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        window = Window()
        with contextlib.suppress(OSError, ValueError, TypeError, RecursionError):
            read = Window(**json.loads(path.read_text(encoding="utf-8")))
            numbers = (read.used, read.resets_at, read.seen_at)
            if (
                all(isinstance(x, int | float) and 0 <= x < 1e15 for x in numbers)
                and read.seen_at <= time.time() + 60
                and isinstance(read.paid_credits, list)
            ):
                window = read
        before = asdict(window)
        yield window
        if asdict(window) != before:
            write_atomic(path, json.dumps(asdict(window)) + "\n")


def share_usage(e: Engine, answer: Answer) -> None:
    """Tell the other processes what this session heard about the plan."""
    used = answer.plan_used.get("five_hour")
    if used is None and not answer.paid_credits:
        return
    now = time.time()
    with shared_window(e) as window:
        run = top_folder(e).name
        if answer.paid_credits and run not in window.paid_credits:
            window.paid_credits = [*window.paid_credits, run]
        if used is None:
            return
        known = window.resets_at if window.resets_at > now else 0.0
        resets = answer.resets_at or known
        if resets < known:
            return  # a long session's news, from before the window was reset
        # Within one window the share only grows, so a lower one is older news.
        window.used = max(used, window.used) if resets and resets == known else used
        window.resets_at, window.seen_at = resets, now


def window_left(e: Engine) -> float:
    """Seconds to wait before a session may start, so that some of the 5-hour window is left."""
    if e.cfg.pause_at_usage >= 1 or not getattr(e.agent, "plan", True):
        return 0.0
    now = time.time()
    with shared_window(e) as window:
        if window.used < e.cfg.pause_at_usage:
            return 0.0
        if window.resets_at:
            return max(min(window.resets_at, window.seen_at + WINDOW_SECONDS) - now, 0.0)
        left = window.seen_at + FIND_OUT_SECONDS - now
        if left <= 0:
            window.seen_at = now  # one session finds out, and the others wait for its news
        return max(left, 0.0)


def on_paid_credits(e: Engine) -> bool:
    with shared_window(e) as window:
        return top_folder(e).name in window.paid_credits


def forget_paid_credits(e: Engine) -> None:
    """Approving a run again means that a person has dealt with it."""
    with shared_window(e) as window:
        run = top_folder(e).name
        window.paid_credits = [name for name in window.paid_credits if name != run]


def ask_scout[T](e: Engine, question: Callable[[], T], otherwise: T) -> T:
    """The scout is optional: a lost connection is retried, and nothing it does stops a run."""
    for _ in range(3):
        e.standby.wait(e.run.event)
        try:
            return question()
        except TimeoutError:  # it is there but slow, and asking again would take as long
            break
        except OSError:  # a game stops Ollama, and it needs a moment to come back
            e.sleep(10)
        except Exception:
            break
    return otherwise  # `usage.note` tells why


def answer_question(e: Engine, question: str, look: Look) -> str:
    """`scout "..."` from inside a session. Kept in the log, to judge how good it is."""
    asking = e.asking
    try:
        return e.scout.answer(question, look)
    finally:
        usage.note(e, *asking)


def describe_failure(e: Engine, report: str, whole: str = "") -> str:
    """The raw end of the log always goes in; the scout's summary only comes on top.

    `whole` is the same report with more of each log, for the scout to read.
    """
    # Several failures, each already cut to its share. Another cut would drop the middle ones.
    shared = FAILURE_CHARS < len(report) <= FAILURE_CHARS * 3 // 2
    short = report.strip() if shared else shorten_log(report)
    log = whole or report
    if len(log) <= FAILURE_CHARS * 3 // 2:
        return short
    summary = ask_scout(e, lambda: e.scout.shorten(log), "")
    usage.note(e, *e.asking)
    return f"Summary by a small model, may be wrong:\n{summary}\n\n{short}" if summary else short
