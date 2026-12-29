"""One task from start to finish: tests, builds, retries, and giving up.

What a failed attempt leaves behind is kept in `task.history`, and the next session is told from
there. So a restart loses nothing that was already known.
"""

from __future__ import annotations

import re
import uuid
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from . import alerts, deps, testing
from .claude import Session
from .context import repair_packet, shorten_log, task_packet, writes_own_tests
from .repo import GitError
from .scout import LOG_CHARS
from .sessions import STR, Paused, ask, describe_failure, object_schema
from .state import DONE, NEEDS_HUMAN, RUNNING, Task

if TYPE_CHECKING:
    from .engine import Engine

BUILD_SCHEMA = object_schema(summary=STR, test_problem=STR, blocked=STR)
REPORT_CHARS = 2000  # of each failure, kept in the history
GONE = "The earlier files are gone. Start again from the last commit.\n\n"


def do_task(e: Engine, task: Task) -> None:
    e.standby.wait(e.run.event)
    if not task.attempts and last(task).get("role") != "merge":
        task.history, task.blocked = [], ""  # approved again: a new start
    task.status = RUNNING
    e.run.save()
    e.run.event("task", id=task.id, title=task.title)

    # A task that was given up may have left packages that the committed files do not ask for.
    if problem := deps.install(e.cfg, e.run, e.repo, e.sandbox):
        raise Paused(problem)
    if not task.tests_ready and not writes_own_tests(e.cfg, task):
        problem = testing.write_tests(e, task)
        if problem:
            return give_up(e, task, f"no usable acceptance tests: {problem}")
    if last(task).get("role") == "escalation":  # stopped just before it was given up
        return give_up(e, task, str(last(task)["report"]))

    e.undone, e.ignored = set(), e.repo.ignored()
    failure = resume(e, task)
    # `attempts` is saved, so a restart does not hand out a fresh set of retries.
    while task.status != DONE:
        # One objection can be a misreading. After two, more tries would only cost money.
        in_dispute = last(task).get("disputed") or last(task).get("undone")
        if in_dispute and task.attempts > 1 and not task.tests_corrected:
            failure = correct_tests(e, task, failure)
        elif task.attempts > e.cfg.retries or blocked_twice(task):
            task.blocked = blocked_twice(task)
            failure = attempt(e, task, "escalation", failure)
            if failure:
                return give_up(e, task, failure)
        else:
            failure = attempt(e, task, "builder", failure)


def last(task: Task) -> dict[str, Any]:
    return task.history[-1] if task.history else {}


def blocked_twice(task: Task) -> str:
    """The builder's reason, once two attempts in a row said so and failed. One can be a mistake."""
    claims = [str(h.get("blocked", "")) for h in task.history[-2:]]
    return claims[-1] if len(claims) == 2 and all(claims) else ""


def attempt(e: Engine, task: Task, role: str, failure: str) -> str:
    """One build and check. Returns the failure; none means done.

    A failed attempt's files stay in place, so the next session can repair them.
    """
    label = f"{task.id}-{task.attempts + 1}-{role}"
    prompt = task_packet("build", e.cfg, e.run, e.repo, task, briefing(task, role, failure))
    answer = ask(e, role, prompt, BUILD_SCHEMA, label, kept_session(e, task, role, failure))
    label = answer.label or label  # after a second approval it is a new one, for the checks too
    task.attempts += 1
    e.run.save()
    data = answer.data or {}
    summary = str(data.get("summary") or "")

    restored, older = testing.restore(e, task)
    e.undone |= older
    changed, failed = check(e, task, label)
    if not failed:
        if doubt := claim(data, "test_problem"):  # the reviewer and the person should know
            told = f"The builder objected to a test that its work passes: {doubt[:500]}"
            task.note = f"{task.note} {told}".strip()
        finish(e, task, changed, summary, answer.problem)
        return ""
    report = str(failed["report"])
    if restored:
        report = f"Your edits to {', '.join(restored)} were undone.\n\n{report}"
    if answer.problem:
        report = f"{unfinished(answer.problem)}\n\n{report}"
    complaint = claim(data, "test_problem")
    saved = set_aside(e)
    for entry in task.history:
        entry.pop("saved", None)  # only the newest files are ever brought back
    task.history.append({
        "attempt": task.attempts, "role": role, "label": label, **failed,
        "report": shorten_log(report, REPORT_CHARS), "problem": answer.problem,
        "disputed": bool(complaint or older), "complaint": complaint,
        "undone": sorted(e.undone), "blocked": claim(data, "blocked"),
        "cost_usd": answer.cost_usd, "summary": summary, "saved": saved,
        "session": answer.session, "session_used": answer.session_used,
        "context": answer.context_tokens,
    })  # fmt: skip
    e.run.save()
    e.run.event("attempt_failed", id=task.id, attempt=task.attempts,
                checks=",".join(failed["checks"]), timed_out=failed["timed_out"])  # fmt: skip
    return bring_back(e, task) + report


def kept_session(e: Engine, task: Task, role: str, failure: str) -> Session | None:
    """The builder's last session, to go on with, or a new one whose transcript is kept.

    Going on saves reading everything again. But each further turn pays for the whole context,
    and a full one makes mistakes, so beyond `resume_below` tokens a new session starts. The last
    try by the strongest model never goes on: it has to judge the earlier approach.
    """
    if not e.cfg.resume_below or role != "builder":
        return None
    folder, entry = e.run.dir / "sessions" / task.id, last(task)
    folder.mkdir(parents=True, exist_ok=True)
    ident = str(entry.get("session") or "")
    goes_on = (
        entry.get("role") == role
        and 0 < entry.get("context", 0) < e.cfg.resume_below
        and not failure.startswith(GONE)
        and ident
        and any(folder.glob(f"*/{ident}.jsonl"))
    )
    if goes_on:
        used = entry["session_used"]  # a list after a restart
        return Session(ident, folder, repair_packet(failure), (used[0], used[1], used[2], used[3]))
    return Session(str(uuid.uuid4()), folder)


def claim(data: dict[str, Any], name: str) -> str:
    text = str(data.get(name) or "").strip()
    return "" if text.lower().rstrip(".") in {"none", "n/a", "no"} else text


def unfinished(problem: str) -> str:
    return f"The last session ended without an answer: {problem}. Its work may be half done."


def check(e: Engine, task: Task, label: str) -> tuple[list[str], dict[str, Any]]:
    """Judge the files as they are. Returns what changed, and what failed if anything did."""
    problem = deps.install(e.cfg, e.run, e.repo, e.sandbox)
    if problem:
        return [], {"checks": ["setup"], "timed_out": False, "report": problem}
    changed = e.repo.stage()
    own = writes_own_tests(e.cfg, task)
    if own and (fault := testing.unusable(e, task, task.acceptance)[1]):
        return changed, {"checks": ["tests"], "timed_out": False, "report": fault}
    verdict = e.gate.check(task, label, changed)
    e.repo.tidy()
    if verdict.passed:
        fault = prove(e, task, label, verdict.own_seconds) if own else ""
        if fault and not any(h.get("unproven") for h in task.history):
            return changed, {
                "checks": ["proof"], "timed_out": False, "unproven": True,
                "report": f"Every check passed, but: {fault}\n{testing.REPAIR}",
            }  # fmt: skip
        if fault:  # sent back once already; the feature may have existed before
            task.note = fault
            e.run.event("tests_never_failed", id=task.id, why=fault)
        return changed, {}
    return changed, {
        "checks": verdict.names(),
        "timed_out": verdict.timed_out,
        "report": describe_failure(e, verdict.report(), verdict.report(limit=LOG_CHARS)),
    }


def prove(e: Engine, task: Task, label: str, seconds: float) -> str:
    """Run the builder's own tests alone on the code from before the task, where they must fail.

    They took `seconds` when they passed. One that needs three times as long is not going to pass
    any more, so it is stopped and counts as failed. On `notes`, 42 browser tests waited 14
    minutes for pages that did not exist yet.

    Returns which did not fail. The work is staged again afterwards, exactly as the gate saw it.
    """
    tree, _ = e.repo.set_aside()
    e.repo.put_back(task.acceptance, tree)
    limit = min(max(1.0, seconds * 3 / 60), e.cfg.gate_timeout_minutes)
    fault = testing.never_failed(e, task, f"{label}-before", limit)
    e.repo.discard()
    e.repo.load(tree)
    return fault


def finish(e: Engine, task: Task, changed: list[str], summary: str, problem: str) -> None:
    summary = summary or f"({problem}; checks passed)"
    hidden = e.repo.ignored_new(e.ignored)
    task.commit = e.repo.commit(f"{task.id}: {task.title}\n\n{summary}")
    task.status, task.blocked, task.tests_ready = DONE, "", True
    outside = [f for f in changed if f not in task.files and f not in task.acceptance]
    # The note may already say that the tests were never seen to fail.
    notes = [task.note, f"Also changed: {', '.join(outside)}" if outside else ""]
    if hidden:
        names = ", ".join(hidden[:5]) + (f" and {len(hidden) - 5} more" if hidden[5:] else "")
        notes.append(f"Git ignores these new files, so they are not in the result: {names}")
    task.note = " ".join(n for n in notes if n)
    e.run.add_progress(f"{task.id} {task.title}: {' '.join(summary.split())}")
    e.run.save()
    e.run.event("done", id=task.id, attempts=task.attempts, commit=task.commit[:8])


def briefing(task: Task, role: str, failure: str) -> str:
    """The last failure, after a line about each attempt when there were more."""
    tries = [one_line(h) for h in task.history if h["role"] != "merge"]
    if role == "escalation":
        intro = (
            "Earlier sessions failed at this task. What they left in the folder may be wrong, so "
            "judge their approach before you build on it."
        )
    elif len(tries) > 1:
        intro = "Attempts so far:"
    else:
        return failure
    return "\n".join([intro, *tries]) + f"\n\n{failure}"


def one_line(entry: dict[str, Any]) -> str:
    parts = [f"{', '.join(entry['checks'])} failed"]
    if entry["timed_out"]:
        parts.append("a check ran out of time")
    if entry.get("problem"):
        parts.append(entry["problem"])
    for name, what in (
        ("complaint", "it objected to a test"),
        ("blocked", "it said the task cannot be done"),
        ("summary", "it reported"),
    ):
        if entry.get(name):
            parts.append(f"{what}: {entry[name][:300]}")
    return f"- attempt {entry['attempt']}: " + "; ".join(" ".join(p.split()) for p in parts)


# Keeping the work


def set_aside(e: Engine) -> tuple[str, list[str]]:
    """Save the uncommitted work and leave the folder clean.

    When a session swapped a folder for a link, the folder's files count as deleted. Deleting
    them again in `bring_back` would follow the link out of the folder, so they are left out.
    """
    e.repo.stage()
    there = set(e.repo.files())
    tree, changed = e.repo.set_aside()
    return tree, [
        p
        for p in changed
        if p in there or not any(str(up) in there for up in PurePosixPath(p).parents)
    ]


def bring_back(e: Engine, task: Task) -> str:
    """Put the last attempt's files back. Returns a line for the builder if that fails."""
    tree, changed = last(task).get("saved") or ("", [])
    fixed = [] if writes_own_tests(e.cfg, task) else task.acceptance
    try:
        e.repo.bring_back((tree, changed), keep=fixed + task.borrowed)
        return ""
    except (GitError, OSError):
        e.repo.discard()
        return GONE


def resume(e: Engine, task: Task) -> str:
    """After a restart: the last failure, with the files that belong to it back in place."""
    entry = last(task)
    if not entry:
        lost = "Earlier work on this task, and what failed in it, was lost in a restart."
        return lost if task.attempts else ""
    if entry["role"] == "merge":
        return str(entry["report"])
    if entry.get("recheck") == "":  # stopped between the correction and its check
        return recheck(e, task)
    e.undone = set(entry.get("undone", []))
    where = (
        bring_back(e, task)
        or f"After a restart, the files are as attempt {entry['attempt']} left them.\n\n"
    )
    return where + str(entry.get("recheck") or entry["report"])


# Tests in dispute


def correct_tests(e: Engine, task: Task, failure: str) -> str:
    """The builder says a test contradicts the task. The tester may correct it, once.

    It can also be an older test, for example one that lists every field of an answer that this
    task has to add a field to. Returns what the kept work fails now; nothing means done.
    """
    entry = last(task)
    complaint = entry.get("complaint", "")
    e.repo.discard()
    in_dispute = named(complaint, testing.older_tests(e, task)) | e.undone
    if not task.borrowed:  # else a restart cut the correction off, and this is known
        task.borrowed_from = e.repo.head()
    task.borrowed = sorted(in_dispute - set(task.acceptance))
    e.run.save()
    e.run.event("tests_disputed", id=task.id, older=",".join(task.borrowed) or "none")
    why = complaint or "It changed older tests without saying why. The edits were undone."
    objection = f"The builder objects:\n{why}\n\n{failure}"
    if task.borrowed:
        objection = (
            f"These older tests are in dispute: {', '.join(task.borrowed)}. You may edit them "
            "too, but only where they forbid something this task asks for. Keep everything else "
            f"they check.\n\n{objection}"
        )
    if writes_own_tests(e.cfg, task):
        fix_own_tests(e, task)
    before = e.repo.head()
    problem = testing.write_tests(e, task, objection)
    task.tests_corrected, e.undone = True, set()
    if e.repo.diff(before, stat=True).strip():
        entry["recheck"] = ""  # until it has run
        e.run.save()
        return recheck(e, task)
    result = f"could not correct the tests ({problem})" if problem else "left the tests as they are"
    report = f"After the objection, the tester {result}.\n\n{failure}"
    entry["recheck"] = shorten_log(report, REPORT_CHARS)
    e.run.save()
    return bring_back(e, task) + report


def fix_own_tests(e: Engine, task: Task) -> None:
    """Commit the tests the builder wrote itself, so that a dispute is about the older ones only.

    Unusable ones stay in the folder, and the session that corrects the older tests writes them.
    """
    tree, changed = last(task).get("saved") or ("", [])
    try:
        e.repo.bring_back((tree, [p for p in changed if p in task.acceptance]), keep=[])
    except (GitError, OSError):
        return e.repo.discard()
    e.repo.stage()
    if not testing.unusable(e, task, task.acceptance)[1]:
        e.repo.commit(f"{task.id}: acceptance tests\n\n{task.title}")
        task.tests_ready = True
        e.run.save()


def named(complaint: str, paths: set[str]) -> set[str]:
    """The files a complaint mentions, by path or by name alone."""
    found: set[str] = set()
    for word in re.split(r"[\s`'\"(),:;*]+", complaint):
        word = word.removeprefix("./").rstrip(".")
        if word in paths:
            found.add(word)
        elif word:
            found |= {p for p in paths if p.endswith(f"/{word}") or word.endswith(f"/{p}")}
    return found


def recheck(e: Engine, task: Task) -> str:
    """The failure so far came from the old test, so check the kept work with the corrected one.

    A builder shown the old failure could break good code to satisfy a test that is gone.
    """
    entry = last(task)
    gone = bring_back(e, task)
    changed, failed = check(e, task, f"{entry['label']}-recheck")
    if not failed:
        finish(e, task, changed, entry.get("summary", ""), entry.get("problem", ""))
        return ""
    report = gone + (
        "After the objection the tests were corrected. This is what the files in the folder "
        f"give with the corrected tests.\n\n{failed['report']}"
    )
    if entry.get("problem"):
        report = f"{unfinished(entry['problem'])}\n\n{report}"
    entry["recheck"] = shorten_log(report, REPORT_CHARS)
    e.run.save()
    return report


# Giving up


def give_up(e: Engine, task: Task, reason: str) -> None:
    e.repo.discard()
    if task.tests_ready:
        # Left in place, these failing tests would fail every task that comes after.
        e.repo.remove(task.acceptance)
        if task.borrowed:
            e.repo.put_back(task.borrowed, task.borrowed_from)
        e.repo.commit(f"{task.id}: set its tests aside, the task needs a person")
        task.tests_ready = task.tests_corrected = False
        task.borrowed = []
    if complaint := last(task).get("complaint"):
        reason = f"Test may be wrong: {complaint}\n{reason}"
    if blocked := blocked_twice(task) or task.blocked:
        reason = f"The builder says this cannot be done as written: {blocked}\n{reason}"
    task.blocked = blocked
    task.status = NEEDS_HUMAN
    task.note = reason[:4000]
    e.run.save()
    e.run.event("needs_human", id=task.id)
    try:
        alerts.stuck(e, task)
    except Exception as err:  # telling a person must never stop the run
        e.run.event("alert_failed", id=task.id, reason=repr(err)[:200])
