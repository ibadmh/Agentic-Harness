import os
import time

import pytest
from conftest import CONFIG, task, write

from agentic_harness.claude import Answer, NeedsPerson, Outage, UsageLimit
from agentic_harness.planning import plan
from agentic_harness.repo import Repo, git
from agentic_harness.report import report_text
from agentic_harness.sessions import Paused, describe_failure
from agentic_harness.standby import Standby
from agentic_harness.state import DONE, NEEDS_HUMAN, QUEUED, RUNNING, Run

TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
TEST_B = "from b import g\n\n\ndef test_g():\n    assert g() == 2\n"
GOOD_A = "def f():\n    return 1\n"
BAD_A = "def f():\n    return 0\n"


def raises(error):
    def act(_work):
        raise error

    return act


def test_happy_path_delivers_a_branch_and_leaves_the_source_alone(make, source):
    engine, agent = make(task("a"), task("b", "a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("tester", write(test_b=TEST_B)).then("builder", write(b="def g():\n    return 2\n"))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert [t.status for t in engine.run.state.tasks] == [DONE, DONE]
    assert engine.run.state.status == "finished"
    before = git("rev-parse", "main", cwd=source)
    engine.repo.deliver(source, "harness/r")
    assert git("show", "harness/r:a.py", cwd=source) == GOOD_A
    assert git("rev-parse", "main", cwd=source) == before
    assert not (source / "a.py").exists()


def test_failure_goes_back_to_the_builder_and_its_files_stay(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=BAD_A))

    def fix(work):
        assert (work / "a.py").read_text() == BAD_A
        (work / "a.py").write_text(GOOD_A)

    agent.then("builder", fix).then("reviewer", lambda w: None)
    engine.execute()
    assert "assert 0 == 1" in agent.prompts[2][1]
    assert engine.run.state.tasks[0].attempts == 2


def test_weakened_tests_are_restored_before_the_check(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    cheat = write(a=BAD_A, test_a="def test_f():\n    pass\n")
    agent.then("builder", cheat).then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert "Your edits to test_a.py were undone" in agent.prompts[2][1]
    assert (engine.repo.work / "test_a.py").read_text() == TEST_A


def test_stuck_task_is_left_for_a_person_and_others_continue(make):
    engine, agent = make(task("a"), task("c", "a"), task("b"))
    agent.then("tester", write(test_a=TEST_A))
    for _ in range(4):
        agent.then("builder", write(a=BAD_A))
    agent.then("escalation", write(a=BAD_A))
    agent.then("tester", write(test_b=TEST_B)).then("builder", write(b="def g():\n    return 2\n"))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert [t.status for t in engine.run.state.tasks] == [NEEDS_HUMAN, QUEUED, DONE]
    assert not (engine.repo.work / "a.py").exists()
    assert not (engine.repo.work / "test_a.py").exists()


def test_a_wrong_test_can_be_corrected_once(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A.replace("== 1", "== 9")))
    for _ in range(2):
        agent.then(
            "builder", lambda w: (write(a=GOOD_A)(w), {"test_problem": "9 contradicts the task"})[1]
        )
    agent.then("tester", write(test_a=TEST_A))

    def last(work):  # the builder's work is still there, next to the corrected test
        assert (work / "a.py").read_text() == GOOD_A

    agent.then("builder", last).then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE


FIELDS_1 = "from a import F\n\n\ndef test_fields():\n    assert F == {1}\n"
FIELDS_2 = FIELDS_1.replace("{1}", "{1, 2}")
TEST_2 = "from a import F\n\n\ndef test_two():\n    assert 2 in F\n"


def start_dispute(make):
    """Task b has to add to something that a finished task's test lists in full."""
    engine, agent = make(task("a"), task("b", "a"))
    agent.then("tester", write(test_a=FIELDS_1)).then("builder", write(a="F = {1}\n"))
    agent.then("tester", write(test_b=TEST_2))
    for _ in range(2):
        agent.then(
            "builder",
            lambda w: (write(a="F = {1, 2}\n")(w), {"test_problem": "test_a.py forbids 2"})[1],
        )
    return engine, agent


def test_an_older_test_that_forbids_the_task_can_be_corrected(make):
    engine, agent = start_dispute(make)
    agent.then("tester", write(test_a=FIELDS_2, test_base="def test_base(): pass"))
    agent.then("builder", lambda w: None).then("reviewer", lambda w: None)
    engine.execute()
    assert [t.status for t in engine.run.state.tasks] == [DONE, DONE]
    assert (engine.repo.work / "test_a.py").read_text() == FIELDS_2
    assert "assert True" in (engine.repo.work / "test_base.py").read_text()


def test_a_silent_edit_to_an_older_test_counts_as_a_dispute(make):
    engine, agent = make(task("a"), task("b", "a"))
    agent.then("tester", write(test_a=FIELDS_1)).then("builder", write(a="F = {1}\n"))
    agent.then("tester", write(test_b=TEST_2))
    for _ in range(2):
        agent.then("builder", write(a="F = {1, 2}\n", test_a=FIELDS_2))
    agent.then("tester", write(test_a=FIELDS_2))
    agent.then("builder", lambda w: None).then("reviewer", lambda w: None)
    engine.execute()
    assert [t.status for t in engine.run.state.tasks] == [DONE, DONE]


def test_a_task_that_names_an_older_test_may_change_it(make):
    """Two review fixes were for mistakes in tests, and every edit to those was undone."""
    engine, agent = make(task("a"), task("b", "a"))
    engine.run.state.tasks[1].files.append("test_a.py")
    agent.then("tester", write(test_a=FIELDS_1)).then("builder", write(a="F = {1}\n"))
    agent.then("tester", write(test_b=TEST_2))
    agent.then("builder", write(a="F = {1, 2}\n", test_a=FIELDS_2))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert [t.attempts for t in engine.run.state.tasks] == [1, 1]
    assert (engine.repo.work / "test_a.py").read_text() == FIELDS_2


def test_a_corrected_older_test_is_put_back_when_the_task_fails(make):
    engine, agent = start_dispute(make)
    agent.then("tester", write(test_a=FIELDS_2))
    for role in ("builder", "builder", "escalation"):
        agent.then(role, write(a="F = {1, 3}\n"))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert [t.status for t in engine.run.state.tasks] == [DONE, NEEDS_HUMAN]
    assert (engine.repo.work / "test_a.py").read_text() == FIELDS_1


def test_tester_cannot_slip_in_other_files(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A, sneaky="x = 1\n", test_base="def test_base(): pass"))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert "sneaky.py" not in engine.repo.files()
    assert "assert True" in (engine.repo.work / "test_base.py").read_text()


def test_restart_resumes_from_the_last_commit(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))

    def crash(work):
        (work / "a.py").write_text("half writ")
        raise KeyboardInterrupt

    agent.then("builder", crash)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    run = Run.load(engine.run.dir)  # what a new process would see
    assert run.state.tasks[0].status == RUNNING
    assert run.state.tasks[0].tests_ready
    engine.run = engine.gate.run = run

    def build(work):
        assert not (work / "a.py").exists()
        (work / "a.py").write_text(GOOD_A)

    agent.then("builder", build).then("reviewer", lambda w: None)
    engine.execute()
    assert run.state.tasks[0].status == DONE


def test_status_shows_the_task_in_progress(make):
    engine, _ = make(task("a"), task("b"))
    engine.run.state.tasks[0].status = RUNNING
    assert "## Working on\n\n- a:" in report_text(engine.run)


def test_outage_is_waited_out_and_costs_no_attempt(make):
    engine, agent = make(task("a"))
    agent.then("tester", raises(Outage("usage limit"))).then("tester", write(test_a=TEST_A))
    agent.then("builder", raises(Outage("network"))).then("builder", write(a=GOOD_A))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].attempts == 1


def test_usage_limit_is_waited_out_however_long_it_lasts(make):
    engine, agent = make(task("a"))
    slept = []
    engine.sleep = slept.append
    for _ in range(200):  # over a day of being told to wait
        agent.then("tester", raises(UsageLimit("You've hit your weekly limit", time.time() + 9e5)))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].attempts == 1 and max(slept) <= 600


def test_paid_credits_stop_the_run_but_keep_the_work(make):
    engine, agent = make(task("a"))

    def paid(work):
        write(test_a=TEST_A)(work)
        return Answer({"summary": "ok", "test_problem": ""}, "", 1.0, paid_credits=True)

    agent.then("tester", paid)
    with pytest.raises(Paused, match="paid usage credits"):
        engine.execute()
    assert engine.run.state.spend_usd == 1.0


def test_expired_sign_in_pauses_the_run(make):
    engine, agent = make(task("a"))
    agent.then("tester", raises(NeedsPerson("please log in")))
    with pytest.raises(Paused, match="log in"):
        engine.execute()


def test_budget_pauses_the_run(make):
    config = "[limits]\nrun_budget_usd = 1.0\n" + CONFIG
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a=TEST_A))
    with pytest.raises(Paused, match="spend"):
        engine.execute()


def test_nothing_starts_during_standby(make, tmp_path):
    flag = tmp_path / "STANDBY"
    flag.touch()
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        flag.unlink()

    engine, agent = make(task("a"), standby=Standby(flag, sleep))
    agent.then("tester", lambda w: (write(test_a=TEST_A)(w), [][:])[1] if naps else 1 / 0)
    agent.then("builder", write(a=GOOD_A)).then("reviewer", lambda w: None)
    engine.execute()
    assert naps


def test_lost_scout_connection_is_retried(make):
    engine, _ = make(task("a"))
    replies = [ConnectionRefusedError(), "a.py: line 3"]

    class Scout:
        def shorten(self, log):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    engine.scout = Scout()
    assert "a.py: line 3" in describe_failure(engine, "x" * 50_000)


def test_blocking_finding_becomes_a_task_once(make):
    engine, agent = make(task("a"), config=CONFIG + "[limits]\nreview_rounds = 1\n")
    finding = {
        "title": "f ignores zero", "severity": "blocking", "file": "a.py",
        "problem": "p", "evidence": "f(0) returned 1", "how_to_test": "h",
    }  # fmt: skip
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", lambda w: {"findings": [finding]})
    agent.then("tester", write(test_review_1_01="def test_r():\n    import z\n"))
    agent.then("builder", write(z="")).then("reviewer", lambda w: {"findings": [finding]})
    engine.execute()
    assert [t.id for t in engine.run.state.tasks] == ["a", "R1-01"]
    assert engine.run.state.open_findings == ["f ignores zero (a.py)"]
    assert "Not ready" in report_text(engine.run)


def test_checks_that_failed_before_the_run_are_not_held_against_it(make, source):
    config = CONFIG.replace('name = "all"', 'name = "lint"').replace("{sys", "{sys")
    config = config.replace("[[gate.acceptance]]", '[[gate.checks]]\nname = "broken"\nrun = "false"'
                            "\n[[gate.acceptance]]")  # fmt: skip
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.baseline_failing == ["broken"]


def test_planted_git_config_never_runs(make, tmp_path):
    engine, agent = make(task("a"))
    proof = tmp_path / "ran"
    outside = tmp_path / "outside"
    outside.mkdir()

    def plant(work):
        (work / "a.py").write_text(GOOD_A)
        nested = work / "nested"
        nested.mkdir()
        git("init", "-q", cwd=nested)
        (nested / ".git" / "config").write_text(f"[core]\n\tfsmonitor = touch {proof}\n")
        os.symlink(outside, work / "link")

    agent.then("tester", write(test_a=TEST_A)).then("builder", plant)
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert not proof.exists()
    assert not (engine.repo.work / "nested").exists()


def test_plan_is_checked_and_sent_back(make):
    engine, agent = make()
    item = {
        "id": "T1", "title": "t", "description": "d", "depends_on": ["T9"], "files": ["a.py"],
        "interface": "", "acceptance": ["test_a.py"], "criteria": ["c"], "must_not": [],
    }  # fmt: skip
    answer = {"goal": "g", "differences": ["no database yet"], "tasks": [item]}
    agent.then("planner", lambda w: answer)
    agent.then("planner", lambda w: {**answer, "tasks": [{**item, "depends_on": []}]})
    assert plan(engine) == ["no database yet"]
    assert "unknown tasks" in agent.prompts[1][1]
    assert "Use plain functions." in agent.prompts[0][1]


def test_session_without_an_answer_still_counts_if_checks_pass(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    agent.then("builder", lambda w: (write(a=GOOD_A)(w), Answer(None, "out of turns"))[1])
    agent.then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE


def test_repo_copy_needs_no_remote(make):
    engine, _ = make(task("a"))
    assert isinstance(engine.repo, Repo)
    assert git(f"--git-dir={engine.repo.git_dir}", "remote") == ""
