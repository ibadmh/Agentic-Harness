"""The commands, with the engine's sandbox and agent replaced by the fakes."""

import contextlib

import pytest
from conftest import CONFIG, FakeAgent, LocalSandbox, write

from agentic_harness import cli
from agentic_harness.claude import NeedsPerson
from agentic_harness.repo import git
from agentic_harness.state import Run

GOOD = write(a="X = 1\n")


@pytest.fixture
def agent(tmp_path, monkeypatch, source):
    fake, sent = FakeAgent(), []

    class Box(LocalSandbox):
        def __init__(self, *_):
            pass

        def running(self):
            return contextlib.nullcontext()

    monkeypatch.setenv("AGENTIC_HARNESS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(cli, "DockerSandbox", Box)
    monkeypatch.setattr(cli, "ClaudeCode", lambda *_: fake)
    monkeypatch.setattr(cli, "alert", sent.append)  # never the owner's own channel
    fake.sent = sent
    (source / "harness.toml").write_text(CONFIG)
    (source / "brief.md").write_text("Make a.py.")
    git("add", "-A", cwd=source)
    git("commit", "-q", "-m", "settings", cwd=source)
    return fake


def build(source, *more):
    return cli.main(["build", str(source), str(source / "brief.md"), "--name", "It!", *more])


def test_build_then_status_then_say(agent, source, capsys):
    agent.then("lead", GOOD).then("reviewer", lambda _: None)
    assert build(source) == 0
    ident = cli.runs()[0].name
    assert ident.endswith("-it") and "finished" in agent.sent[0]
    assert git("show", f"harness/{ident}:a.py", cwd=source) == "X = 1\n"
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"# {ident}: finished" in out and "| tests | passed |" in out

    with pytest.raises(SystemExit, match="--say"):
        cli.main(["resume", ident])
    agent.then("lead", write(a="X = 3\n"))
    assert cli.main(["resume", ident, "--say", "make it three"]) == 0
    assert "make it three" in agent.prompts[-1] and agent.asked[-1][1].resume
    assert git("show", f"harness/{ident}:a.py", cwd=source) == "X = 3\n"


def test_a_paused_run_goes_on(agent, source, capsys):
    agent.then("lead", lambda _: NeedsPerson("sign in again"))
    assert build(source, "--budget", "7") == 1
    folder = cli.runs()[0]
    assert Run.load(folder).state.status == "paused" and "sign in again" in agent.sent[0]
    assert cli.main(["resume"]) == 0  # only runs that were cut off, so a pause is respected
    assert "no run was cut off" in capsys.readouterr().out
    (folder / "notes" / "NOTES.md").write_text("half done \x1b[31m")
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "half done" in out and "\x1b" not in out
    agent.then("lead", GOOD).then("reviewer", lambda _: None)
    assert cli.main(["resume", folder.name, "--budget", "9"]) == 0
    assert Run.load(folder).state.budget_usd == 9


def test_a_run_that_was_cut_off_goes_on_by_itself(agent, source):
    def crash(_):
        raise KeyboardInterrupt

    agent.then("lead", crash)
    with pytest.raises(KeyboardInterrupt):
        build(source)
    agent.then("lead", GOOD).then("reviewer", lambda _: None)
    assert cli.main(["resume"]) == 0
    assert Run.load(cli.runs()[0]).state.status == "finished"


def test_refuses(agent, source, capsys, tmp_path, monkeypatch):
    (source / "harness.toml").write_text("")
    with pytest.raises(SystemExit, match="gate.checks"):
        build(source)
    (source / "harness.toml").unlink()
    with pytest.raises(SystemExit, match="init"):
        build(source)
    assert cli.main(["init", str(source)]) == 0
    assert cli.settings(source / "harness.toml").checks
    with pytest.raises(SystemExit, match="already exists"):
        cli.main(["init", str(source)])
    with cli.only_one(), pytest.raises(SystemExit, match="already working"):
        build(source)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    with pytest.raises(SystemExit, match="sign-in"):
        build(source)
    assert not cli.runs()


def test_a_plan_wins_over_a_key(agent, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    assert cli.secrets() == {"CLAUDE_CODE_OAUTH_TOKEN": "token"}
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    assert cli.login() == {"ANTHROPIC_API_KEY": "key"} and "per token" in capsys.readouterr().out
    path = cli.save_credential("CLAUDE_CODE_OAUTH_TOKEN", "stored")
    cli.save_credential("OTHER", "x")
    assert cli.secrets() == {"CLAUDE_CODE_OAUTH_TOKEN": "stored"}
    path.chmod(0o644)
    with pytest.raises(cli.ConfigError, match="chmod 600"):
        cli.secrets()
