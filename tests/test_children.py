import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import fake_run
import pytest
from conftest import FakeAgent, LocalSandbox, task, write

from agentic_harness import children, schedule
from agentic_harness.children import Children, run_all, scout_lock, started
from agentic_harness.claude import NeedsPerson
from agentic_harness.config import parse
from agentic_harness.engine import Engine
from agentic_harness.repo import Repo, git
from agentic_harness.schedule import megabytes, pick
from agentic_harness.scout import NoScout
from agentic_harness.sessions import Paused
from agentic_harness.standby import Standby
from agentic_harness.state import DONE, NEEDS_HUMAN, QUEUED, RUNNING, Run

# Plain asserts instead of pytest: the loop is the same, and a check takes no time.
THREE = f"""
[limits]
workers = 3
[gate]
[[gate.acceptance]]
pattern = "test_*.py"
run = "for t in {{files}}; do {sys.executable} -B $t || exit 1; done"
"""
PLENTY = 100_000.0


def ids(tasks):
    return [t.id for t in tasks]


# -- what to start next ------------------------------------------------------------------------


def test_pick_takes_ready_tasks_in_plan_order_for_the_free_slots():
    a, b, c, d, e = task("a"), task("b", "a"), task("c"), task("d"), task("e")
    assert ids(pick([a, b, c, d, e], (), 3, PLENTY, 2048)) == ["a", "c", "d"]
    a.status, c.status = DONE, RUNNING
    assert ids(pick([a, b, c, d, e], {"c"}, 3, PLENTY, 2048)) == ["b", "d"]
    assert pick([a, b, c, d, e], {"c", "d", "e"}, 3, PLENTY, 2048) == []


def test_tasks_that_touch_the_same_files_never_run_together():
    a, b, c, d = task("a"), task("b"), task("c"), task("d")
    b.files = ["a.py"]
    c.files = ["test_a.py"]
    d.files = ["./a.py/"]
    assert ids(pick([a, b, c, d], (), 4, PLENTY, 1)) == ["a"]
    assert pick([b, a], {"a"}, 4, PLENTY, 1) == []
    b.files, c.files, d.files = ["db/migrations/0004_x.py"], ["db/migrations/0004_y.py"], ["db"]
    assert ids(pick([a, b, c, d], (), 4, PLENTY, 1)) == ["a", "b"]


def test_solo_runs_alone_and_is_not_kept_waiting_by_later_tasks():
    a, s, b = task("a"), task("s"), task("b")
    s.solo = True
    assert ids(pick([a, s, b], (), 3, PLENTY, 1)) == ["a"]
    a.status = RUNNING
    assert pick([a, s, b], {"a"}, 3, PLENTY, 1) == []
    a.status = DONE
    assert ids(pick([a, s, b], (), 3, PLENTY, 1)) == ["s"]
    s.status = RUNNING
    assert pick([a, s, b], {"s"}, 3, PLENTY, 1) == []


def test_low_memory_starts_one_task_and_no_more():
    a, b, c = task("a"), task("b"), task("c")
    assert ids(pick([a, b, c], (), 3, 100, 2048)) == ["a"]
    assert pick([a, b, c], {"a"}, 3, 2047, 2048) == []
    # Room for one more now is not room for two.
    assert ids(pick([a, b, c], {"a"}, 3, 3000, 2048)) == ["b"]


def test_memory_amounts():
    assert [megabytes(x) for x in ("2g", "512m", "1.5GB", "1048576")] == [2048, 512, 1536, 1]
    assert schedule.free_memory_mb() > 0


# -- the parent's loop, with children that run inside the test --------------------------------


class Fake:
    """A child process that does all its work when it is looked at for the `looks`th time."""

    pid = 0

    def __init__(self, lab, folder):
        self.lab, self.folder, self.looks = lab, folder, lab.looks.get(folder.name, 1)
        self.code = None

    def poll(self):
        self.looks -= 1
        if self.code is None and self.looks <= 0:
            self.code = self.lab.work(self.folder)
        return self.code


class Lab:
    def __init__(self):
        self.acts, self.looks, self.crash = {}, {}, {}
        self.starts, self.agents = [], []
        self.now, self.together = set(), set()

    def spawn(self, folder):
        self.starts.append(folder.name)
        self.now.add(folder.name)
        self.together.add(frozenset(self.now))
        return Fake(self, folder)

    def work(self, folder):
        name = folder.name
        self.now.discard(name)
        if self.crash.get(name, 0) > 0:
            self.crash[name] -= 1
            (folder / "child.log").write_text("Traceback: boom\n")
            return 1
        run, repo = Run.load(folder), Repo(folder)
        agent = FakeAgent(repo.work)
        self.agents.append(agent)
        for role, act in self.acts.get(name) or usual(name):
            agent.then(role, act)
        cfg = parse((folder / "config.toml").read_text())
        engine = Engine(cfg, run, repo, LocalSandbox(repo.work), agent, NoScout(), Standby(None))
        try:
            engine.execute()
        except Paused as err:
            run.state.status, run.state.note = "paused", str(err)
            run.save()
            return 1
        return 0


def usual(name):
    test = f"from {name} import f\n\nassert f() == 1\n"
    build = write(**{name: "def f():\n    return 1\n"})
    return [("tester", write(**{f"test_{name}": test})), ("builder", build)]


@pytest.fixture
def lab(monkeypatch):
    found = Lab()
    monkeypatch.setattr(children, "spawn", found.spawn)
    monkeypatch.setattr(children, "POLL_SECONDS", 0)
    monkeypatch.setattr(children, "free_memory_mb", lambda: PLENTY)
    monkeypatch.setattr(Repo, "for_child", staticmethod(fake_run.for_child))
    return found


def by_id(engine):
    return {t.id: t for t in Run.load(engine.run.dir).state.tasks}


def test_children_build_side_by_side_and_dependents_get_their_work(make, lab):
    engine, _ = make(task("a"), task("b"), task("c", "a", "b"), config=THREE)
    engine.run.state.goal = "a goal"
    seen = []
    run_all(engine, fake_run.merge, lambda e: seen.append(e.repo.head()))
    assert frozenset("ab") in lab.together
    assert {t.status for t in by_id(engine).values()} == {DONE}
    assert {"a.py", "b.py", "c.py", "test_c.py"} <= set(engine.repo.files())
    assert seen == [by_id(engine)[x].commit for x in "abc"]
    child = Run.load(engine.run.dir / "children" / "c")
    assert child.state.parent == "r" and child.state.goal == "a goal"
    assert ids(child.state.tasks) == ["a", "b", "c"]
    assert child.recent_progress().count("Add") == 3
    assert engine.run.recent_progress().count("Add") == 3
    # Settled children keep their logs and give their space back.
    assert (child.dir / "events.jsonl").exists()
    assert not (child.dir / "work").exists() and not (child.dir / "git").exists()
    assert engine.run.state.spend_usd == 6


def test_one_child_pauses_while_the_others_finish(make, lab):
    def stop(_work):
        raise NeedsPerson("sign in again")

    engine, _ = make(task("a"), task("b"), task("c"), task("d"), config=THREE)
    lab.acts["a"] = [*usual("a")[:1], ("builder", stop)]
    lab.looks = {"b": 5, "c": 9}
    with pytest.raises(Paused, match="a: sign in again"):
        run_all(engine, fake_run.merge)
    assert [t.status for t in by_id(engine).values()] == [QUEUED, DONE, DONE, QUEUED]
    assert lab.starts == ["a", "b", "c"]
    # After the owner has seen to it, the child goes on where it was: the tests are there.
    lab.acts["a"] = usual("a")[1:]
    run_all(engine, fake_run.merge)
    assert {t.status for t in by_id(engine).values()} == {DONE}
    assert engine.run.state.spend_usd == 8


def test_a_crashed_child_is_started_again_twice_at_most(make, lab):
    engine, _ = make(task("a"), config=THREE)
    lab.crash["a"] = 2
    run_all(engine, fake_run.merge)
    assert by_id(engine)["a"].status == DONE and lab.starts == ["a"] * 3

    engine.run.state.tasks.append(task("b"))
    lab.crash["b"] = 3
    with pytest.raises(Paused, match=r"(?s)b: .*stopped 3 times.*exit code 1.*Traceback: boom"):
        run_all(engine, fake_run.merge)


def test_overlapping_tasks_never_run_together_and_solo_runs_alone(make, lab):
    b, d = task("b"), task("d")
    b.files.append("a.py")
    d.solo = True
    engine, _ = make(task("a"), b, task("c"), d, task("e"), config=THREE)
    run_all(engine, fake_run.merge)
    assert {t.status for t in by_id(engine).values()} == {DONE}
    assert not any({"a", "b"} <= group for group in lab.together)
    assert all(group == {"d"} for group in lab.together if "d" in group)


def test_failed_merge_goes_back_once_then_alone_then_to_a_person(make, lab):
    engine, _ = make(task("a"), task("b", "a"), task("c"), config=THREE)

    def merge(e, t, folder):
        if t.id == "a":
            return children.Merged(False, problem=f"conflict number {t.merge_tries + 1}")
        return fake_run.merge(e, t, folder)

    run_all(engine, merge)
    a, b, c = by_id(engine).values()
    assert [a.status, b.status, c.status] == [NEEDS_HUMAN, QUEUED, DONE]
    assert "conflict number 3" in a.note and a.solo
    assert lab.starts.count("a") == 3
    assert [h["role"] for h in a.history if h["role"] == "merge"] == ["merge", "merge"]
    assert "conflict number 1" in a.history[0]["report"]
    assert "/shared/earlier.diff" in a.history[0]["report"]
    folder = engine.run.dir / "children" / "a"
    diff = (folder / "shared" / "earlier.diff").read_text()
    assert "+++ b/a.py" in diff and "+++ b/test_a.py" in diff and "c.py" not in diff
    # The child was told, had its spending kept, and nothing was counted twice.
    assert Run.load(folder).state.tasks[-1].history[1]["role"] == "merge"
    assert engine.run.state.spend_usd == 8
    assert not (folder / "git").exists()


def test_a_real_conflict_is_repaired_on_the_latest_code(make, lab):
    engine, _ = make(task("a"), task("b"), config=THREE)
    code = "def f():\n    return 1\n"
    lab.acts["a"] = [usual("a")[0], ("builder", write(a=code, shared="A = 1\n"))]
    lab.acts["b"] = [usual("b")[0], ("builder", write(b=code, shared="B = 2\n"))]
    lab.looks["b"] = 4  # b started before a was merged, and is done after it
    merges = []

    def merge(e, t, folder):
        result = fake_run.merge(e, t, folder)
        merges.append((t.id, result.ok))
        if t.id == "b":
            lab.acts.pop("b", None)  # the second time it leaves the other file alone
        return result

    run_all(engine, merge)
    assert merges == [("a", True), ("b", False), ("b", True)] and lab.starts == ["a", "b", "b"]
    assert by_id(engine)["b"].status == DONE and by_id(engine)["b"].merge_tries == 1
    assert (engine.repo.work / "shared.py").read_text() == "A = 1\n"
    assert engine.repo._git("status", "--porcelain") == ""


def test_a_task_the_child_gives_up_is_left_for_a_person(make, lab):
    engine, _ = make(task("a"), config=THREE)
    bad = [("builder", write(a="def f():\n    return 0\n"))] * 4
    lab.acts["a"] = [usual("a")[0], *bad, ("escalation", write(a="def f():\n    return 0\n"))]
    run_all(engine, fake_run.merge)
    a = by_id(engine)["a"]
    assert a.status == NEEDS_HUMAN and a.attempts == 5 and "assert f() == 1" in a.note
    assert not (engine.repo.work / "a.py").exists()
    # Approving the run again starts it afresh.
    a = engine.run.state.tasks[0]
    a.status, a.attempts, a.note = QUEUED, 0, ""
    del lab.acts["a"]
    run_all(engine, fake_run.merge)
    assert by_id(engine)["a"].status == DONE
    assert engine.run.state.spend_usd == 8


# -- money and usage ---------------------------------------------------------------------------


def test_children_share_the_budget_and_get_more_while_there_is_some(make, lab):
    engine, _ = make(*[task(x) for x in "abcd"], config=THREE)
    engine.run.state.budget_usd = 9.0
    shares = []

    def spawn(folder, real=lab.spawn):
        shares.append((folder.name, Run.load(folder).state.budget_usd))
        return real(folder)

    children.spawn = spawn
    run_all(engine, fake_run.merge)
    assert dict(reversed(shares)) == pytest.approx({"a": 3, "b": 3, "c": 3, "d": shares[-1][1]})
    assert shares[-1][1] <= 9 - 2
    assert engine.run.state.spend_usd == 8


def test_the_last_of_the_budget(make, lab):
    engine, _ = make(*[task(x) for x in "abcd"], config=THREE)
    engine.run.state.budget_usd = 5.0
    lab.looks = {"b": 3, "c": 5}

    def rest(name):
        """What is left of the sessions: a child stopped for money goes on from its tests."""
        ready = (engine.run.dir / "children" / name / "work" / f"test_{name}.py").exists()
        return usual(name)[1:] if ready else usual(name)

    work = lab.work
    lab.work = lambda folder: (lab.acts.update({folder.name: rest(folder.name)}), work(folder))[1]
    with pytest.raises(Paused, match=r"estimated spend reached \$5$"):
        run_all(engine, fake_run.merge)
    assert 5 <= engine.run.state.spend_usd <= 5 + 3
    assert not Children(engine).left() > 0
    engine.run.state.budget_usd = 20.0  # approve --budget
    run_all(engine, fake_run.merge)
    assert {t.status for t in by_id(engine).values()} == {DONE}
    assert engine.run.state.spend_usd == 8  # no session was held twice


def test_spending_is_counted_once_over_restarts_and_usage_is_passed_on(make, lab):
    engine, _ = make(task("a"), task("b"), config=THREE)
    engine.run.state.spend_usd = 4.0
    lab.looks = {"a": 10**9}
    first = Children(engine)
    first.start(engine.run.state.tasks[0])
    folder = engine.run.dir / "children" / "a"
    child = Run.load(folder)
    child.state.spend_usd, child.state.plan_used = 2.5, {"five_hour": 0.4}
    child.save()
    children.WAIT_SECONDS, before = 0.01, children.WAIT_SECONDS
    try:
        first.wait()
        first.wait()
    finally:
        children.WAIT_SECONDS = before
    assert engine.run.state.spend_usd == 6.5
    assert engine.run.state.plan_used == {"five_hour": 0.4}
    engine.run = Run.load(engine.run.dir)
    child.state.spend_usd = 3.0
    child.save()
    again = Children(engine)
    again.recover()
    assert again.state.spend_usd == Run.load(engine.run.dir).state.spend_usd == 7.0
    assert Run.load(folder).state.plan_used == {"five_hour": 0.4}


# -- standby and the local model ---------------------------------------------------------------


def test_standby_starts_nothing_new_while_children_run(make, lab, tmp_path):
    flag = tmp_path / "game"
    waits = []

    def sleep(_seconds):
        waits.append(list(lab.starts))
        flag.unlink()

    engine, _ = make(*[task(x) for x in "abcd"], config=THREE, standby=Standby(flag, sleep))
    lab.looks = {"b": 50, "c": 50}

    def merge(e, t, folder):
        if t.id == "a":
            flag.touch()
        return fake_run.merge(e, t, folder)

    run_all(engine, merge)
    assert waits == [["a", "b", "c"]] and lab.starts[-1] == "d"


def test_questions_to_the_local_model_wait_for_each_other(tmp_path):
    child = tmp_path / "children" / "a"
    child.mkdir(parents=True)
    order = []

    def ask():
        with scout_lock(child):
            order.append("child")

    with scout_lock(tmp_path):
        t = threading.Thread(target=ask)
        t.start()
        time.sleep(0.1)
        order.append("parent")
    t.join(5)
    assert order == ["parent", "child"]


# -- restarts ----------------------------------------------------------------------------------


def test_recover_reports_finished_children_and_goes_on_with_the_others(make, lab):
    engine, _ = make(task("a"), task("b"), task("c"), config=THREE)
    lab.looks["b"] = 10**9
    first = Children(engine)
    first.start_ready(engine.run.state.tasks)
    lab.work(first.folder("a"))  # done, but the parent never heard of it
    half = Run.load(first.folder("c"))
    half.state.status = "planning"  # killed while its copy was being made
    half.save()
    (first.folder("c") / "git" / "HEAD").unlink()
    lab.starts.clear()
    engine.run = Run.load(engine.run.dir)
    again = Children(engine)
    again.recover()
    assert lab.starts == ["b"] and again.running() == {"a", "b"}
    assert [(f.task_id, f.status) for f in again.wait()] == [("a", "finished")]
    again.stop()
    lab.starts.clear()
    lab.looks.clear()
    run_all(engine, fake_run.merge)
    assert lab.starts == ["b", "c"]
    assert {t.status for t in by_id(engine).values()} == {DONE}
    assert engine.run.state.spend_usd == 6


def test_an_alert_that_a_crash_cut_off_is_sent_after_all(make, lab, monkeypatch):
    a, b, c = task("a"), task("b"), task("c")
    a.status = b.status = NEEDS_HUMAN
    b.alerted = True
    engine, _ = make(a, b, c, config=THREE)
    told = []

    def stuck(_e, t):
        told.append(t.id)
        raise OSError("Discord is down")

    monkeypatch.setattr(children.alerts, "stuck", stuck)
    run_all(engine, fake_run.merge)
    assert told == ["a"] and by_id(engine)["c"].status == DONE


def test_an_old_child_is_ended_but_never_an_unrelated_process(make, lab, tmp_path):
    engine, _ = make(task("a"), task("b"), config=THREE)
    sleepers = [subprocess.Popen(["sleep", "60"], process_group=0) for _ in range(2)]
    try:
        for name, p, start in (("a", sleepers[0], ""), ("b", sleepers[1], "x")):
            folder = engine.run.dir / "children" / name
            folder.mkdir(parents=True)
            (folder / "child.pid").write_text(f"{p.pid} {started(p.pid)}{start}")
        Children(engine).recover()
        assert sleepers[0].wait(5) == -signal.SIGTERM
        assert sleepers[1].poll() is None
    finally:
        for p in sleepers:
            p.kill()
            p.wait()


def test_removing_a_folder_copes_with_read_only_parts_and_follows_no_link(tmp_path):
    keep = tmp_path / "keep"
    keep.mkdir(mode=0o755)
    (keep / "file").touch()
    inner = tmp_path / "work" / "cache"
    inner.mkdir(parents=True)
    (inner / "x").touch()
    (inner / "link").symlink_to(keep)
    inner.chmod(0o555)
    children.remove(tmp_path / "work")
    children.remove(tmp_path / "work")
    assert not (tmp_path / "work").exists()
    assert (keep / "file").exists() and keep.stat().st_mode & 0o777 == 0o755


def test_one_worker_uses_no_children(make):
    engine, agent = make(task("a"), config=THREE.replace("workers = 3", "workers = 1"))
    for role, act in usual("a"):
        agent.then(role, act)
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.status == "finished"
    assert not (engine.run.dir / "children").exists()


# -- real processes ----------------------------------------------------------------------------


def until(true, log=None, seconds=30):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, log.read_text() if log else "took too long"
        time.sleep(0.05)


def alive(pid):
    return bool(started(pid))


def test_parent_killed_with_three_children_and_started_again(make, tmp_path):
    engine, _ = make(*[task(x) for x in "abc"], config=THREE + '\n[sandbox]\nmemory = "1m"\n')
    engine.run.state.status = "approved"
    engine.run.save()
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "hold").touch()
    log = lab / "sessions.log"
    env = {**os.environ, "LAB": str(lab), "AGENTIC_HARNESS_HOME": str(tmp_path / "home")}
    command = [sys.executable, fake_run.__file__, "parent", str(engine.run.dir)]

    def start():
        with (lab / "parent.log").open("ab") as out:
            return subprocess.Popen(command, env=env, stdout=out, stderr=out)

    parent = start()
    folders = [engine.run.dir / "children" / x for x in "abc"]
    try:
        until(lambda: log.exists() and log.read_text().count("builder") == 3, lab / "parent.log")
        pids = [int((f / "child.pid").read_text().split()[0]) for f in folders]
        containers = [int((f / "container").read_text()) for f in folders]
        assert all(map(alive, pids + containers))
        parent.kill()
        parent.wait()
        # The children notice by themselves, and take their containers with them.
        until(lambda: not any(map(alive, pids + containers)))
        (lab / "hold").unlink()
        parent = start()
        assert parent.wait(60) == 0, (lab / "parent.log").read_text()
    finally:
        parent.kill()
        parent.wait()
    state = json.loads((engine.run.dir / "run.json").read_text())
    assert [t["status"] for t in state["tasks"]] == [DONE] * 3
    # Only the sessions that were cut off were held again.
    sessions = sorted(log.read_text().split("\n")[:-1])
    assert sessions == sorted(f"{x} {r}" for x in "abc" for r in ("tester", "builder", "builder"))
    assert state["spend_usd"] == 6
    assert not list(Path(engine.run.dir).glob("children/*/container"))
    assert "a.py" in git(f"--git-dir={engine.repo.git_dir}", "ls-tree", "--name-only", "HEAD")
