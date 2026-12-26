"""The run itself: a small state machine around the models.

For each task:  write its tests -> build -> check -> commit
                             ^        |
                             '--fail--'  up to `retries` times, then one try by a stronger model,
                                         then the task is left for a person

The models propose. This file decides what happens next, and only the gate decides what passes.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from .claude import Agent, Answer, NeedsPerson, Outage, UsageLimit
from .config import Config
from .context import packet, rules, save_packet, shorten_log, task_packet, template
from .gate import Gate
from .repo import Repo
from .sandbox import Look, Sandbox, SandboxError
from .scout import Scout
from .standby import Standby
from .state import (
    DONE,
    NEEDS_HUMAN,
    QUEUED,
    RUNNING,
    PlanError,
    Run,
    Task,
    check_plan,
    write_atomic,
)

STR = {"type": "string"}
STRS = {"type": "array", "items": STR}


def _object(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


PLAN_SCHEMA = _object(
    goal=STR,
    differences=STRS,
    tasks={
        "type": "array",
        "items": _object(
            id=STR, title=STR, description=STR, depends_on=STRS, files=STRS, interface=STR,
            acceptance=STRS, criteria=STRS, must_not=STRS,
        ),
    },
)  # fmt: skip
TESTS_SCHEMA = _object(summary=STR)
BUILD_SCHEMA = _object(summary=STR, test_problem=STR)
REVIEW_SCHEMA = _object(
    summary=STR,
    findings={
        "type": "array",
        "items": _object(
            title=STR,
            severity={"type": "string", "enum": ["blocking", "minor"]},
            file=STR,
            problem=STR,
            how_to_test=STR,
        ),
    },
)


class Paused(RuntimeError):
    """The run stops here and keeps its place. `resume` carries on."""


class Engine:
    def __init__(
        self,
        cfg: Config,
        run: Run,
        repo: Repo,
        sandbox: Sandbox,
        agent: Agent,
        scout: Scout,
        standby: Standby,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cfg, self.run, self.repo = cfg, run, repo
        self.agent, self.scout, self.standby, self.sleep = agent, scout, standby, sleep
        self.gate = Gate(cfg, run, repo, sandbox)
        self.paid_credits = False
        self.undone: set[str] = set()  # older tests the current task's builder tried to change

    # -- talking to models -------------------------------------------------------------------

    def ask(self, role: str, prompt: str, schema: dict[str, Any], name: str) -> Answer:
        """One session, with waiting: for games to end, usage limits to reset, networks to heal."""
        save_packet(self.run, name, prompt)
        writable = role in {"tester", "builder", "escalation"}
        waited, delay = 0.0, 60.0
        while True:
            self.standby.wait(self.run.event)
            if self.run.state.spend_usd >= self.cfg.run_budget_usd:
                raise Paused(f"estimated spend reached ${self.cfg.run_budget_usd:g}")
            if self.paid_credits:
                raise Paused(
                    "your plan's limit is reached and Claude is now using paid usage credits. Turn "
                    "them off in Claude's usage settings, then approve the run again"
                )
            self.run.event("ask", role=role, packet=name)
            log = self.run.dir / "logs" / f"{name}.json"
            try:
                answer = self.agent.ask(
                    self.cfg.roles[role], prompt, schema, log, writable=writable
                )
            except NeedsPerson as e:
                raise Paused(str(e)) from e
            except UsageLimit as e:
                # Asking again is free. It notices a limit that was reset early.
                left = e.resets_at - time.time()
                pause = min(max(left + 30, 60), 600) if e.resets_at else 600
                self.run.event("usage_limit", hours_left=round(max(left, 0) / 3600, 1),
                               reason=str(e)[:200])  # fmt: skip
                self.sleep(pause)
                continue
            except (Outage, SandboxError) as e:
                if self.standby.active():
                    continue  # a pause for a game cut the session off
                if waited >= self.cfg.outage_hours * 3600:
                    raise Paused(f"gave up waiting: {e}") from e
                self.run.event("waiting", minutes=round(delay / 60), reason=str(e)[:200])
                self.sleep(delay)
                waited += delay
                delay = min(delay * 2, 1800)
                continue
            self.run.state.spend_usd += answer.cost_usd
            self.run.save()
            self.paid_credits = answer.paid_credits
            if answer.plan_used:  # such as five_hour=12%
                shares = {name: f"{used:.0%}" for name, used in answer.plan_used.items()}
                self.run.event("plan_usage", spend=round(self.run.state.spend_usd, 2), **shares)
            return answer

    def ask_scout[T](self, question: Callable[[], T], otherwise: T) -> T:
        """The scout is optional: a lost connection is retried, and nothing it does stops a run."""
        for _ in range(3):
            self.standby.wait(self.run.event)
            try:
                return question()
            except OSError as e:  # a game stops Ollama, and it needs a moment to come back
                reason = repr(e)
                self.sleep(10)
            except Exception as e:
                reason = repr(e)
                break
        self.run.event("scout_failed", reason=reason[:200])
        return otherwise

    def answer_question(self, question: str, look: Look) -> str:
        """`scout "..."` from inside a session. Kept in the log, to judge how good it is."""
        start = time.monotonic()
        answer = self.scout.answer(question, look)
        seconds = round(time.monotonic() - start)
        with (self.run.dir / "logs" / "scout.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"question": question, "answer": answer, "s": seconds}) + "\n")
        self.run.event("scout", seconds=seconds, question=question[:100])
        return answer

    def describe_failure(self, report: str) -> str:
        """The raw end of the log always goes in; the scout's summary only comes on top."""
        short = shorten_log(report)
        if len(report) <= len(short):
            return short
        summary = self.ask_scout(lambda: self.scout.shorten(report), "")
        return (
            f"Summary by a small model, may be wrong:\n{summary}\n\n{short}" if summary else short
        )

    # -- planning ----------------------------------------------------------------------------

    def plan(self, tries: int = 3) -> list[str]:
        """Turn the design into tasks. Returns where the repo and the design disagree."""
        patterns = [a.pattern for a in self.cfg.acceptance]
        instructions = template("plan", patterns=", ".join(patterns), memory=self.cfg.memory)
        problem = ""
        for n in range(tries):
            prompt = packet(
                instructions,
                [
                    ("project_rules", rules(self.repo)),
                    ("design", self.run.design),
                    ("previous_plan_rejected", problem),
                ],
            )
            answer = self.ask("planner", prompt, PLAN_SCHEMA, f"plan-{n + 1}")
            if answer.data is None:
                problem = answer.problem
                continue
            tasks = [Task(**t) for t in answer.data["tasks"]]
            try:
                check_plan(tasks, patterns)
            except PlanError as e:
                problem = str(e)
                self.run.event("plan_rejected", reason=problem)
                continue
            self.run.state.goal = answer.data["goal"]
            self.run.state.tasks = tasks
            self.run.state.status = "planned"
            self.run.save()
            self.run.event("planned", tasks=len(tasks))
            return list(answer.data["differences"])
        raise Paused(f"no usable plan after {tries} tries: {problem}")

    # -- running -----------------------------------------------------------------------------

    def execute(self) -> None:
        state = self.run.state
        state.status, state.note = "approved", ""
        cut = self.run.requeue_interrupted()
        if cut:
            self.run.event("recovered", tasks=",".join(cut))
        self.repo.discard()
        self.standby.wait(self.run.event)
        problem = self.gate.install()
        if problem:
            raise Paused(problem)
        self.gate.baseline()
        while True:
            while task := self.run.next_task():
                self.do_task(task)
            if not self.review():
                break
        state.status = "finished"
        self.run.save()
        done = sum(t.status == DONE for t in state.tasks)
        left = len(state.tasks) - done + len(state.open_findings)
        self.run.event("finished", done=done, left_for_you=left)

    def do_task(self, task: Task) -> None:
        self.standby.wait(self.run.event)
        task.status = RUNNING
        self.run.save()
        self.run.event("task", id=task.id, title=task.title)

        if not task.tests_ready:
            problem = self.write_tests(task)
            if problem:
                return self.give_up(task, f"no usable acceptance tests: {problem}")

        failure, complaint = "", ""
        self.undone = set()
        # `attempts` is saved, so a restart does not hand out a fresh set of retries.
        while task.attempts <= self.cfg.retries:
            failure, complaint = self.attempt(task, "builder", failure)
            if not failure:
                return
            # One objection can be a misreading. After two, more tries would only cost money.
            disputed = complaint or self.undone
            if disputed and task.attempts > 1 and not task.tests_corrected:
                self.correct_tests(task, complaint, failure)
        failure, complaint = self.attempt(task, "escalation", failure)
        if failure:
            note = f"Test may be wrong: {complaint}\n" if complaint else ""
            self.give_up(task, note + failure)

    def correct_tests(self, task: Task, complaint: str, failure: str) -> None:
        """The builder says a test contradicts the task. The tester may correct it, once.

        It can also be an older task's test, for example one that lists every field of an answer
        that this task has to add a field to.
        """
        task.tests_corrected = True
        older = {p for t in self.run.state.tasks for p in t.acceptance} - set(task.acceptance)
        task.borrowed = sorted(
            p for p in older if p in self.undone or PurePosixPath(p).name in complaint
        )
        task.borrowed_from = self.repo.head()
        self.run.save()
        self.run.event("tests_disputed", id=task.id, older=",".join(task.borrowed) or "none")
        why = complaint or "It changed older tests without saying why. The edits were undone."
        objection = f"The builder objects:\n{why}\n\n{failure}"
        if task.borrowed:
            objection = (
                f"These tests of finished tasks are in dispute: {', '.join(task.borrowed)}. You "
                "may edit them too, but only where they forbid something this task asks for. Keep "
                f"everything else they check.\n\n{objection}"
            )
        saved = self.repo.set_aside()
        self.write_tests(task, objection)
        self.repo.bring_back(saved, keep=task.acceptance + task.borrowed)

    def write_tests(self, task: Task, objection: str = "") -> str:
        """Have the tests written and commit them alone, before any code. Returns a problem."""
        problem = objection
        for n in range(2):
            prompt = task_packet("tests", self.cfg, self.run, self.repo, task, problem)
            name = f"{task.id}-tests-{'fix' if objection else n + 1}"
            answer = self.ask("tester", prompt, TESTS_SCHEMA, name)
            changed = self.repo.stage()
            extra = [f for f in changed if f not in task.acceptance + task.borrowed]
            if extra:
                self.repo.unstage(extra)
            missing = [
                f for f in task.acceptance + task.borrowed if not (self.repo.work / f).is_file()
            ]
            if answer.data is not None and not missing:
                self.repo.commit(f"{task.id}: acceptance tests\n\n{task.title}")
                task.tests_ready = True
                self.run.save()
                return ""
            self.repo.discard()
            problem = answer.problem or f"these files were not created: {', '.join(missing)}"
            if objection:
                break
        return problem

    def attempt(self, task: Task, role: str, failure: str) -> tuple[str, str]:
        """One build and check. Returns (failure, complaint about the tests); no failure = done.

        A failed attempt's files stay in place, so the next session can repair them.
        """
        label = f"{task.id}-{task.attempts + 1}-{role}"
        prompt = task_packet("build", self.cfg, self.run, self.repo, task, failure)
        answer = self.ask(role, prompt, BUILD_SCHEMA, label)
        task.attempts += 1
        self.run.save()
        complaint = str((answer.data or {}).get("test_problem", "")).strip()
        if complaint.lower().rstrip(".") in {"none", "n/a", "no"}:
            complaint = ""

        # A task may change an older test only when its approved `files` name that test, for
        # example because the review found the mistake in the test itself.
        older = {p for t in self.run.state.tasks for p in t.acceptance} - set(task.acceptance)
        restored = self.repo.restore([*task.acceptance, *sorted(older - set(task.files))])
        self.undone |= set(restored) & older
        problem = self.gate.install()
        if problem:
            return self.failed(task, problem, restored), complaint
        changed = self.repo.stage()
        verdict = self.gate.check(task, label)
        self.repo.tidy()
        if not verdict.passed:
            report = self.describe_failure(verdict.report())
            return self.failed(task, report, restored), complaint

        summary = str((answer.data or {}).get("summary") or f"({answer.problem}; checks passed)")
        task.commit = self.repo.commit(f"{task.id}: {task.title}\n\n{summary}")
        task.status = DONE
        outside = [f for f in changed if f not in task.files and f not in task.acceptance]
        task.note = f"Also changed: {', '.join(outside)}" if outside else ""
        self.run.add_progress(f"{task.id} {task.title}: {' '.join(summary.split())}")
        self.run.save()
        self.run.event("done", id=task.id, attempts=task.attempts, commit=task.commit[:8])
        return "", ""

    def failed(self, task: Task, report: str, restored: list[str]) -> str:
        self.run.event("attempt_failed", id=task.id, attempt=task.attempts)
        if restored:
            report = f"Your edits to {', '.join(restored)} were undone.\n\n{report}"
        return report

    def give_up(self, task: Task, reason: str) -> None:
        self.repo.discard()
        if task.tests_ready:
            # Left in place, these failing tests would fail every task that comes after.
            self.repo.remove(task.acceptance)
            if task.borrowed:
                self.repo.put_back(task.borrowed, task.borrowed_from)
            self.repo.commit(f"{task.id}: set its tests aside, the task needs a person")
            task.tests_ready = task.tests_corrected = False
            task.borrowed = []
        task.status = NEEDS_HUMAN
        task.note = reason[:4000]
        self.run.save()
        self.run.event("needs_human", id=task.id)

    # -- review ------------------------------------------------------------------------------

    def review(self) -> bool:
        """Review the whole branch. Returns True when it added tasks to work on."""
        state = self.run.state
        if state.reviewed or not any(t.status == DONE for t in state.tasks):
            return False
        # The reviewer's container sees work/ and deps/, so the diff goes into deps/.
        # write_atomic replaces the name, so a symlink planted there is not followed.
        write_atomic(self.run.dir / "deps" / "branch.diff", self.repo.diff(state.base))
        unfinished = [
            {"id": t.id, "title": t.title, "status": t.status}
            for t in state.tasks
            if t.status != DONE
        ]
        prompt = packet(
            template("review", diff="/deps/branch.diff"),
            [
                ("project_rules", rules(self.repo)),
                ("design", self.run.design),
                ("changed_files", self.repo.diff(state.base, stat=True)[-8000:]),
                ("unfinished_tasks", json.dumps(unfinished, indent=1) if unfinished else ""),
            ],
        )
        n = state.review_round + 1
        answer = self.ask("reviewer", prompt, REVIEW_SCHEMA, f"review-{n}")
        if answer.data is None:
            state.note = f"The review did not finish: {answer.problem}"
            state.reviewed = True
            self.run.save()
            return False
        (self.run.dir / f"review-{n}.json").write_text(json.dumps(answer.data, indent=2))
        blocking = [f for f in answer.data["findings"] if f["severity"] == "blocking"]
        self.run.event("reviewed", blocking=len(blocking), all=len(answer.data["findings"]))
        if blocking and state.review_round < self.cfg.review_rounds:
            state.review_round = n
            state.tasks += [self.fix_task(n, i, f) for i, f in enumerate(blocking, 1)]
            self.run.save()
            return True
        state.open_findings = [f"{f['title']} ({f['file']})" for f in blocking]
        state.reviewed = True
        self.run.save()
        return False

    def fix_task(self, n: int, i: int, finding: dict[str, str]) -> Task:
        """A blocking finding becomes a normal task, with a test that shows the problem first."""
        ident, name = f"R{n}-{i:02d}", f"review_{n}_{i:02d}"
        # Put the new test beside an existing one, in the same language as the faulty file.
        known = [p for t in self.run.state.tasks for p in t.acceptance]
        suffix = PurePosixPath(finding["file"]).suffix
        beside = PurePosixPath(next((p for p in known if p.endswith(suffix)), known[0]))
        stem, _, rest = beside.name.partition(".")
        test = beside.with_name(f"{'test_' if stem.startswith('test_') else ''}{name}.{rest}")
        return Task(
            id=ident,
            title=finding["title"],
            description=f"A review found this problem in {finding['file']}: {finding['problem']}",
            files=[finding["file"]] if finding["file"] else [],
            acceptance=[str(test)],
            criteria=[finding["how_to_test"]],
            status=QUEUED,
        )
