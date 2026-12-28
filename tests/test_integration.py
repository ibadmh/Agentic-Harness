"""The parts of 0.2 working together, with scripted models."""

from conftest import CONFIG, task, write

from agentic_harness.state import DONE

GOOD_A = "def f():\n    return 1\n"
TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
WEAK = "def test_f():\n    pass\n"


def nothing(_work):
    return None


def test_a_warning_about_the_tests_outlives_the_build(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=WEAK)).then("tester", write(test_a=WEAK))
    agent.then("builder", write(a=GOOD_A, extra="x = 1\n")).then("reviewer", nothing)
    engine.execute()
    note = engine.run.state.tasks[0].note
    assert "passed before the code was written" in note and "Also changed: extra.py" in note


def test_a_build_runs_only_the_checks_its_files_call_for(make):
    config = CONFIG.replace(
        "[[gate.acceptance]]",
        '[[gate.checks]]\nname = "docs"\nrun = "true"\npaths = ["docs/*"]\n'
        '[[gate.checks]]\nname = "code"\nrun = "true"\npaths = ["*.py"]\n[[gate.acceptance]]',
    )
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", nothing)
    ran = []
    check = engine.sandbox.check
    engine.sandbox.check = lambda script, log: (ran.append(log.name), check(script, log))[1]
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert "a-1-builder-code.log" in ran and "a-1-builder-docs.log" not in ran
