import json
from dataclasses import replace

import pytest
from conftest import CONFIG, task, write

from agentic_harness import review as module
from agentic_harness.cases import case_problems, missing_ids
from agentic_harness.claude import Answer
from agentic_harness.gate import Failure, Gate, Verdict, acceptance_commands
from agentic_harness.report import report_text
from agentic_harness.review import due, review
from agentic_harness.sandbox import Output
from agentic_harness.sessions import Paused
from agentic_harness.state import DONE, NEEDS_HUMAN, QUEUED, Case, Finding, Run

TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
GOOD_A = "def f():\n    return 1\n"


def problem(title="f ignores zero", **changes):
    return {
        "title": title, "severity": "blocking", "file": "a.py", "problem": "f(0) is 1",
        "evidence": "ran f(0), saw 1", "how_to_test": "f(0) is 0", **changes,
    }  # fmt: skip


def says(*findings, **earlier):
    """A review that finds these, and answers for earlier ones: R1_01="resolved"."""
    answers = [
        {"id": k.replace("_", "-"), "status": v, "how": f"looked, {v}"} for k, v in earlier.items()
    ]
    return lambda w: {"summary": "s", "earlier": answers, "findings": list(findings)}


def no_answer(_work):
    return Answer(None, "out of turns")


def finish(engine, *idents):
    """Tasks that were built and committed, without the sessions for it."""
    for t in engine.run.state.tasks:
        if t.id in idents or not idents and t.status == QUEUED:
            for name in t.acceptance:
                (engine.repo.work / name).write_text(f"def test_it():\n    '{t.id}'\n")
            engine.repo.stage()
            t.status, t.tests_ready, t.commit = DONE, True, engine.repo.commit(t.id)


def approve_again(engine):
    """What `agentic-harness approve` does to a finished run."""
    state = engine.run.state
    for t in state.tasks:
        if t.status == NEEDS_HUMAN:
            t.status, state.reviewed = QUEUED, False
    if state.open_findings:
        state.open_findings, state.review_round, state.reviewed = [], 0, False


@pytest.fixture
def built(make):
    engine, agent = make(task("a"))
    finish(engine)
    return engine, agent


def test_due_counts_tasks_since_the_last_review(make):
    engine, agent = make(*(task(x) for x in "abcd"), config=CONFIG + "[limits]\nreview_every=2\n")
    assert not due(engine)
    finish(engine, "a")
    assert not due(engine)
    finish(engine, "b")
    assert due(engine)
    agent.then("reviewer", says())
    assert not review(engine, milestone=True)
    assert not due(engine)
    finish(engine, "c")
    assert not due(engine)
    finish(engine, "d")
    assert due(engine)
    engine.run.state.parent = "r"  # a child builds one task and is not reviewed by itself
    assert not due(engine)
    engine.run.state.parent = ""
    engine.cfg = replace(engine.cfg, review_every=0)
    assert not due(engine)


def test_a_milestone_sees_what_is_new_and_the_last_review_sees_everything(make):
    engine, agent = make(task("a"), task("b"))
    diff = engine.run.dir / "shared" / "branch.diff"
    agent.then("reviewer", says()).then("reviewer", says()).then("reviewer", says())
    finish(engine, "a")
    assert not review(engine, milestone=True)
    assert "test_a.py" in diff.read_text()
    assert not engine.run.state.reviewed and engine.run.state.findings == []
    finish(engine, "b")
    assert not review(engine, milestone=True)
    assert "test_b.py" in diff.read_text() and "test_a.py" not in diff.read_text()
    assert not review(engine)
    assert "test_b.py" in diff.read_text() and "test_a.py" in diff.read_text()
    assert engine.run.state.reviewed
    assert "still going" in agent.prompts[1][1] and "last review" in agent.prompts[2][1]
    assert not review(engine)  # nothing left to review, so no session


def test_a_finding_is_fixed_once_its_task_is_done_and_a_review_agrees(built):
    engine, agent = built
    state = engine.run.state
    agent.then("reviewer", says(problem())).then("reviewer", says(R1_01="resolved"))
    assert review(engine)
    found = state.findings[0]
    assert (found.id, found.status, found.task, found.round) == ("R1-01", "open", "R1-01", 1)
    assert "ran f(0), saw 1" in state.tasks[1].description
    finish(engine)
    assert found.status == "open"  # the builder saying so is not enough
    assert not review(engine)
    prompt = agent.prompts[1][1]
    assert "f(0) is 1" in prompt and state.tasks[1].commit in prompt
    assert (found.status, found.commit) == ("fixed", state.tasks[1].commit)
    assert state.open_findings == [] and state.reviewed


def test_a_finding_that_is_still_there_gets_a_new_task_until_its_rounds_are_used(built):
    engine, agent = built
    state = engine.run.state
    agent.then("reviewer", says(problem()))
    for _ in range(2):
        agent.then("reviewer", says(R1_01="still_there"))
    assert review(engine)
    finish(engine)
    assert review(engine)
    assert "Task R1-01 should have fixed it" in state.tasks[2].description
    finish(engine)
    assert not review(engine)
    assert [t.id for t in state.tasks] == ["a", "R1-01", "R2-01"]
    assert state.open_findings == ["f ignores zero (a.py)"] and state.reviewed
    assert len(state.findings) == 1


def test_a_fixed_finding_that_returns_is_opened_again(built):
    engine, agent = built
    state = engine.run.state
    agent.then("reviewer", says(problem())).then("reviewer", says(R1_01="resolved"))
    agent.then("reviewer", says(problem("F ignores zero")))  # found anew, under its old title
    review(engine)
    finish(engine)
    review(engine, milestone=True)
    assert state.findings[0].status == "fixed"
    assert review(engine)
    assert [(f.id, f.status, f.task) for f in state.findings] == [("R1-01", "open", "R2-01")]


def test_rounds_are_counted_for_each_finding(built):
    """Milestones came first and must leave the last review its rounds."""
    engine, agent = built
    for i in range(4):
        agent.then("reviewer", says(problem(f"problem {i}")))
    for _ in range(3):
        assert review(engine, milestone=True)
        finish(engine)
    assert review(engine)
    assert [f.round for f in engine.run.state.findings] == [1, 1, 1, 1]


def test_approving_twice_repeats_no_id_and_overwrites_no_test(built):
    engine, agent = built
    engine.cfg = replace(engine.cfg, review_rounds=1)
    state = engine.run.state
    agent.then("reviewer", says(problem()))
    review(engine)
    finish(engine)
    for _ in range(2):
        agent.then("reviewer", says(R1_01="still_there"))
        assert not review(engine)
        approve_again(engine)
        agent.then("reviewer", says(problem("another"), R1_01="still_there"))
        assert review(engine)
        finish(engine)
    ids = [t.id for t in state.tasks]
    tests = [t.acceptance[0] for t in state.tasks]
    assert len(set(ids)) == len(ids) and len(set(tests)) == len(tests)
    assert {f.id for f in state.findings} == {"R1-01", "R2-01"}
    assert (engine.repo.work / "test_review_1_01.py").read_text().endswith("'R1-01'\n")
    assert len(list(engine.run.dir.glob("review-*.json"))) == 5


def test_a_new_approval_keeps_a_finding_the_review_does_not_mention(built):
    engine, agent = built
    engine.cfg = replace(engine.cfg, review_rounds=0)
    agent.then("reviewer", says(problem())).then("reviewer", says())
    assert not review(engine)
    approve_again(engine)
    assert not review(engine)
    assert engine.run.state.open_findings == ["f ignores zero (a.py)"]


def test_an_unfinished_review_is_repeated_and_then_reported(built):
    engine, agent = built
    state = engine.run.state
    agent.then("reviewer", no_answer).then("reviewer", says())
    assert not review(engine)
    assert state.reviewed and state.open_findings == []

    state.reviewed = False
    agent.then("reviewer", no_answer).then("reviewer", no_answer)
    assert not review(engine)
    assert not state.reviewed
    assert state.open_findings == ["The review did not finish: out of turns"]
    assert "The review did not finish" in report_text(engine.run)

    approve_again(engine)
    agent.then("reviewer", says())
    assert not review(engine)
    assert state.reviewed and state.open_findings == [] and state.findings == []


def test_an_unfinished_milestone_is_not_repeated_after_every_task(built):
    engine, agent = built
    engine.cfg = replace(engine.cfg, review_every=1)
    agent.then("reviewer", no_answer).then("reviewer", no_answer).then("reviewer", says())
    review(engine, milestone=True)
    assert not due(engine) and not engine.run.state.reviewed
    review(engine)
    assert "test_a.py" in (engine.run.dir / "shared" / "branch.diff").read_text()
    assert engine.run.state.reviewed and engine.run.state.open_findings == []


def test_a_given_up_fix_stays_open_and_gets_no_second_task(built):
    engine, agent = built
    state = engine.run.state
    agent.then("reviewer", says(problem()))
    review(engine)
    state.tasks[1].status = NEEDS_HUMAN
    agent.then("reviewer", says(R1_01="still_there"))
    assert not review(engine)
    assert len(state.tasks) == 2 and state.open_findings == ["f ignores zero (a.py)"]
    state.reviewed = False
    agent.then("reviewer", says(R1_01="resolved"))
    assert not review(engine)
    assert state.findings[0].status == "open"  # its task is not done
    approve_again(engine)
    finish(engine)
    agent.then("reviewer", says(R1_01="resolved"))
    assert not review(engine)
    assert state.findings[0].status == "fixed" and state.reviewed


def test_a_dismissed_finding_is_left_alone(built):
    engine, agent = built
    engine.run.state.findings = [Finding("R1-01", "f ignores zero", "a.py", status="dismissed")]
    agent.then("reviewer", says(problem(), R1_01="still_there"))
    assert not review(engine)
    assert engine.run.state.open_findings == []


@pytest.mark.parametrize("missing", [{"file": " "}, {"evidence": ""}, {"evidence": "None."}])
def test_a_blocking_finding_nobody_can_check_is_minor(built, missing):
    engine, agent = built
    agent.then("reviewer", says(problem(**missing)))
    assert not review(engine)
    assert engine.run.state.findings == []
    saved = json.loads((engine.run.dir / "review-1.json").read_text())
    assert saved["findings"][0]["severity"] == "minor"
    assert "- minor: f ignores zero" in report_text(engine.run)


def fails(*failures):
    return lambda self, tasks, label: Verdict([Failure(n, c, o) for n, c, o in failures])


def test_failing_tests_of_finished_tasks_are_findings_that_code_settles(built, monkeypatch):
    engine, agent = built
    state = engine.run.state
    log = Output(1, "start\n" + "x" * 9000 + "\nE  assert 0 == 1")
    monkeypatch.setattr(Gate, "finished_tests", fails(("finished0", "pytest test_a.py", log)))
    agent.then("reviewer", says())
    assert review(engine, milestone=True)
    found = state.findings[0]
    assert found.title == "Tests of finished tasks fail (finished0)"
    assert "assert 0 == 1" in found.problem and len(found.problem) < 3500
    assert state.tasks[1].acceptance == ["test_review_1_01.py"] and state.tasks[1].files == []
    prompt = agent.prompts[0][1]
    assert "assert 0 == 1" in prompt and "<earlier_findings>" not in prompt

    finish(engine)
    agent.then("reviewer", says())
    assert review(engine)  # it fails again
    finish(engine)
    monkeypatch.setattr(Gate, "finished_tests", fails())
    agent.then("reviewer", says())
    assert not review(engine)
    assert found.status == "fixed" and len(state.findings) == 1 and state.reviewed


def test_two_failures_with_one_name_are_both_kept(built, monkeypatch):
    engine, agent = built
    both = fails(
        ("finished0", "one", Output(1, "first")), ("finished0", "two", Output(1, "second"))
    )
    monkeypatch.setattr(Gate, "finished_tests", both)
    agent.then("reviewer", says())
    assert review(engine)
    assert "first" in engine.run.state.tasks[1].description
    assert "second" in engine.run.state.tasks[1].description


def test_failing_tests_count_even_when_the_reviewer_never_answers(built, monkeypatch):
    """And they do not go round for ever."""
    engine, agent = built
    failing = fails(("finished0", "pytest", Output(1, "no", timed_out=True)))
    monkeypatch.setattr(Gate, "finished_tests", failing)
    for more in (True, True, False):
        agent.then("reviewer", no_answer).then("reviewer", no_answer)
        assert review(engine) is more
        finish(engine)
    assert len(engine.run.state.open_findings) == 2


def test_a_pause_in_the_middle_of_a_review_loses_nothing(built, monkeypatch):
    engine, agent = built
    failing = fails(("finished0", "pytest", Output(1, "no")))
    monkeypatch.setattr(Gate, "finished_tests", failing)
    engine.run.state.budget_usd, engine.run.state.spend_usd = 1.0, 1.0
    with pytest.raises(Paused):
        review(engine)
    engine.run = engine.gate.run = Run.load(engine.run.dir)
    assert len(engine.run.state.open_findings) == 1
    approve_again(engine)
    engine.run.state.budget_usd = 9.0
    agent.then("reviewer", says())
    assert review(engine)
    assert [t.id for t in engine.run.state.tasks] == ["a", "R1-01"]


RULES = {
    "*_test.go": "go test {files}", "*_test.py": "pytest {files}", "*.test.ts": "vitest {files}",
    "*Test.java": "mvn {files}", "tests/*/check_*.sh": "sh {files}",
}  # fmt: skip


@pytest.mark.parametrize(
    ("known", "file", "expected"),
    [
        (["pkg/x_test.go"], "pkg/x.go", "pkg/review_1_01_test.go"),
        (["api/a_test.py", "web/a.test.ts"], "web/b.ts", "web/review_1_01.test.ts"),
        (["api/a_test.py", "web/a.test.ts"], "web/theme.xyz", "web/review_1_01.test.ts"),
        (["api/a_test.py", "web/a.test.ts"], "Makefile", "api/review_1_01_test.py"),
        (["app/[id]/a.test.ts"], "app/[id]/a.ts", "app/[id]/review_1_01.test.ts"),
        (["src/FooTest.java"], "src/Foo.java", "src/review_1_01Test.java"),
        (["tests/db/check_a.sh"], "db/a.sql", "tests/db/check_review_1_01.sh"),
        (["old/review_9.rb"], "a.go", "review_1_01_test.go"),
    ],
)
def test_the_test_of_a_fix_is_one_that_a_command_runs(make, known, file, expected):
    """`x_test.go` became `review_1_01.go`, which no rule matched, so the fix always passed."""
    rules = "".join(
        f"[[gate.acceptance]]\npattern = '{p}'\nrun = '{r}'\n" for p, r in RULES.items()
    )
    engine, _ = make(replace(task("a"), acceptance=known), config=rules)
    found = Finding("R1-01", "t", file, "p", "h")
    fix = module.fix_task(engine, "R1-01", found)
    assert fix and fix.acceptance == [expected]
    assert len(acceptance_commands(engine.cfg, fix)) == 1


def test_a_finding_no_command_could_test_stays_open(make):
    config = "[[gate.acceptance]]\npattern = 'all.sh'\nrun = 'true {files}'\n"
    engine, agent = make(replace(task("a"), acceptance=["all.sh"]), config=config)
    finish(engine)
    agent.then("reviewer", says(problem()))
    assert not review(engine)
    assert engine.run.state.open_findings == ["f ignores zero (a.py)"]


def test_the_test_of_a_fix_never_takes_the_name_of_another_file(built):
    engine, _ = built
    (engine.repo.work / "test_review_1_01.py").write_text("")
    engine.repo.stage()
    engine.repo.commit("a test with an unlucky name")
    fix = module.fix_task(engine, "R1-01", Finding("R1-01", "t", "a.py"))
    assert fix and fix.acceptance == ["test_review_1_01x.py"]


def test_a_fix_has_a_case_only_when_the_run_uses_cases(built):
    engine, _ = built
    found = Finding("R1-01", "t", "a.py", "p", "h")
    fix = module.fix_task(engine, "R1-01", found)
    assert fix and fix.cases == []
    engine.run.state.cases = [Case("TC-01")]
    fix = module.fix_task(engine, "R2-01", found)
    assert fix and [(c.id, c.source, c.kind) for c in fix.cases] == [("R1-01", "planner", "error")]
    assert case_problems(fix.cases[0]) == []
    assert missing_ids(fix, {"t": "def test_r1_01_f_of_zero(): ..."}) == []
    engine.run.state.cases = [Case("r7_01")]  # the design may use such ids too
    assert next(module.new_ids(engine.run.state)) == "R8-01"


def test_the_reviewer_sees_the_notes_on_finished_tasks(built):
    engine, agent = built
    engine.run.state.tasks[0].note = "Its new tests never failed."
    agent.then("reviewer", says())
    review(engine)
    assert "- a Add a: Its new tests never failed." in agent.prompts[0][1]


def test_finished_tests_really_run_again(built):
    engine, agent = built
    (engine.repo.work / "test_a.py").write_text("def test_a():\n    assert 'broken' == 'later'\n")
    engine.repo.stage()
    engine.repo.commit("another task breaks it")
    agent.then("reviewer", says())
    assert review(engine)
    assert "assert 'broken' == 'later'" in engine.run.state.tasks[1].description
    assert engine.repo.stage() == []


def test_the_reviewers_paths_are_made_relative(built):
    engine, agent = built
    agent.then("reviewer", says(problem(file="/work/a.py:12")))
    assert review(engine)
    assert engine.run.state.tasks[1].files == ["a.py"]


def test_a_long_diff_comes_with_a_place_to_start(make):
    engine, agent = make(task("a"), task("b"))
    for t in engine.run.state.tasks:
        t.files = ["shared.py"]
    sizes = {"shared.py": 5, "big.py": 3000, "uv.lock": 9000}
    for name, size in sizes.items():
        (engine.repo.work / name).write_text("x = 1\n" * size)
    finish(engine)
    agent.then("reviewer", says())
    review(engine)
    prompt = agent.prompts[0][1]
    start = prompt.split("<where_to_start>")[1].split("</where_to_start>")[0]
    assert start.index("- shared.py: lines") < start.index("- big.py: lines 1 to")
    assert "uv.lock" not in start and "uv.lock" in prompt
    assert prompt.count("x = 1") == 0
    assert "x = 1" in (engine.run.dir / "shared" / "branch.diff").read_text()


def test_an_old_run_with_only_open_findings_shows_and_keeps_them(built):
    engine, agent = built
    engine.run.state.open_findings = ["f (really) fails (a.py)", "no file ()"]
    engine.run.state.reviewed, engine.run.state.review_round = True, 2
    engine.run.save()
    file = engine.run.dir / "run.json"
    data = json.loads(file.read_text())
    for name in ("findings", "cases", "reviewed_commit", "parent", "budget_usd", "plan_used"):
        del data[name]
    file.write_text(json.dumps(data))
    engine.run = engine.gate.run = Run.load(engine.run.dir)
    state = engine.run.state
    assert "- f (really) fails (a.py)" in report_text(engine.run)
    assert not review(engine) and len(state.open_findings) == 2

    state.reviewed, state.review_round = False, 0
    agent.then("reviewer", says(R1_01="still_there", R1_02="resolved"))
    assert review(engine)
    assert [(f.title, f.file, f.status) for f in state.findings] == [
        ("f (really) fails", "a.py", "open"), ("no file", "", "fixed"),
    ]  # fmt: skip
    assert state.tasks[1].criteria == ["This no longer happens: f (really) fails"]


def test_a_whole_run_fixes_a_finding_and_confirms_it(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", says(problem()))
    zero = "from a import f\n\n\ndef test_zero():\n    assert f(0) == 0\n"
    agent.then("tester", write(test_review_1_01=zero))
    agent.then("builder", write(a="def f(x=1):\n    return x\n"))
    agent.then("reviewer", says(R1_01="resolved"))
    engine.execute()
    state = Run.load(engine.run.dir).state
    assert [t.status for t in state.tasks] == [DONE, DONE]
    assert state.findings[0].status == "fixed" and state.reviewed and not state.open_findings
