"""Retries: what the next session is told, what a restart keeps, and when a task is given up."""

import json
import os
import shutil

import pytest
from conftest import CONFIG, task, write
from test_engine import BAD_A, GOOD_A, TEST_A, TEST_B

from agentic_harness import alerts, app, testing
from agentic_harness.claude import Answer
from agentic_harness.config import parse
from agentic_harness.context import task_packet
from agentic_harness.engine import Engine
from agentic_harness.sandbox import Output
from agentic_harness.state import DONE, NEEDS_HUMAN, Run

WRONG_TEST = TEST_A.replace("== 1", "== 9")


def saying(act, **answer):
    """A session that changes files and then answers with these fields."""
    return lambda work: (act(work), answer)[1]


def cut_off(act, problem="the session ran out of time"):
    return lambda work: (act(work), Answer(None, problem, 0.5))[1]


def crash(_work):
    raise KeyboardInterrupt


def restarted(engine: Engine) -> Engine:
    """What a new process would see: only what is on the disk."""
    return Engine(engine.cfg, Run.load(engine.run.dir), engine.repo, engine.sandbox, engine.agent,
                  engine.scout, engine.standby, engine.sleep)  # fmt: skip


def events(engine, kind):
    lines = (engine.run.dir / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e["event"] == kind]


def failure_in(prompt):
    return prompt.partition("<previous_attempt_failed>")[2]


@pytest.fixture
def alerted(monkeypatch):
    calls = []
    monkeypatch.setattr(alerts, "stuck", lambda e, t: calls.append(t.id))
    return calls


# After a test was corrected


def start_correction(make, code, corrected=TEST_A):
    """Two builders object to a wrong test, and the tester corrects it."""
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=WRONG_TEST))
    for _ in range(2):
        agent.then("builder", saying(write(a=code), test_problem="test_a.py: 9 is not the task"))
    agent.then("tester", write(test_a=corrected))
    return engine, agent


def test_a_correction_that_makes_the_kept_work_pass_needs_no_other_session(make):
    engine, agent = start_correction(make, GOOD_A)
    agent.then("reviewer", lambda w: None)
    engine.execute()
    done = engine.run.state.tasks[0]
    assert (done.status, done.attempts) == (DONE, 2)
    assert engine.repo._git("show", "HEAD:a.py") == GOOD_A


def test_after_a_correction_the_builder_sees_only_the_failure_that_is_left(make):
    engine, agent = start_correction(make, "def f():\n    return 5\n")
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[4][1])
    assert "assert 5 == 1" in failure and "== 9" not in failure
    assert "corrected" in failure
    assert engine.run.state.tasks[0].attempts == 3


def test_a_tester_who_changes_nothing_leaves_the_failure_standing(make):
    engine, agent = start_correction(make, GOOD_A, corrected=WRONG_TEST)
    agent.then("builder", write(a="def f():\n    return 9\n")).then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[4][1])
    assert "left the tests as they are" in failure and "assert 1 == 9" in failure


def test_a_correction_cut_off_by_a_restart_still_happens(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=WRONG_TEST))
    for _ in range(2):
        agent.then("builder", saying(write(a=GOOD_A), test_problem="test_a.py is wrong"))
    agent.then("tester", crash)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    engine = restarted(engine)
    agent.then("tester", write(test_a=TEST_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert "test_a.py is wrong" in agent.prompts[4][1]
    assert engine.run.state.tasks[0].status == DONE


def test_a_restart_during_the_recheck_does_not_bring_the_old_failure_back(make, monkeypatch):
    engine, agent = start_correction(make, "def f():\n    return 5\n")
    real = engine.gate.check

    def check(t, label, changed=None):
        if "recheck" in label:
            raise KeyboardInterrupt
        return real(t, label)

    monkeypatch.setattr(engine.gate, "check", check)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    engine = restarted(engine)
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[4][1])
    assert "assert 5 == 1" in failure and "== 9" not in failure


def test_a_dispute_about_a_test_from_before_the_run(make, monkeypatch):
    """The tests that came with the project are protected too, so they can be in dispute."""
    engine, agent = make(task("a"))
    old = "import os\n\n\ndef test_old():\n    assert not os.path.exists('a.py')\n"
    (engine.repo.work / "test_old.py").write_text(old)
    engine.repo.stage()
    engine.repo.commit("a test that forbids the task")

    def restore(e, t):
        back = e.repo.restore([*t.acceptance, "test_old.py", "test_base.py"])
        return back, set(back) - set(t.acceptance)

    monkeypatch.setattr(testing, "restore", restore)
    agent.then("tester", write(test_a=TEST_A))
    edit = write(a=GOOD_A, test_old="def test_old():\n    pass\n")
    agent.then("builder", edit).then("builder", edit)
    agent.then("tester", write(test_old="def test_old():\n    assert True\n", test_base="x = 1\n"))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert engine.run.state.tasks[0].borrowed == ["test_old.py"]
    assert "assert True" in (engine.repo.work / "test_base.py").read_text()


def test_an_objection_can_name_a_project_test_without_editing_it(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    for _ in range(2):
        agent.then("builder", saying(write(a=BAD_A), test_problem="see `test_base.py`."))
    agent.then("tester", write(test_base="def test_base():\n    assert 1\n"))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].borrowed == ["test_base.py"]


# What the next session is told


def test_the_next_session_hears_that_the_last_one_was_cut_off(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", cut_off(write(a=BAD_A)))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[2][1])
    assert "the session ran out of time" in failure and "assert 0 == 1" in failure
    assert engine.run.state.tasks[0].history[0]["problem"] == "the session ran out of time"


def test_a_cut_off_session_with_passing_checks_is_done(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", cut_off(write(a=GOOD_A)))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert engine.run.state.tasks[0].history == []


def test_every_failed_attempt_is_recorded(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A + "#" * 9000))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.sandbox = engine.gate.sandbox = Slow(engine.sandbox)
    engine.execute()
    (entry,) = Run.load(engine.run.dir).state.tasks[0].history
    want = {
        "attempt": 1, "role": "builder", "label": "a-1-builder", "checks": ["accept0", "all"],
        "timed_out": True, "disputed": False, "cost_usd": 1.0, "problem": "",
    }  # fmt: skip
    assert {k: entry[k] for k in want} == want
    assert "ran out of time" in entry["report"] and len(entry["report"]) < 2200
    (event,) = events(engine, "attempt_failed")
    assert (event["checks"], event["timed_out"]) == ("accept0,all", True)


class Slow:
    """Every failing check ran out of time, with a lot of output."""

    def __init__(self, real):
        self.real = real

    def check(self, script, log):
        out = self.real.check(script, log)
        return Output(out.code, "x" * 20_000 + out.text, timed_out=out.code != 0)


def test_the_last_try_is_told_how_the_others_failed(make):
    engine, agent = make(task("a"), config=CONFIG + "[limits]\nretries = 1\n")
    agent.then("tester", write(test_a=TEST_A)).then("builder", cut_off(write(a="import nope\n")))
    agent.then("builder", write(a=BAD_A)).then("escalation", write(a=GOOD_A))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[3][1])
    assert "may be wrong" in failure and "assert 0 == 1" in failure
    assert "attempt 1: accept0, all failed; the session ran out of time" in failure
    assert "attempt 2: accept0, all failed" in failure


# A restart


def test_a_restart_after_the_third_attempt_keeps_failure_files_and_count(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A, old="x = 1\n"))

    def second(work):
        (work / "old.py").unlink()

    agent.then("builder", second).then("builder", write(b="kept = 1\n")).then("builder", crash)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    engine = restarted(engine)

    def last(work):
        assert (work / "a.py").read_text() == BAD_A and (work / "b.py").exists()
        assert not (work / "old.py").exists()
        (work / "a.py").write_text(GOOD_A)

    agent.then("builder", last).then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[5][1])
    assert "assert 0 == 1" in failure and "After a restart" in failure
    assert (engine.run.state.tasks[0].status, engine.run.state.tasks[0].attempts) == (DONE, 4)


def test_the_builder_is_told_when_earlier_files_are_gone(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A))
    agent.then("builder", crash)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    engine = restarted(engine)
    engine.run.state.tasks[0].history[0]["saved"] = ["0" * 40, ["a.py"]]
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    failure = failure_in(agent.prompts[3][1])
    assert "files are gone" in failure and "assert 0 == 1" in failure


def test_a_run_saved_by_an_older_version_goes_on_without_a_history(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A))
    agent.then("builder", crash)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    data = json.loads((engine.run.dir / "run.json").read_text())
    del data["tasks"][0]["history"]
    (engine.run.dir / "run.json").write_text(json.dumps(data))
    engine = restarted(engine)
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert "lost" in failure_in(agent.prompts[3][1])
    assert engine.run.state.tasks[0].attempts == 2


def test_a_restart_after_the_last_failure_gives_up_without_another_session(make, monkeypatch):
    engine, agent = make(task("a"), config=CONFIG + "[limits]\nretries = 0\n")
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A))
    agent.then("escalation", write(a=BAD_A))
    real = engine.repo.remove
    monkeypatch.setattr(engine.repo, "remove", crash)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    monkeypatch.setattr(engine.repo, "remove", real)
    engine = restarted(engine)
    agent.then("reviewer", lambda w: None)
    engine.execute()
    left = engine.run.state.tasks[0]
    assert left.status == NEEDS_HUMAN and "assert 0 == 1" in left.note


def test_saving_a_failed_attempt_never_deletes_through_a_link(make, tmp_path):
    """A tracked folder swapped for a link: its deleted files are not ours to delete."""
    engine, agent = make(task("a"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_text("keep me")
    (engine.repo.work / "d").mkdir()
    (engine.repo.work / "d" / "x.py").write_text("")
    engine.repo.stage()
    engine.repo.commit("a folder")

    def swap(work):
        shutil.rmtree(work / "d")
        os.symlink(outside, work / "d")

    agent.then("tester", write(test_a=TEST_A)).then("builder", swap)
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert (outside / "x.py").read_text() == "keep me"
    assert (engine.repo.work / "d").is_symlink()


# Blocked


def test_blocked_twice_goes_straight_to_the_last_try(make, alerted):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    for _ in range(2):
        agent.then("builder", saying(write(a=BAD_A), blocked="needs a GPU"))
    agent.then("escalation", write(a=BAD_A)).then("reviewer", lambda w: None)
    engine.execute()
    left = engine.run.state.tasks[0]
    assert (left.status, left.attempts, left.blocked) == (NEEDS_HUMAN, 3, "needs a GPU")
    assert "needs a GPU" in left.note and "needs a GPU" in failure_in(agent.prompts[3][1])
    assert alerted == ["a"]


def test_blocked_is_only_a_claim(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    agent.then("builder", saying(write(a=GOOD_A), blocked="needs a GPU"))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert (engine.run.state.tasks[0].status, engine.run.state.tasks[0].blocked) == (DONE, "")


def test_blocked_once_or_not_really_keeps_the_retries(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    for claim in ("needs a GPU", "None.", "needs a GPU"):
        agent.then("builder", saying(write(a=BAD_A), blocked=claim))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].attempts == 4


# Giving up


def five_failures(agent):
    agent.then("tester", write(test_a=TEST_A))
    for role in ("builder",) * 4 + ("escalation",):
        agent.then(role, write(a=BAD_A))


def test_five_failures_give_one_alert_and_the_next_task_runs(make, alerted):
    engine, agent = make(task("a"), task("b"))
    five_failures(agent)
    agent.then("tester", write(test_b=TEST_B)).then("builder", write(b="def g():\n    return 2\n"))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert alerted == ["a"]
    first, second = engine.run.state.tasks
    assert (first.status, second.status, len(first.history)) == (NEEDS_HUMAN, DONE, 5)
    assert [h["role"] for h in first.history] == ["builder"] * 4 + ["escalation"]


def test_a_broken_alert_does_not_stop_the_run(make, monkeypatch):
    engine, agent = make(task("a"))
    five_failures(agent)
    agent.then("reviewer", lambda w: None)
    monkeypatch.setattr(alerts, "stuck", lambda e, t: 1 / 0)
    engine.execute()
    assert engine.run.state.status == "finished"
    assert events(engine, "alert_failed")


def test_approving_again_starts_a_new_history(make):
    engine, agent = make(task("a"))
    five_failures(agent)
    engine.execute()
    again = engine.run.state.tasks[0]
    again.status, again.attempts, again.note = "queued", 0, ""  # what `approve` resets
    engine.run.state.reviewed = False
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert again.status == DONE and again.history == []
    assert not failure_in(agent.prompts[7][1])


def test_a_failed_merge_is_the_first_failure_and_no_attempt(make):
    engine, agent = make(task("a"))
    child = engine.run.state.tasks[0]
    child.merge_tries = 1
    child.history = [{"role": "merge", "report": "CONFLICT in a.py"}]
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert "CONFLICT in a.py" in failure_in(agent.prompts[1][1])
    assert "CONFLICT in a.py" not in failure_in(agent.prompts[2][1])
    assert child.attempts == 2


# The packet


def packet_for(engine, kind="build", config=CONFIG):
    e = engine
    return task_packet(kind, parse(config), e.run, e.repo, e.run.state.tasks[-1])


def test_a_dependency_comes_with_its_interface_and_note(make):
    engine, _ = make(task("a"), *(task(f"x{i}") for i in range(6)), task("b", "a"))
    engine.run.state.tasks[0].interface = "f() -> int in a.py"
    engine.run.add_progress("a Add a: Call f to get one.")
    for i in range(6):
        engine.run.add_progress(f"x{i} Add x{i}: Not needed.")
    for kind in ("build", "tests"):
        text = packet_for(engine, kind)
        assert "f() -> int in a.py" in text and "Call f to get one." in text


def test_the_packet_tells_the_truth_about_the_network(make):
    engine, _ = make(task("a"))
    listed = packet_for(engine, config=CONFIG + '[sandbox]\ninternet = "allowlist"\n')
    assert "pypi.org" in listed
    opened = packet_for(engine, config=CONFIG + '[sandbox]\ninternet = "open"\n')
    assert "pypi.org" not in opened and "public site" in opened
    assert "{network}" not in listed + opened
    assert "no network at all" in listed and "no network at all" in opened


def test_notes_about_the_app_are_in_both_packets(make, monkeypatch):
    engine, _ = make(task("a"))
    assert "<app>" not in packet_for(engine)
    monkeypatch.setattr(app, "notes", lambda cfg, t: "Open http://localhost:3000")
    for kind in ("build", "tests"):
        assert "<app>\nOpen http://localhost:3000" in packet_for(engine, kind)
