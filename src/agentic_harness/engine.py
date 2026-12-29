"""The run itself: a small state machine around the models.

For each task:  write its tests -> build -> check -> commit
                             ^        |
                             '--fail--'  up to `retries` times, then one try by a stronger model,
                                         then the task is left for a person

The models propose. This file decides what happens next, and only the gate decides what passes.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from . import alerts, children, deps, merge
from .attempts import do_task
from .claude import Agent
from .config import Config
from .gate import Gate
from .repo import Repo
from .review import due, review
from .sandbox import Sandbox
from .scout import Scout
from .sessions import Paused, forget_paid_credits
from .standby import Standby
from .state import DONE, RUNNING, Run


class Engine:
    """What one run needs, in one place. The steps are functions that take it as `e`."""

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
        self.sandbox = sandbox
        self.agent, self.scout, self.standby, self.sleep = agent, scout, standby, sleep
        self.gate = Gate(cfg, run, repo, sandbox)
        self.paid_credits = False
        self.asking = ("", "")  # role and name of the latest session, for the scout's log
        self.undone: set[str] = set()  # older tests the current task's builder tried to change
        self.ignored: list[str] = []  # files that git ignored already when the task started

    def execute(self) -> None:
        state = self.run.state
        state.status, state.note = "approved", ""
        if not state.parent:
            forget_paid_credits(self)
            alerts.send_waiting(self)
        merge.clean_up(self)
        cut = self.run.requeue_interrupted()
        if cut:
            self.run.event("recovered", tasks=",".join(cut))
        self.standby.wait(self.run.event)
        problem = deps.install(self.cfg, self.run, self.repo, self.sandbox)
        if problem:
            raise Paused(problem)
        self.gate.baseline()
        while True:
            if self.cfg.workers > 1 and not state.parent:
                children.run_all(self, merge.merge, Engine.milestone)
            while task := self.run.next_task():
                do_task(self, task)
                self.milestone()
            if self.run.state.parent or not review(self):
                break
        state.status = "finished"
        self.run.save()
        done = sum(t.status == DONE for t in state.tasks)
        left = len(state.tasks) - done + len(state.open_findings)
        self.run.event("finished", done=done, left_for_you=left)

    def milestone(self) -> None:
        """A review on the way, when enough is finished and there is more to build."""
        going = any(t.status == RUNNING for t in self.run.state.tasks)
        if due(self) and (going or self.run.next_task()):
            review(self, milestone=True)
