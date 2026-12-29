import contextlib
import json
import tomllib
from types import SimpleNamespace

import pytest
from conftest import CONFIG, LocalSandbox, task, write

from agentic_harness import cli, runner
from agentic_harness.config import ConfigError, parse
from agentic_harness.repo import git
from agentic_harness.report import report_text
from agentic_harness.state import DONE, NEEDS_HUMAN, QUEUED, Case, Finding, Run, RunState

PLAN, KEY, HOOK = "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "DISCORD_WEBHOOK_URL"
URL = "https://discord.com/api/webhooks/1/abc-DEF_2"
TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
GOOD_A = "def f():\n    return 1\n"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for name in (PLAN, KEY, HOOK):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("AGENTIC_HARNESS_HOME", str(path))
    return path


def credentials(home, *lines):
    path = home / "credentials"
    path.write_text("".join(f"{x}\n" for x in lines))
    path.chmod(0o600)
    return path


# -- signing in and the webhook --------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "file", "expected"),
    [
        ({PLAN: "e", KEY: "k"}, [f"{PLAN}=f", f"{KEY}=fk"], {PLAN: "e"}),
        ({KEY: "k"}, [f"{KEY}=fk", f"{PLAN}=f"], {PLAN: "f"}),
        ({KEY: "k"}, [f"{KEY}=fk"], {KEY: "fk"}),
        ({KEY: "k"}, ["# mine", "OTHER=x"], {KEY: "k"}),
        ({}, [], {}),
    ],
)
def test_a_stored_plan_sign_in_beats_a_stray_api_key(home, monkeypatch, env, file, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    credentials(home, *file)
    assert runner.secrets() == expected
    assert bool(runner.billing_note(expected)) == (KEY in expected)


def test_credentials_that_others_can_read_are_refused(home):
    credentials(home, f"{PLAN}=f").chmod(0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        runner.secrets()


def test_saving_one_credential_keeps_the_other_lines(home):
    path = credentials(home, "# mine", f"{PLAN}=old", "odd line", f"{PLAN}=older", f"{KEY}=k")
    runner.save_credential(PLAN, "new")
    runner.save_credential(HOOK, URL)
    assert path.read_text().splitlines() == [
        "# mine", f"{PLAN}=new", "odd line", f"{KEY}=k", f"{HOOK}={URL}",
    ]  # fmt: skip
    assert path.stat().st_mode & 0o777 == 0o600
    assert runner.webhook() == URL


def test_signing_in_keeps_the_webhook(home, monkeypatch):
    path = credentials(home, f"{HOOK}={URL}")
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(cli, "read_hidden", lambda _: "sk-ant-oat-1")
    monkeypatch.setattr(cli, "rejected", lambda *a: "")
    assert cli.main(["sign-in"]) == 0
    assert path.read_text() == f"{HOOK}={URL}\n{PLAN}=sk-ant-oat-1\n"


def test_the_webhook_is_tested_and_then_saved(home, monkeypatch, capsys):
    sent = []

    def urlopen(request, timeout):
        sent.append((request.full_url, json.loads(request.data)))
        return contextlib.nullcontext(SimpleNamespace(status=204))

    monkeypatch.setattr(cli.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(cli, "read_hidden", lambda _: URL)
    assert cli.main(["set-webhook"]) == 0
    assert sent[0][0] == URL and sent[0][1]["content"]
    assert runner.webhook() == URL
    assert "abc-DEF" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "url",
    [
        "http://discord.com/api/webhooks/1/a",
        "https://discord.com.evil.example/api/webhooks/1/a",
        "https://discord.com@evil.example/api/webhooks/1/a",
        "https://evil.example/https://discord.com/api/webhooks/1/a",
        "https://discord.com/api/users/1",
        "",
    ],
)
def test_other_addresses_are_not_a_webhook(home, monkeypatch, url):
    monkeypatch.setattr(cli, "read_hidden", lambda _: url)
    monkeypatch.setattr(cli, "send_test", lambda _: pytest.fail("sent"))
    with pytest.raises(SystemExit, match="nothing was saved"):
        cli.main(["set-webhook"])
    assert not (home / "credentials").exists()


def test_a_webhook_that_does_not_work_is_not_saved(home, monkeypatch, capsys):
    def urlopen(request, timeout):
        raise cli.HTTPError(request.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr(cli.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(cli, "read_hidden", lambda _: URL)
    with pytest.raises(SystemExit, match=r"HTTP 404\); nothing was saved"):
        cli.main(["set-webhook"])
    assert runner.webhook() == ""


# -- init and plan ---------------------------------------------------------------------------


def test_init_never_overwrites_a_file(tmp_path):
    (tmp_path / "harness.toml").write_text("mine")
    assert cli.main(["init", str(tmp_path)]) == 0
    assert (tmp_path / "harness.toml").read_text() == "mine"
    assert "| ID |" in (tmp_path / "design.md").read_text()
    assert cli.main(["init", str(tmp_path)]) == 1


def test_the_starter_is_valid_with_and_without_its_options():
    assert parse(cli.STARTER).workers == 1
    lines = [
        line.removeprefix("# ") if " = " in line or line.startswith("# [") else line
        for line in cli.STARTER.splitlines()
    ]
    cfg = parse("\n".join(lines))
    assert (cfg.workers, cfg.parallel_checks, cfg.checks[0].paths) == (3, 2, ("backend/*",))
    assert cfg.app_url and tomllib.loads("\n".join(lines))


@pytest.fixture
def planning(source, tmp_path, monkeypatch):
    """`plan` up to the point where the paid session would start."""
    (source / "harness.toml").write_text(CONFIG)
    design = tmp_path / "design.md"
    design.write_text("Build a thing.")
    monkeypatch.setenv(PLAN, "x")
    monkeypatch.setattr(cli, "with_engine", lambda folder, action: True)
    return ["plan", str(source), "--design", str(design)]


def test_a_design_without_cases_stops_before_anything_is_paid(planning):
    with pytest.raises(SystemExit, match="no test case table") as stop:
        cli.main(planning)
    assert "--no-cases" in str(stop.value)
    assert runner.runs() == []
    assert cli.main([*planning, "--no-cases"]) == 0
    assert Run.load(runner.runs()[0]).state.cases == []


def add_case(planning, how):
    table = "| ID | Feature | Steps | Expected | Kind | How |\n|---|---|---|---|---|---|\n"
    with open(planning[-1], "a") as f:
        f.write(f"\n## Test cases\n\n{table}| TC-01 | f | s | e | normal | {how} |\n")


def test_the_cases_of_a_design_are_kept_in_the_run(planning):
    add_case(planning, "unit")
    assert cli.main(planning) == 0
    assert Run.load(runner.runs()[0]).state.cases == [Case("TC-01", "f", "s", "e")]


def test_a_browser_case_needs_an_app(planning, source):
    add_case(planning, "browser")
    with pytest.raises(SystemExit, match="TC-01: there is no app"):
        cli.main(planning)
    assert runner.runs() == []
    app = '[app]\nstart = "x"\nurl = "http://localhost:1"\n'
    (source / "harness.toml").write_text(app + CONFIG)
    assert cli.main(planning) == 0


# -- approve ---------------------------------------------------------------------------------


@pytest.fixture
def saved(home):
    """A run in the harness's own folder, as `approve` finds it."""

    def build(status, *tasks, config=CONFIG, **fields):
        state = RunState("r", "/nowhere", "base", "harness/r", status=status, **fields)
        state.tasks = list(tasks)
        return Run.create(home / "runs" / "r", state, "design", config).dir

    return build


def test_a_run_at_its_cap_needs_a_higher_one(saved):
    folder = saved("paused", task("a"), spend_usd=150.2)
    for arguments in ([], ["--budget", "100"], ["--budget", "0"]):
        with pytest.raises(SystemExit, match=r"--budget \d+"):
            cli.main(["approve", "r", *arguments])
        assert Run.load(folder).state.status == "paused"
    assert cli.main(["approve", "r", "--budget", "200"]) == 0
    state = Run.load(folder).state
    assert (state.status, state.budget_usd) == ("approved", 200)


def test_a_budget_of_zero_goes_back_to_the_setting(saved):
    folder = saved("paused", task("a"), spend_usd=5, budget_usd=5)
    assert cli.main(["approve", "r", "--budget", "0"]) == 0
    assert Run.load(folder).state.budget_usd == 0


@pytest.mark.parametrize("amount", ["-1", "nan", "inf", "lots"])
def test_a_budget_must_be_an_amount(saved, amount):
    saved("paused", task("a"))
    with pytest.raises(SystemExit):
        cli.main(["approve", "r", f"--budget={amount}"])


def test_approving_again_loses_no_findings_and_gives_fresh_tries(saved):
    a = task("a")
    a.status, a.attempts, a.note, a.blocked = NEEDS_HUMAN, 5, "n", "b"
    a.history, a.alerted, a.merge_tries, a.solo = [{"attempt": 1}], True, 2, True
    found = [Finding("F1", "t"), Finding("F2", "u", status="dismissed")]
    folder = saved(
        "finished", a, reviewed=True, review_round=2, open_findings=["t"], findings=found
    )
    cli.main(["approve", "r"])
    state = Run.load(folder).state
    assert state.tasks == [task("a")]
    assert state.findings == found and state.open_findings == ["t"]
    assert not state.reviewed and state.review_round == 0


def test_resuming_a_pause_does_not_hand_out_more_review_rounds(saved):
    folder = saved("paused", task("a"), review_round=2, findings=[Finding("F1", "t")])
    cli.main(["approve", "r"])
    assert Run.load(folder).state.review_round == 2


# -- adopt -----------------------------------------------------------------------------------


@pytest.fixture
def given_up(make, home, source, monkeypatch):
    """A finished run whose task a was given up, and a person's branch in the source repo."""

    class Box(LocalSandbox):
        def __init__(self, cfg, run_dir, standby, login):
            super().__init__(run_dir / "work")

        def running(self):
            return contextlib.nullcontext(self)

    monkeypatch.setattr(runner, "DockerSandbox", Box)
    engine, agent = make(task("a"), task("b", "a"))
    agent.then("tester", write(test_a=TEST_A))
    for role in ("builder",) * 4 + ("escalation",):
        agent.then(role, write(a="def f():\n    return 0\n"))
    engine.execute()
    assert engine.run.state.tasks[0].status == NEEDS_HUMAN
    (home / "runs").mkdir()
    folder = engine.run.dir.rename(home / "runs" / "r")
    git("switch", "-q", "-c", "fix", cwd=source)
    return folder


def commit(source, **files):
    write(**files)(source)
    git("add", "-A", cwd=source)
    git("commit", "-q", "-m", "fix", cwd=source)


def snapshot(folder):
    head = git(f"--git-dir={folder / 'git'}", "rev-parse", "HEAD")
    files = {p.name: p.read_text() for p in (folder / "work").glob("*.*")}
    return head, files, json.loads((folder / "run.json").read_text())


def test_a_persons_fix_becomes_the_result_of_a_given_up_task(given_up, source, capsys):
    commit(source, a=GOOD_A)
    commit(source, test_a=TEST_A)  # a branch may hold several commits
    before = git("for-each-ref", cwd=source)
    assert cli.main(["adopt", "r", "a", "fix"]) == 0
    state = Run.load(given_up).state
    assert [t.status for t in state.tasks] == [DONE, QUEUED]
    assert (given_up / "work" / "a.py").read_text() == GOOD_A
    assert state.tasks[0].commit == snapshot(given_up)[0].strip()
    assert "should have its own" in capsys.readouterr().out
    assert git("for-each-ref", cwd=source) == before
    assert cli.main(["approve", "r"]) == 0


def test_a_fix_that_fails_the_gate_changes_nothing(given_up, source, capsys):
    before = snapshot(given_up)
    commit(source, a="def f():\n    return 7\n", test_a=TEST_A)
    assert cli.main(["adopt", "r", "a", "fix"]) == 1
    assert snapshot(given_up) == before
    assert "assert 7 == 1" in capsys.readouterr().err


def test_a_fix_that_conflicts_changes_nothing(given_up, source, capsys):
    git("switch", "-q", "--orphan", "other", cwd=source)
    commit(source, a=GOOD_A)
    before = snapshot(given_up)
    assert cli.main(["adopt", "r", "a", "other"]) == 1  # unrelated history
    git("switch", "-q", "fix", cwd=source)
    commit(source, test_base="def test_base():\n    assert 1\n")
    work = given_up / "work"
    (work / "test_base.py").write_text("def test_base():\n    assert 2\n")
    history = [f"--git-dir={given_up / 'git'}", f"--work-tree={work}"]
    git(*history, "commit", "-qam", "theirs", cwd=work)
    before = snapshot(given_up)
    assert cli.main(["adopt", "r", "a", "fix"]) == 1
    assert snapshot(given_up) == before
    assert "conflicts with the run's own code in test_base.py" in capsys.readouterr().err


def test_a_fix_without_tests_says_so(given_up, source):
    commit(source, a=GOOD_A)
    assert cli.main(["adopt", "r", "a", "fix"]) == 0
    done = Run.load(given_up).state.tasks[0]
    assert "no tests of its own at test_a.py" in done.note and done.acceptance == []


def test_a_fix_that_nothing_can_check_is_refused(given_up, source, capsys):
    run = Run.load(given_up)
    run.state.baseline_failing = ["all"]
    run.save()
    commit(source, a=GOOD_A)
    assert cli.main(["adopt", "r", "a", "fix"]) == 1
    assert "nothing here can check it" in capsys.readouterr().err


def test_a_commit_without_changes_is_refused(given_up, capsys):
    assert cli.main(["adopt", "r", "a", "fix"]) == 1
    assert "no changes" in capsys.readouterr().err


def test_packages_are_installed_again_after_a_refused_fix(given_up, source):
    (given_up / "config.toml").write_text(
        CONFIG.replace("[gate]", '[gate]\nsetup = ["true"]\nsetup_inputs = ["needs.py"]')
    )
    run = Run.load(given_up)
    run.state.setup_hash = "old"
    run.save()
    commit(source, needs="", a="broken = 1\n", test_a=TEST_A)
    assert cli.main(["adopt", "r", "a", "fix"]) == 1
    assert Run.load(given_up).state.setup_hash == ""


def test_only_a_given_up_task_can_be_adopted(given_up, source):
    commit(source, a=GOOD_A)
    with pytest.raises(SystemExit, match="b is queued"):
        cli.main(["adopt", "r", "b", "fix"])
    with pytest.raises(SystemExit, match="no task z"):
        cli.main(["adopt", "r", "z", "fix"])


def test_adopt_needs_a_known_commit_and_an_idle_harness(given_up, capsys):
    assert cli.main(["adopt", "r", "a", "nope"]) == 1
    assert "no commit or branch called nope" in capsys.readouterr().err
    held = runner.lock()
    with pytest.raises(SystemExit, match="already working"):
        cli.main(["adopt", "r", "a", "fix"])
    del held


@pytest.mark.parametrize(("name", "plan"), [(PLAN, True), (KEY, False)])
def test_only_a_plan_sign_in_has_usage_windows(given_up, name, plan):
    with runner.opened(Run.load(given_up), {name: "x"}) as engine:
        assert engine.agent.plan is plan


def test_a_note_names_the_cases_that_the_fix_does_not_test(given_up, source):
    run = Run.load(given_up)
    run.state.tasks[0].cases = [Case("TC-01"), Case("TC-02")]
    run.save()
    commit(source, a=GOOD_A, test_a=TEST_A.replace("test_f", "test_tc_01_f"))
    assert cli.main(["adopt", "r", "a", "fix"]) == 0
    assert "No test names TC-02." in Run.load(given_up).state.tasks[0].note


# -- the report ------------------------------------------------------------------------------


def test_a_plain_run_has_a_short_report(saved):
    a = task("a")
    a.status = DONE
    text = report_text(Run.load(saved("finished", a)))
    assert [x for x in text.splitlines() if x.startswith("#")] == ["# Report for r", "## Done"]


def test_the_report_says_what_things_cost_and_what_failed(saved):
    a, b = task("a"), task("b")
    a.status, a.cases = DONE, [Case("TC-01"), Case("TC-02")]
    a.history = [{"checks": ["tests", "lint"]}, {"checks": ["tests"], "timed_out": True}, {}]
    b.status, b.blocked, b.note = NEEDS_HUMAN, "there is no database", "log"
    found = [
        Finding("F1", "x", status="fixed"),
        Finding("F2", "slow", "a.py"),
        Finding("F3", "odd", status="dismissed", note="by design"),
    ]
    folder = saved("finished", a, b, findings=found)
    child = folder / "children" / "a"
    (child / "logs").mkdir(parents=True)
    session = {"event": "session", "role": "builder", "cost_usd": 1.5}
    lines = [session, {"event": "ask", "role": "builder"}, {**session, "estimated": True}]
    (folder / "events.jsonl").write_text("\n".join(map(json.dumps, lines)) + '\n{"event": "ses')
    (child / "events.jsonl").write_text(json.dumps({**session, "role": "tester"}) + "\n")
    hosts = [{"host": "pypi.org"}, {"host": "pypi.org"}, {"host": "\x1b[2J"}, {}, []]
    (child / "logs" / "network.jsonl").write_text("\n".join(map(json.dumps, hosts)))
    text = report_text(Run.load(folder))
    for expected in (
        "The builder says it cannot be done as written: there is no database",
        "## Cost: 3 sessions",
        "- builder: $3.00 in 2 sessions, 1 of them cut off and estimated",
        "- tester: $1.50 in 1 session\n",
        "- a: 3 failed attempts: tests 2x, lint 1x, ran out of time 1x",
        "## Review findings: 1 fixed, 1 open, 1 dismissed",
        "- open: slow (a.py)",
        "- dismissed: odd. by design",
        "- a (done): TC-01, TC-02",
        "## Internet: 3 requests",
        "- pypi.org: 2",
        "- (not a host name): 1",
    ):
        assert expected in text
    assert "\x1b" not in text
