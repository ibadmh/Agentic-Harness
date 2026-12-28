"""Starting the project's app for a command, its screenshots, and ending a finished session."""

import json
import os
import socket
import subprocess
import sys
import time
from importlib import resources

import pytest

from agentic_harness import app, sandbox
from agentic_harness.config import parse
from agentic_harness.sandbox import DockerSandbox, Output
from agentic_harness.standby import Standby
from agentic_harness.state import Case, Task

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
SERVER = f"{sys.executable} -m http.server --bind 127.0.0.1"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def settings(start, port, seconds=10):
    return parse(
        f"[app]\nstart = {json.dumps(start)}\nurl = 'http://127.0.0.1:{port}'\n"
        f"ready_seconds = {seconds}\n"
    )


def task_with(*cases):
    return Task(id="T1", title="t", description="d", cases=list(cases))


def bash(script, cwd):
    # A proxy that does not exist: the wait must never go through one.
    env = {**os.environ, "http_proxy": "http://127.0.0.1:9", "NO_PROXY": ""}
    p = subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )
    return Output(p.returncode, p.stdout + p.stderr)


def refused(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def test_the_app_runs_only_while_the_command_does(tmp_path):
    port = free_port()
    (tmp_path / "hello.txt").write_text("it's here")
    # The server is a grandchild of the start command, as with `npm run dev`.
    cfg = settings(f"bash -c '{SERVER} {port}; true'", port)
    get = f"curl -s --noproxy '*' http://127.0.0.1:{port}/hello.txt"
    out = bash(app.wrap(cfg, get), tmp_path)
    assert out.code == 0 and "it's here" in out.text
    assert refused(port)

    out = bash(app.wrap(cfg, "echo 'one test failed'; exit 3"), tmp_path)
    assert out.code == 3 and "one test failed" in out.text
    assert "GET / HTTP" in out.text  # the app's own log helps to explain a failed test
    assert refused(port)


def test_a_slow_app_is_waited_for(tmp_path):
    port = free_port()
    out = bash(app.wrap(settings(f"sleep 2; {SERVER} {port}", port), "echo ran"), tmp_path)
    assert out.code == 0 and "ran" in out.text


def test_an_app_that_never_answers_is_not_a_failed_test(tmp_path):
    port = free_port()
    start = time.monotonic()
    out = bash(app.wrap(settings("echo no module; exit 1", port, 30), "echo ran"), tmp_path)
    assert time.monotonic() - start < 10  # a crash is noticed at once
    assert out.code == app.NOT_READY and "ran\n" not in out.text
    assert "THE APP DID NOT START" in out.text and "no module" in out.text
    assert "exit code 1" in out.text

    out = bash(app.wrap(settings("echo busy; sleep 60", port, 2), "echo ran"), tmp_path)
    assert out.code == app.NOT_READY and "busy" in out.text and "2 seconds" in out.text


def test_an_app_that_only_gives_errors_is_not_ready(tmp_path):
    port = free_port()
    (tmp_path / "broken.py").write_text(
        "from http.server import *\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self): self.send_error(500)\n"
        f"HTTPServer(('127.0.0.1', {port}), H).serve_forever()\n"
    )
    cfg = settings(f"{sys.executable} broken.py", port, 2)
    out = bash(app.wrap(cfg, "echo ran"), tmp_path)
    assert out.code == app.NOT_READY and "500" in out.text


def test_a_taken_port_is_noticed(tmp_path):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        out = bash(app.wrap(settings(f"{SERVER} {port}", port), "echo ran"), tmp_path)
    assert out.code == app.NOT_READY and "already in use" in out.text and "ran\n" not in out.text


def test_an_app_that_dies_during_the_tests_is_named(tmp_path):
    port = free_port()
    cfg = settings(f"timeout 2 {SERVER} {port}", port)
    out = bash(app.wrap(cfg, "sleep 4; exit 1"), tmp_path)
    assert out.code == 1 and "THE APP STOPPED" in out.text


def test_only_tasks_with_a_browser_case_need_the_app():
    cfg = settings("npm run dev", 3000)
    browser, unit = Case("TC-01", how="browser"), Case("TC-02", how="unit")
    assert "npm run dev" in app.for_task(cfg, task_with(browser), "npx playwright test")
    assert app.for_task(cfg, task_with(unit), "pytest") == "pytest"
    assert app.for_task(parse(""), task_with(browser), "pytest") == "pytest"

    text = app.notes(cfg, task_with(browser, unit))
    assert "npm run dev" in text and "http://127.0.0.1:3000" in text
    assert "/work/.harness/shots/TC-01.png" in text and "TC-02" not in text
    assert "playwright-cli" in text and len(text.splitlines()) < 12
    assert app.notes(cfg, task_with(unit)) == app.notes(parse(""), task_with(browser)) == ""


def test_sessions_are_told_the_version_in_the_image():
    text = resources.files("agentic_harness").joinpath("docker/Dockerfile").read_text()
    assert f"@playwright/test@{app.VERSION} " in text


def test_screenshots_are_collected_with_care(tmp_path):
    work, run_dir = tmp_path / "work", tmp_path / "run"
    shots = work / ".harness" / "shots"
    shots.mkdir(parents=True)
    run_dir.mkdir()
    names = ["good", "none", "text", "huge", "link", "folder", "../../../secret"]
    task = task_with(*[Case(n, how="browser") for n in names], Case("unit", how="unit"))
    (shots / "good.png").write_bytes(PNG)
    (shots / "text.png").write_text("not a picture")
    (shots / "huge.png").write_bytes(PNG + b"\0" * 5_000_000)
    (tmp_path / "secret.png").write_bytes(PNG)
    (shots / "link.png").symlink_to(tmp_path / "secret.png")
    (shots / "folder.png").mkdir()
    saved = run_dir / "shots" / "T1"
    assert app.collect_shots(work, run_dir, task) == names[1:]
    assert [p.name for p in saved.iterdir()] == ["good.png"]
    assert (saved / "good.png").read_bytes() == PNG

    # The next folder of the same task has other pictures, and does not undo the first.
    (tmp_path / "second").mkdir()
    assert app.collect_shots(tmp_path / "second", run_dir, task) == names
    assert (saved / "good.png").exists()

    # An older picture must not stand in for one that is missing now.
    app.clear_shots(work, run_dir, task)
    assert not (work / ".harness" / "shots").exists()
    assert app.collect_shots(work, run_dir, task) == names
    assert not saved.exists()

    # Nor may the folder itself lead out of the project.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "good.png").write_bytes(PNG)
    shots.symlink_to(elsewhere)
    assert "good" in app.collect_shots(work, run_dir, task)
    app.clear_shots(work, run_dir, task)
    assert (elsewhere / "good.png").exists() and not shots.is_symlink()
    (work / ".harness").rmdir()
    (elsewhere / "shots").mkdir()
    (work / ".harness").symlink_to(elsewhere)
    app.clear_shots(work, run_dir, task)
    assert (elsewhere / "shots").exists() and "good" in app.collect_shots(work, run_dir, task)


FAKE_DOCKER = """#!/bin/bash
echo "$@" >> "$FAKE/calls"
case $1 in
  run) echo $$ > "$FAKE/pid"; exec bash "$FAKE/session" ;;
  rm) kill -9 $(cat "$FAKE/pid") ;;
esac
"""


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    """A `docker` whose containers are plain local processes."""
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text(FAKE_DOCKER)
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE", str(folder))
    monkeypatch.setattr(sandbox, "ANSWERED_SECONDS", 1)
    (tmp_path / "work").mkdir()

    def run(session, minutes=1.0):
        (folder / "session").write_text(session)
        box = DockerSandbox(parse(""), tmp_path, Standby(None), {})
        start = time.monotonic()
        out = box.agent(["claude"], "", tmp_path / "log", writable=True, minutes=minutes)
        return out, time.monotonic() - start, (folder / "calls").read_text()

    return run


RESULT = json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.5})


def test_a_session_ends_soon_after_its_answer(fake_docker):
    out, seconds, _ = fake_docker(f"echo '{RESULT}'; exec sleep 50")
    assert seconds < 15 and not out.timed_out and out.code == 0
    assert '"total_cost_usd": 0.5' in out.text


def test_the_time_limit_does_not_discard_an_answer(fake_docker, monkeypatch):
    monkeypatch.setattr(sandbox, "ANSWERED_SECONDS", 30)
    out, _, _ = fake_docker(f"echo '{RESULT}'; exec sleep 50", minutes=0.02)
    assert not out.timed_out and out.code == 0


def test_other_lines_do_not_end_a_session(fake_docker):
    quote = json.dumps({"type": "user", "content": RESULT})
    out, _, _ = fake_docker(f"echo '{quote}'; echo 'type result'; sleep 5; echo '{RESULT}'")
    assert out.code == 0 and out.text.rstrip().endswith(RESULT)


def test_a_session_that_goes_on_after_a_result_is_left_alone(fake_docker):
    """A background command that ends wakes the session up for another turn."""
    more = json.dumps({"type": "assistant"})
    last = RESULT.replace("0.5", "0.7")
    out, _, _ = fake_docker(f"echo '{RESULT}'; echo '{more}'; sleep 5; echo '{last}'")
    assert "0.7" in out.text


def test_a_check_can_run_in_another_folder(fake_docker, tmp_path):
    fake_docker("true")
    box = DockerSandbox(parse(""), tmp_path, Standby(None), {})
    box.check("true", tmp_path / "log", work=tmp_path / "copy")
    calls = (tmp_path / "bin" / "calls").read_text().splitlines()
    assert f"{tmp_path / 'work'}:/work" in calls[0] and f"{tmp_path / 'copy'}:/work" in calls[-1]
