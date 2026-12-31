"""The loop, with a scripted lead and reviewer and real git and pytest."""

import pytest
from conftest import say, write

from agentic_harness.claude import CutOff, NeedsPerson, Outage, UsageLimit
from agentic_harness.engine import Paused
from agentic_harness.repo import git
from agentic_harness.report import report_text

GOOD = write(a="X = 1\n", test_a="from a import X\ndef test_a():\n    assert X == 1\n")
BAD = write(a="X = 2\n", test_a="from a import X\ndef test_a():\n    assert X == 1\n")
BLOCKING = {"title": "Fake data", "severity": "blocking", "file": "a.py", "problem": "made up",
            "evidence": "ran it"}  # fmt: skip
ONLY_CHECKS = "[limits]\nreviews = 0\n"


def test_builds_checks_reviews_and_delivers(make, source):
    engine, agent = make()
    agent.then("lead", GOOD).then("reviewer", lambda _: {"summary": "fine"})
    engine.execute()
    s = engine.run.state
    assert (s.status, s.repairs, s.reviews, s.review) == ("finished", 0, 1, "fine")
    assert [c["passed"] for c in s.checks] == [True, True]  # the setup and the tests
    first = agent.prompts[0]
    assert "/brief/design.md" in first and "-m pytest" in first and "`writer` agents" in first
    assert "Build a thing." not in first  # it is read from the file, also after a compaction
    engine.repo.deliver(source, s.branch)
    assert git("show", "harness/r:a.py", cwd=source) == "X = 1\n"
    assert git("branch", "--show-current", cwd=source).strip() == "main"


def test_a_failure_goes_back_to_the_same_session(make):
    engine, agent = make(ONLY_CHECKS)
    agent.then("lead", BAD).then("lead", GOOD)
    engine.execute()
    (_, one, _, _), (_, two, _, _) = agent.asked
    assert one.session == two.session and not one.resume and two.resume
    assert "assert 2 == 1" in two.prompt and "/checks/tests.log" in two.prompt
    assert "Build everything" not in two.prompt
    assert (engine.run.state.status, engine.run.state.repairs) == ("finished", 1)


def test_the_lead_cannot_talk_its_way_past_the_checks(make):
    engine, agent = make(ONLY_CHECKS + "repairs = 2\n")
    agent.then("lead", BAD).then("lead", write(b="")).then("lead", write(c=""))
    engine.execute()
    s = engine.run.state
    assert s.status == "failed" and "after 2 repairs" in s.note
    assert "exit code 1" in report_text(engine.run, engine.cfg)


def test_a_repair_that_changes_nothing_ends_the_run(make):
    engine, agent = make(ONLY_CHECKS)
    agent.then("lead", BAD).then("lead", lambda _: None)
    engine.execute()
    assert engine.run.state.status == "failed" and "changed nothing" in engine.run.state.note


def test_checks_see_only_what_would_be_delivered(make):
    """Seen on a real build: it passed for the lead, with something nobody else would get."""
    engine, agent = make(ONLY_CHECKS)

    def relies_on_an_ignored_file(work):
        (work / "secret.local").write_text("1")
        text = "import pathlib\ndef test_a():\n    assert pathlib.Path('secret.local').exists()\n"
        (work / "test_a.py").write_text(text)

    agent.then("lead", relies_on_an_ignored_file).then("lead", GOOD)
    engine.execute()
    assert "secret.local" in agent.prompts[1] and engine.run.state.status == "finished"
    assert (engine.repo.work / "secret.local").exists()  # the session keeps what it had


def test_only_blocking_findings_go_back_and_only_once(make):
    engine, agent = make()
    minor = {**BLOCKING, "title": "Long name", "severity": "minor"}
    agent.then("lead", GOOD).then("reviewer", lambda _: {"findings": [BLOCKING, minor]})
    agent.then("lead", write(b="Y = 1\n"))
    engine.execute()
    assert "Fake data" in agent.prompts[2] and "Long name" not in agent.prompts[2]
    text = report_text(engine.run, engine.cfg)
    assert engine.run.state.status == "finished" and "Long name" in text and "Fake data" in text


def test_a_reviewer_works_on_a_copy(make):
    engine, agent = make()
    agent.then("lead", GOOD).then("reviewer", write(a="broken"))
    engine.execute()
    _, _, room, mounts = agent.asked[1]
    assert room.work != engine.repo.work and not mounts.write
    assert (engine.repo.work / "a.py").read_text() == "X = 1\n"
    log = git(f"--git-dir={mounts.git}", "diff", "--name-only", "HEAD~1", "HEAD")
    assert log.split() == ["a.py", "test_a.py"]


def test_the_sessions_own_git_holds_no_history(make, source):
    git("commit", "--allow-empty", "-q", "-m", "private words", cwd=source)
    engine, agent = make(ONLY_CHECKS)
    agent.then("lead", GOOD)
    engine.execute()
    own = f"--git-dir={agent.asked[0][3].git}"
    assert git(own, "log", "--all", "--format=%s %ae").strip() == "state agentic-harness@localhost"
    assert git(own, "show", "HEAD:test_base.py").startswith("def test_base")


@pytest.mark.parametrize("error", [CutOff("it said nothing for 45 minutes"), Outage("502"),
                                   UsageLimit("You've hit your limit")])  # fmt: skip
def test_goes_on_after_being_cut_off(make, error):
    slept = []
    engine, agent = make(ONLY_CHECKS)
    engine.sleep = slept.append
    agent.then("lead", lambda _: error).then("lead", GOOD)
    engine.execute()
    one, two = (ask for _, ask, _, _ in agent.asked)
    assert two.resume and one.session == two.session and str(error) in two.prompt
    assert slept[0] == (0 if type(error) is CutOff else 60 if type(error) is Outage else 600)
    assert engine.run.state.status == "finished"


def test_a_repair_that_was_cut_off_is_told_again_what_to_repair(make):
    engine, agent = make(ONLY_CHECKS)
    agent.then("lead", BAD).then("lead", lambda _: CutOff("killed")).then("lead", GOOD)
    engine.execute()
    assert "killed" in agent.prompts[2] and "assert 2 == 1" in agent.prompts[2]


def test_a_lost_session_is_replaced_and_told_where_the_notes_are(make):
    engine, agent = make(ONLY_CHECKS)

    def takes_notes(work):
        (work.parent / "notes" / "NOTES.md").write_text("a is done")
        return CutOff("prompt is too long")

    agent.then("lead", takes_notes).then("lead", GOOD)
    engine.execute()
    one, two = (ask for _, ask, _, _ in agent.asked)
    assert one.session != two.session and not two.resume
    assert "Build everything" in two.prompt and "/notes/NOTES.md`. Check" in two.prompt
    assert engine.run.state.session == two.session


def test_gives_up_when_it_only_gets_cut_off(make):
    engine, agent = make()
    for _ in range(5):
        agent.then("lead", lambda _: CutOff("killed"))
    with pytest.raises(Paused, match="5 times in a row"):
        engine.execute()
    engine, agent = make()
    agent.then("lead", lambda _: NeedsPerson("log in again"))
    with pytest.raises(Paused, match="log in"):
        engine.execute()
    engine, agent = make()
    for _ in range(40):
        agent.then("lead", lambda _: Outage("no route"))
    with pytest.raises(Paused, match="gave up waiting"):
        engine.execute()


def test_goes_on_after_a_crash(make):
    engine, agent = make(ONLY_CHECKS)

    def power_cut(work):
        GOOD(work)
        raise KeyboardInterrupt

    agent.then("lead", power_cut)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    session = agent.asked[0][1].session
    engine, agent = make(ONLY_CHECKS)
    agent.then("lead", lambda _: None)
    engine.execute()
    assert agent.asked[0][1].session == session and "was restarted" in agent.prompts[0]
    assert engine.run.state.status == "finished"


def test_stops_at_the_cap_during_a_session(make):
    engine, agent = make("[limits]\nbudget_usd = 1.0\n")
    watch = engine.watch(engine.run.dir / "logs" / "x.json")
    assert not watch.end()
    say(engine.run.dir / "sessions", "s", output_tokens=60_000)  # $1.20
    assert "cap is $1" in engine.must_stop()
    with pytest.raises(Paused, match="cap"):
        engine.execute()
    engine.run.state.budget_usd = 5.0
    assert not engine.must_stop()


def test_waits_for_the_window_and_stops_for_the_week(make):
    engine, _ = make()
    engine.meter.clock = lambda: 1000.0
    engine.meter.windows = {"five_hour": (2000.0, 0.8)}
    assert "80%" in engine.window_full() and not engine.must_stop()
    engine.sleep = lambda _: engine.meter.windows.clear()
    engine.wait_for_plan()
    engine.meter.windows = {"seven_day": (2000.0, 0.97)}
    assert "week" in engine.must_stop()
    engine.meter.windows, engine.meter.paid_credits = {}, True
    assert "paid credits" in engine.must_stop()


def test_a_new_project_without_a_manifest_can_start(make):
    engine, agent = make(ONLY_CHECKS + '[gate]\nsetup = ["cat needs.txt"]\n')

    def adds_the_manifest(work):
        GOOD(work)
        (work / "needs.txt").write_text("nothing")

    agent.then("lead", adds_the_manifest)
    engine.execute()
    assert "The install fails at the moment" in agent.prompts[0] and "needs.txt" in agent.prompts[0]
    assert engine.run.state.status == "finished"


def test_the_report_names_older_tests_that_changed(make):
    engine, agent = make(ONLY_CHECKS)
    agent.then("lead", write(test_base="def test_base():\n    pass\n"))
    engine.execute()
    assert "- test_base.py" in report_text(engine.run, engine.cfg)
