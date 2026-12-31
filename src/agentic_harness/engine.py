"""The loop: the lead builds, the commands check, a reviewer looks, and problems go back.

    install -> build -> check -> review -> finished
                 ^        |         |
                 '--------+---------'  what failed, or what the review found

Where the run is gets saved before each step, so one that was cut off carries on from there. The
lead is one long session. It manages its own context; this only makes sure that what it must not
forget is in files (/brief, /notes, its own git), and brings it back when it was cut off.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import gate
from .claude import Agent, Ask, CutOff, NeedsPerson, Outage, UsageLimit, template
from .config import Config
from .meter import Meter
from .network import SandboxError
from .repo import Repo
from .sandbox import Mounts, Room, Sandbox, Watch
from .state import Run, write_atomic

STR = {"type": "string"}
QUICK_SECONDS = 600.0  # a session that broke off sooner than this got little done
QUICK_CUTS = 5  # in a row, before a person has to look
MONEY_SECONDS = 30.0  # between two looks at the transcripts, which can be long


class Paused(RuntimeError):
    """The run stops here and keeps its place. `resume` carries on."""


def object_schema(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "required": list(properties), "properties": properties,
    }  # fmt: skip


SUMMARY = object_schema(summary=STR)
FINDING = object_schema(title=STR, severity={"enum": ["blocking", "minor"]}, file=STR,
                        problem=STR, evidence=STR)  # fmt: skip
REVIEW = object_schema(summary=STR, findings={"type": "array", "items": FINDING})


class Engine:
    def __init__(
        self, cfg: Config, run: Run, repo: Repo, sandbox: Sandbox, agent: Agent, meter: Meter,
        standby: Callable[[], str] = lambda: "", sleep: Callable[[float], None] = time.sleep,
    ):  # fmt: skip
        self.cfg, self.run, self.repo, self.sandbox = cfg, run, repo, sandbox
        self.agent, self.meter, self.standby, self.sleep = agent, meter, standby, sleep
        self.room = Room(repo.work, run.dir / "deps" / "session")

    def execute(self) -> None:
        steps = {"install": self.install, "build": self.build, "check": self.check,
                 "review": self.review}  # fmt: skip
        while self.run.state.status == "running":
            steps[self.run.state.stage]()
            self.run.save()

    # -- the steps ---------------------------------------------------------------------------

    def install(self) -> None:
        """Give the session its packages and its own git. A new project may have no manifest yet."""
        s = self.run.state
        self.repo.history(self.run.dir / "session-git", s.base)
        log = self.run.dir / "logs" / "setup.log"
        first = gate.install(self.cfg, self.sandbox, self.room, log, self.watch())
        s.setup_problem = "" if first.passed else gate.Verdict([first]).report(1500)
        self.run.event("install", result=first.how)
        s.stage = "build"

    def build(self) -> None:
        s = self.run.state
        before = self.repo.tree()
        first = template(
            "build",
            checks="\n".join(f"  - `{c.run}`" for c in self.cfg.checks) or "  - none were given",
            setup="\n".join(f"  - `{c}`" for c in self.cfg.setup) or "  - nothing",
            brief=", ".join(f"`/brief/{p.name}`" for p in files(self.run.dir / "brief")),
        )
        if s.setup_problem:
            first += f"\n\nThe install fails at the moment:\n{s.setup_problem}"
        if self.cfg.writer.model:
            first += "\n\n" + template("lead")
        s.session = s.session or str(uuid.uuid4())
        self.run.save()
        mounts = Mounts(
            self.run.dir / "session-git", self.run.dir / "sessions",
            read={"/brief": self.run.dir / "brief", "/checks": self.run.dir / "checks"},
            write={"/notes": self.run.dir / "notes"},
        )  # fmt: skip
        answer, s.session = self.ask("lead", s.session, first, s.todo, SUMMARY, self.room, mounts)
        s.summary = str(answer["summary"])
        self.repo.commit(f"{'Repair' if s.todo else 'Build'} {s.id}\n\n{s.summary}")
        # Checking the same files again would fail in the same way, for as long as repairs last.
        if s.todo and s.checks and self.repo.tree() == before and not all_passed(s.checks):
            return self.finish("failed", "the lead changed nothing, and checks still fail")
        s.todo, s.stage = "", "check"

    def check(self) -> None:
        s = self.run.state
        logs = self.run.dir / "checks"
        for old in files(logs):
            old.unlink()
        verdict = gate.check(self.cfg, self.sandbox, self.repo, logs, self.watch())
        s.checks = [
            {"name": r.check.name, "how": r.how, "seconds": round(r.out.seconds),
             "passed": r.passed} for r in verdict.results
        ]  # fmt: skip
        self.run.event("checked", **{r.check.name: r.how for r in verdict.results})
        if verdict.failures:
            if s.repairs >= self.cfg.repairs:
                return self.finish("failed", f"checks still fail after {s.repairs} repairs")
            s.repairs += 1
            s.todo, s.stage = template("again", report=verdict.report()), "build"
        elif s.reviews < self.cfg.reviews:
            s.stage = "review"
        else:
            self.finish("finished")

    def review(self) -> None:
        """Fresh eyes, in the room where the checks passed. Nothing they do there is kept."""
        s = self.run.state
        room = Room(self.run.dir / "room", self.run.dir / "deps" / "room")
        if not room.work.is_dir():
            s.stage = "check"
            return
        own_git = self.run.dir / "review-git"
        self.repo.history(own_git, s.base, "HEAD")
        mounts = Mounts(own_git, self.run.dir / "sessions",
                        read={"/brief": self.run.dir / "brief"})  # fmt: skip
        earlier = "\n".join(f"- {f['title']} ({f['file']})" for f in s.findings)
        prompt = template("review", earlier=earlier or "- none")
        answer, _ = self.ask("reviewer", str(uuid.uuid4()), prompt, "", REVIEW, room, mounts)
        s.reviews += 1
        s.review = str(answer["summary"])
        found = [{**f, "round": s.reviews} for f in answer["findings"]]
        s.findings += found
        blocking = [f for f in found if f["severity"] == "blocking"]
        self.run.event("reviewed", blocking=len(blocking), minor=len(found) - len(blocking))
        if not blocking:
            return self.finish("finished")
        text = "\n\n".join(
            f"## {f['title']}\nFile: {f['file']}\n{f['problem']}\nEvidence: {f['evidence']}"
            for f in blocking
        )
        s.todo, s.stage = template("findings", findings=text), "build"

    def finish(self, status: str, note: str = "") -> None:
        s = self.run.state
        s.status, s.note = status, note
        self.run.event(status, **({"why": note} if note else {}))

    # -- asking ------------------------------------------------------------------------------

    def ask(
        self, who: str, session: str, first: str, todo: str, schema: dict[str, Any], room: Room,
        mounts: Mounts,
    ) -> tuple[dict[str, Any], str]:  # fmt: skip
        """One answer from a session, however often it is cut off on the way.

        `first` is what a new session is told, and `todo` is what one that exists is told. Returns
        the answer with the id of the session, which is a new one when the old one was lost.
        """
        cut, quick, waited, delay = "", 0, 0.0, 60.0
        while True:
            self.wait_for_plan()
            resume = self.exists(session)
            text = todo if resume and todo else first
            if resume and (cut or not todo):
                text = template("go_on", why=cut or "the harness was restarted")
                text += f"\n\n{todo}" if todo else ""
            elif not resume and who == "lead" and self.begun():
                text = f"{first}\n\n{template('taken_over')}\n\n{todo}".strip()
            label = f"{who}-{len(files(self.run.dir / 'prompts')) + 1}"
            write_atomic(self.run.dir / "prompts" / f"{label}.md", text)
            self.run.event("session", who=who, label=label, resumed=resume)
            log, start = self.run.dir / "logs" / f"{label}.json", time.monotonic()
            watch, pause = self.watch(log), 0.0
            try:
                answer = self.agent.ask(
                    Ask(text, schema, session, resume, log), room, mounts, watch
                )
                return answer, session
            except NeedsPerson as e:
                raise Paused(str(e)) from e
            except (CutOff, SandboxError) as e:
                cut, error = str(e)[:300], e
            finally:
                self.book(watch)
            self.run.event("cut_off", label=label, why=cut)
            if why := self.must_stop():
                raise Paused(why)
            quick = 0 if time.monotonic() - start > QUICK_SECONDS else quick + 1
            if quick == 0:
                waited, delay = 0.0, 60.0
            if isinstance(error, UsageLimit):
                quick, pause = 0, 600.0  # asking again is free, and notices an early reset
            elif re.search(r"no conversation|session id|too long", cut, re.I):
                session = str(uuid.uuid4())  # that one is lost; the files and the notes are not
            elif isinstance(error, Outage | SandboxError):
                if waited >= self.cfg.outage_hours * 3600:
                    raise Paused(f"gave up waiting: {cut}")
                quick, pause = 0, delay
                waited, delay = waited + delay, min(delay * 2, 1800)
            if quick >= QUICK_CUTS:
                raise Paused(f"the {who} was cut off {quick} times in a row: {cut}")
            self.sleep(pause)

    def exists(self, session: str) -> bool:
        return any((self.run.dir / "sessions").glob(f"*/{session}.jsonl"))

    def begun(self) -> bool:
        """Whether an earlier session has left something to go on from."""
        s = self.run.state
        return self.repo.tree() != self.repo.tree(s.base) or bool(files(self.run.dir / "notes"))

    # -- limits ------------------------------------------------------------------------------

    def watch(self, log: Path | None = None) -> Watch:
        """Installs and checks stop for standby and the clock. A session also stops for money."""
        tell = self.run.event
        if log is None:
            return Watch(self.standby, minutes=self.cfg.timeout_minutes, tell=tell)
        looked = 0.0

        def freeze() -> str:
            self.meter.listen(log)
            return self.standby() or self.window_full()

        def end() -> str:
            nonlocal looked
            if time.monotonic() - looked < MONEY_SECONDS:
                return ""
            looked = time.monotonic()
            return self.must_stop()

        return Watch(freeze, end, quiet_minutes=self.cfg.quiet_minutes, tell=tell)

    def window_full(self) -> str:
        used = self.meter.used("five_hour")
        return f"{used:.0%} of the 5-hour window is used" * (used >= self.cfg.pause_at_usage)

    def must_stop(self) -> str:
        budget = self.run.state.budget_usd or self.cfg.budget_usd
        spent = sum(self.meter.spend().values())
        if spent >= budget:
            return f"estimated spend is ${spent:.2f}, and the cap is ${budget:g}"
        if (used := self.meter.used("seven_day")) >= self.cfg.stop_at_week:
            return f"{used:.0%} of the plan's week is used"
        if self.meter.paid_credits:
            return "the plan's limit is reached and Claude is using paid credits"
        return ""

    def wait_for_plan(self) -> None:
        if why := self.must_stop():
            raise Paused(why)
        told = False
        while why := self.standby() or self.window_full():
            if not told:
                self.run.event(f"waits: {why}")
            told = True
            self.sleep(5)

    def book(self, watch: Watch) -> None:
        s = self.run.state
        s.spend = {k: round(v, 4) for k, v in sorted(self.meter.spend().items())}
        s.seconds += round(watch.used)
        s.frozen += round(watch.frozen)
        self.run.save()
        self.run.event("spent", dollars=round(sum(s.spend.values()), 2))


def files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if p.is_file() and not p.is_symlink())


def all_passed(checks: list[dict[str, Any]]) -> bool:
    return all(c["passed"] for c in checks)
