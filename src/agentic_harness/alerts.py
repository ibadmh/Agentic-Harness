"""Telling a person about a task that is stuck, once, with a reason.

Each alert is a file, `<run>/alerts/<task id>-<n>.json`, saved before anything is sent. A crash,
or Discord being down, then costs a delay and not the alert. A child run saves into its parent's
folder, which is the one people look at.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import http.client
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .context import packet, shorten_log, template
from .sessions import STR, STRS, Paused, ask, object_schema
from .standby import Standby
from .state import DONE, QUEUED, Run, Task, write_atomic

if TYPE_CHECKING:
    from .engine import Engine

DIAGNOSIS_MINUTES = 5
SENDING_SECONDS = 120  # for all waiting alerts together
CONTENT_CHARS = 2000  # Discord's limit
CATEGORIES = ("test_wrong", "task_unclear", "code_bug", "environment", "missing_dependency",
              "too_big", "unknown")  # fmt: skip
DIAGNOSIS_SCHEMA = object_schema(
    cause=STR, evidence=STRS, suggestion=STR, category={"type": "string", "enum": list(CATEGORIES)}
)
SECRETS = [
    (r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", ""),
    (r"(?i)https?://[\w.]*discord(app)?\.com/api/(v\d+/)?webhooks/[^\s\"'<>]+", ""),
    (r"\bsk-ant-[\w-]+|\bsk-[\w-]{20,}", ""),
    (r"\b(AKIA|ASIA)[A-Z0-9]{16}\b", ""),
    (r"\b(gh[pousr]|github_pat)_\w{20,}", ""),
    (r"(?i)\b(bearer\s+)[\w.~+/=-]{8,}", r"\1"),
    (r"(://[^\s/:@]+:)[^\s/@]+(?=@)", r"\1"),
    (
        r"(?i)((?:password|passwd|secret|token|(?:api|access|secret)[_-]?key)[\"']?\s*"
        r"(?:=(?!=)|:)\s*)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&]+)",
        r"\1",
    ),
]


def stuck(e: Engine, task: Task) -> None:
    """A task was given up. Its `history` says what happened. This must never stop the run."""
    with harmless(e):
        if task.alerted:
            return
        hook = webhook()
        folder = alert_folder(e.run)
        folder.mkdir(exist_ok=True)
        given_up = fingerprint(json.dumps([task.attempts, task.history, task.note]))
        n = 1
        while (path := folder / f"{task.id}-{n}.json").exists():
            if json.loads(path.read_text(encoding="utf-8"))["unrecorded"] == given_up:
                break  # a crash came between saving this alert and `alerted`
            n += 1
        found = redact(facts(e, task), hook)
        alert = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "run": e.run.state.parent or e.run.state.id,
            "task": task.id,
            "title": redact(task.title, hook),
            "facts": found,
            # Either `problem`, or what the model answered: cause, evidence, suggestion, category.
            "diagnosis": {"problem": "the harness stopped before there was an answer"},
            "sent": False,
            "reason": "not tried yet",  # why it was not sent
            "refused_by": "",  # a fingerprint of the webhook that will never take this alert
            "unrecorded": given_up,  # until the task's `alerted` is saved
        }
        save(path, alert)
        task.alerted = True
        e.run.save()
        save(path, {**alert, "unrecorded": ""})
        diagnosis = redact(diagnose(e, task, found, f"{task.id}-diagnosis-{n}", hook), hook)
        with locked(folder):
            save(path, {**json.loads(path.read_text(encoding="utf-8")), "diagnosis": diagnosis})
        send_all(e, hook, new=path)


def send_waiting(e: Engine) -> None:
    """At the start of a run: send what could not be sent before."""
    with harmless(e):
        if alert_folder(e.run).is_dir() and (hook := webhook()):
            send_all(e, hook)


@contextlib.contextmanager
def harmless(e: Engine) -> Iterator[None]:
    """Nothing that goes wrong with an alert may stop the run."""
    try:
        yield
    except Exception as err:
        with contextlib.suppress(Exception):
            e.run.event("alert_failed", reason=redact(repr(err))[:200])


def webhook() -> str:
    """The Discord address, or "" when there is none. A file that cannot be read has none."""
    from . import runner

    try:
        return runner.webhook().strip()
    except Exception:
        return ""


def redact(value: Any, hook: str = "") -> Any:
    """Take secrets out of text, also inside lists and dicts.

    A safety net and not a guarantee: it knows common shapes of keys, and no others.
    """
    if isinstance(value, dict):
        return {k: redact(v, hook) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, hook) for v in value]
    if not isinstance(value, str):
        return value
    if hook:
        value = value.replace(hook, "[removed]")
    for pattern, keep in SECRETS:
        value = re.sub(pattern, keep + "[removed]", value)
    return value


# -- the facts -------------------------------------------------------------------------------


def alert_folder(run: Run) -> Path:
    if run.state.parent and run.dir.parent.name == "children":
        return run.dir.parent.parent / "alerts"
    return run.dir / "alerts"


def report(entry: dict[str, Any]) -> str:
    """What failed; after a corrected test, what still failed with the new one."""
    return str(entry.get("recheck") or entry.get("report") or "")


def facts(e: Engine, task: Task) -> dict[str, Any]:
    """What code knows for certain. History entries may lack any field."""
    # A failed merge is no attempt: the task's own work had passed.
    builds = [h for h in task.history if h.get("role") != "merge"]
    attempts: list[dict[str, Any]] = []
    for i, h in enumerate(builds, 1):
        checks = h.get("checks")
        attempts.append({
            "attempt": h.get("attempt") or i,
            "role": str(h.get("role") or ""),
            "checks": [str(c) for c in checks] if isinstance(checks, list) else [],
            "timed_out": bool(h.get("timed_out")),
            "disputed": bool(h.get("disputed")),
            "complaint": str(h.get("complaint") or "")[:500],
            "session_problem": str(h.get("problem") or "")[:300],  # such as a session cut off
            "cost_usd": cost if isinstance(cost := h.get("cost_usd"), int | float) else 0.0,
        })  # fmt: skip
    failing = [set(a["checks"]) for a in attempts]
    every_time = sorted(set.intersection(*failing)) if len(failing) > 1 else []
    known = len(failing) > 1 and all(failing)
    last = report(task.history[-1]) if task.history else ""
    return {
        "failures": len(builds) if task.history else task.attempts,
        "failed_merges": len(task.history) - len(builds),
        "attempts": attempts,
        "failed_every_time": every_time,
        "pattern": ("same" if every_time else "changing") if known else "unknown",
        "timeouts": sum(a["timed_out"] for a in attempts),
        "sessions_cut_off": sum(bool(a["session_problem"]) for a in attempts),
        "disputes": sum(a["disputed"] for a in attempts),
        "blocked": task.blocked,
        "cost_usd": round(sum(a["cost_usd"] for a in attempts), 2),
        "waiting": waiting(e.run, task),
        "last_failure": shorten_log(last or task.note),
    }


def waiting(run: Run, task: Task) -> list[str]:
    """The queued tasks that need this one, directly or through another. A child asks its parent."""
    tasks = run.state.tasks
    if run.state.parent:
        with contextlib.suppress(Exception):
            tasks = Run.load(alert_folder(run).parent).state.tasks
    held = {task.id}
    while more := {
        t.id for t in tasks if t.status != DONE and t.id not in held and held & set(t.depends_on)
    }:
        held |= more
    return [t.id for t in tasks if t.id in held - {task.id} and t.status == QUEUED]


# -- the opinion -----------------------------------------------------------------------------


def diagnose(e: Engine, task: Task, found: dict[str, Any], name: str, hook: str) -> dict[str, Any]:
    """Ask a model for the likely cause. Without an answer the alert goes out with the facts."""

    def no_wait(_seconds: float) -> None:
        raise Paused("no diagnosis: Claude is not available now")

    # `ask` waits for as long as a limit or an outage lasts. This copy of the engine will not.
    hasty = copy.copy(e)
    hasty.sleep = no_wait
    hasty.standby = Standby(e.standby.file, no_wait)
    role = e.cfg.roles["diagnoser"]
    role = replace(role, timeout_minutes=min(role.timeout_minutes, DIAGNOSIS_MINUTES))
    hasty.cfg = replace(e.cfg, roles={**e.cfg.roles, "diagnoser": role})
    try:
        if e.standby.active():
            raise Paused("no diagnosis: the harness is on standby")
        reports = [
            f"{h.get('label') or h.get('role') or 'attempt'}:\n{report(h) or 'no report'}"
            for h in task.history
        ]
        prompt = packet(
            template("diagnose"),
            [
                ("goal", e.run.state.goal),
                ("task", json.dumps(redact(task.contract(), hook), indent=1)),
                ("facts", json.dumps({**found, "last_failure": "see below"}, indent=1)),
                ("failure_reports", redact("\n\n".join(reports), hook) or found["last_failure"]),
            ],
        )
        answer = ask(hasty, "diagnoser", prompt, DIAGNOSIS_SCHEMA, name)
    except Exception as err:
        return {"problem": str(err)[:300] or type(err).__name__}
    finally:
        e.paid_credits = hasty.paid_credits
    data = answer.data or {}
    if not str(data.get("cause") or "").strip():
        return {"problem": answer.problem or "the session gave no cause"}
    evidence = data.get("evidence")
    category = data.get("category")
    return {
        "cause": str(data["cause"])[:2000],
        "evidence": [str(x)[:500] for x in evidence[:10]] if isinstance(evidence, list) else [],
        "suggestion": str(data.get("suggestion") or "")[:2000],
        "category": category if category in CATEGORIES else "unknown",
    }


# -- the message -----------------------------------------------------------------------------


def line(text: str, limit: int) -> str:
    """One line that cannot open or close a code block, cut at a word."""
    text = " ".join(text.replace("`", "'").split())
    return text if len(text) <= limit else text[: limit - 2].rsplit(" ", 1)[0] + " …"


def message(alert: dict[str, Any]) -> str:
    f, d = alert["facts"], alert["diagnosis"]
    when = alert["time"][:16].replace("T", " ")
    lines = [f"**Stuck: {alert['task']} {line(alert['title'], 100)}**",
             f"Run {line(alert['run'], 60)}, given up at {when}."]  # fmt: skip
    if f["failures"]:
        parts = [f"{f['failures']} failed attempts, about ${f['cost_usd']:.2f}"]
        if f["pattern"] == "same":
            parts.append(f"failing every time: {line(', '.join(f['failed_every_time']), 150)}")
        elif f["pattern"] == "changing":
            parts.append("no check failed every time")
        for key, text in (("timeouts", "timed out"), ("sessions_cut_off", "sessions cut off"),
                          ("disputes", "times the builder disputed a test")):  # fmt: skip
            if f[key]:
                parts.append(f"{f[key]} {text}")
        lines.append("; ".join(parts) + ".")
    elif not f["failed_merges"]:
        lines.append("It was given up before anything was built.")
    if f["failed_merges"]:
        lines.append(f"Its work passed alone. Merges that failed: {f['failed_merges']}.")
    if f["blocked"]:
        lines.append(f"The builder says it cannot be done as written: {line(f['blocked'], 150)}")
    if "cause" in d:
        lines += [f"**Likely cause** (a model's opinion, {d['category']}): {line(d['cause'], 400)}",
                  f"**Suggestion** (also an opinion): {line(d['suggestion'], 300)}"]  # fmt: skip
    else:
        lines.append(f"No diagnosis: {line(d['problem'], 150)}")
    if f["waiting"]:
        names = line(", ".join(f["waiting"]), 150)
        lines.append(f"**Waiting for it** ({len(f['waiting'])}): {names}")
    text = "\n".join(lines)
    log = f["last_failure"].replace("`", "'").strip()
    room = CONTENT_CHARS - len(text) - len("\n```\n\n```")
    if len(log) > room:  # the end says most; start it at a whole line where there is one
        log = log[-room:]
        log = log.split("\n", 1)[1] if "\n" in log[: room // 2] else log
    return f"{text}\n```\n{log}\n```" if log else text


# -- sending ---------------------------------------------------------------------------------


@contextlib.contextmanager
def locked(folder: Path) -> Iterator[None]:
    """Children share their parent's folder, and two of them must not send the same alert."""
    with (folder / ".lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def save(path: Path, alert: dict[str, Any]) -> None:
    write_atomic(path, json.dumps(alert, indent=2) + "\n")


def send_all(e: Engine, hook: str, new: Path | None = None) -> None:
    """Send the new alert, then those still waiting, until Discord cannot be reached.

    A child only sees to its own task: the others in its list are done.
    """
    mine = {t.id for t in e.run.state.tasks if t.status != DONE}
    until = time.monotonic() + SENDING_SECONDS
    folder = alert_folder(e.run)
    reachable = True
    with locked(folder):
        for path in sorted(folder.glob("*.json"), key=lambda p: (p != new, p.name)):
            alert = json.loads(path.read_text(encoding="utf-8"))
            old = alert["sent"] or alert["task"] not in mine
            if path != new and (old or alert["refused_by"] == fingerprint(hook)):
                continue
            if not alert["sent"]:
                reachable = send(e, hook, alert)
                save(path, alert)
            e.run.event("alert", id=alert["task"], sent=alert["sent"], reason=alert["reason"])
            if not hook or not reachable or time.monotonic() > until:
                return


def fingerprint(hook: str) -> str:
    return hashlib.sha256(hook.encode()).hexdigest()[:12]


def send(e: Engine, hook: str, alert: dict[str, Any]) -> bool:
    """Try up to 3 times and note the result in `alert`. False: Discord cannot take more now."""
    if not hook:
        alert["reason"] = "there is no webhook that can be read"
        return False
    if not allowed(hook):
        alert["reason"] = "the webhook is not an https address at discord.com"
        return False
    body = {"content": message(alert), "allowed_mentions": {"parse": []}}
    for n in range(3):
        pause = 2.0 * (n + 1)
        try:
            status, wait = post(hook, body)
        except (OSError, http.client.HTTPException) as err:
            alert["reason"] = redact(f"Discord could not be reached: {err!r}", hook)[:300]
        else:
            if 200 <= status < 300:
                alert.update(sent=True, reason="")
                return True
            alert["reason"] = f"Discord answered {status}"
            if status == 429:
                alert["reason"] = f"Discord asked to wait {wait:g} seconds"
                if not wait <= 30:
                    return False
                pause = wait
            elif status < 500:  # the same request will never work
                alert["refused_by"] = fingerprint(hook)
                if status == 404:
                    alert["reason"] = "the webhook was deleted (Discord answered 404)"
                return True
        if n < 2:
            e.sleep(pause)
    return False


def allowed(hook: str) -> bool:
    try:
        url = urlsplit(hook)
        return url.scheme == "https" and url.hostname in {"discord.com", "discordapp.com"}
    except ValueError:
        return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The address was checked; one that Discord's answer points to was not."""

    def redirect_request(self, *_args: Any) -> None:
        return None


def post(hook: str, body: dict[str, Any]) -> tuple[int, float]:
    """One request. Returns the status, and how many seconds Discord wants us to wait."""
    # Version 10 counts the wait in seconds. `wait=true` answers after the message is stored.
    url = hook.replace("/api/webhooks/", "/api/v10/webhooks/", 1)
    url += ("&" if "?" in url else "?") + "wait=true"
    headers = {"Content-Type": "application/json", "User-Agent": "alerts/1.0"}
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as answer:
            return answer.status, 0.0
    except urllib.error.HTTPError as err:
        with err:
            wait: Any = err.headers.get("Retry-After")
            with contextlib.suppress(ValueError, TypeError, KeyError, OSError):
                wait = json.loads(err.read(10_000))["retry_after"]
        try:
            return err.code, max(float(wait), 0.0)
        except (ValueError, TypeError):
            return err.code, 5.0
