"""Checks the walls of the real containers. Skipped where there is no Docker or no image."""

import dataclasses
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentic_harness import app
from agentic_harness.config import parse
from agentic_harness.network import docker
from agentic_harness.sandbox import DockerSandbox
from agentic_harness.standby import Standby
from agentic_harness.state import Case, Task

pytestmark = pytest.mark.docker
CFG = parse("[gate]\ntimeout_minutes = 1\n")


@pytest.fixture
def box(tmp_path):
    try:
        found = subprocess.run(["docker", "image", "inspect", CFG.image], capture_output=True)
    except FileNotFoundError:
        pytest.skip("no Docker")
    if found.returncode != 0:
        pytest.skip("no sandbox image; run: agentic-harness build-image")
    (tmp_path / "work").mkdir()
    folder = tmp_path.rename(tmp_path.with_name(f"t{abs(hash(tmp_path)) % 10**8}"))
    sandbox = DockerSandbox(CFG, folder, Standby(None), {"ANTHROPIC_API_KEY": "sk-test"})
    with sandbox.running():
        yield sandbox


def test_scout_command(box):
    log = box.run_dir / "log"
    (box.run_dir / "work" / "a.py").write_text("LIMIT = 5\n")
    box.on_question = lambda q, look: q + " -> " + look(["grep", "-rn", "LIMIT", "."])
    script = "scout where is LIMIT; touch /answers/x || echo no; ln -s /etc/passwd /ask/" + "a" * 32
    out = box.agent(["bash", "-c", script + "; sleep 1"], "", log, writable=True, minutes=1)
    assert "where is LIMIT -> ./a.py:1:LIMIT = 5" in out.text and "no" in out.text
    assert not list((box.run_dir / "answers").glob("a" * 32))

    def broken(question, look):
        raise ConnectionRefusedError

    box.on_question = broken
    out = box.agent(["scout", "x"], "", log, writable=True, minutes=1)
    assert "Search yourself" in out.text


def test_walls(box, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "from-the-host")
    log = box.run_dir / "log"
    work = box.run_dir / "work"

    # A check has no network and no secrets, and its files belong to the person running it.
    out = box.check("env; echo hi > made; curl -sS -m 5 https://pypi.org || echo offline", log)
    assert "offline" in out.text and "sk-test" not in out.text and "from-the-host" not in out.text
    assert (work / "made").owner()

    # Setup reaches the proxy, which refuses other hosts, and there is no way around it.
    curl = "curl -sS -m 8 -o /dev/null -w '%{http_connect}' "
    out = box.setup(f"env; {curl} https://example.com; {curl} --noproxy '*' https://1.1.1.1", log)
    assert "403" in out.text and "sk-test" not in out.text
    assert "Failed to connect" in out.text or "Could not" in out.text or "timed out" in out.text

    # A session gets the one sign-in and its prompt. The repo is read-only when it should be.
    script = 'cat; echo " $ANTHROPIC_API_KEY"; touch /work/no || echo readonly; id -u'
    out = box.agent(["bash", "-c", script], "the prompt", log, writable=False, minutes=1)
    assert "the prompt sk-test" in out.text and "readonly" in out.text

    assert box.check("exit 7", log).code == 7
    out = box.agent(["sleep", "60"], "", log, writable=True, minutes=0.05)
    assert out.timed_out

    # Standby freezes a running container, and the frozen time does not use up its limit.
    flag = box.run_dir / "STANDBY"
    box.standby = Standby(flag)
    script = "for i in $(seq 8); do sleep 1; done; echo finished"
    with ThreadPoolExecutor() as pool:
        job = pool.submit(box.agent, ["bash", "-c", script], "", log, writable=True, minutes=0.25)
        time.sleep(3)
        flag.touch()
        time.sleep(12)
        assert "Paused" in docker("ps", "--filter", f"name=^{box.prefix}[.]")
        flag.unlink()
        assert "finished" in job.result().text

    left = docker("ps", "-q", "--filter", f"name=^{box.prefix}[.]")
    assert len(left.split()) == 1  # only the proxy


PAGE = """<!doctype html><title>Shop</title><button onclick="n.textContent=1">Buy</button>
<p id=n>0</p><p id=w></p><script>w.textContent = innerWidth</script>"""
TEST = """import { test, expect } from '@playwright/test';
test.use({ viewport: { width: 390, height: 844 } });
test('ID on a phone', async ({ page }) => {
  await page.goto('http://localhost:3000');
  await page.getByRole('button', { name: 'Buy' }).click();
  await expect(page.locator('#w')).toHaveText('390');
  await expect(page.locator('#n')).toHaveText('COUNT', { timeout: 1000 });
  await page.screenshot({ path: '/work/.harness/shots/ID.png' });
});
"""
SERVE = "python3 -m http.server -d site 3000"


def with_app(start, seconds=20):
    return parse(
        f"[app]\nstart = {json.dumps(start)}\nurl = 'http://localhost:3000'\n"
        f"ready_seconds = {seconds}\n"
    )


def test_an_app_is_used_in_a_real_browser(box):
    work, log = box.run_dir / "work", box.run_dir / "log"
    (work / "site").mkdir()
    (work / "site" / "index.html").write_text(PAGE)
    for ident, count in (("good", "1"), ("bad", "2")):
        text = TEST.replace("ID", ident).replace("COUNT", count)
        (work / f"{ident}.spec.ts").write_text(text)
    task = Task("T1", "t", "d", cases=[Case("good", how="browser"), Case("bad", how="browser")])

    def check(start, name):
        script = app.for_task(with_app(start), task, f"playwright test {name}.spec.ts")
        return box.check(script, log)

    out = check(f"sleep 3; {SERVE}", "good")  # a slow start, and no network at all
    assert out.code == 0 and "1 passed" in out.text
    out = check(SERVE, "bad")
    assert out.code == 1 and "1 failed" in out.text and "DID NOT START" not in out.text
    assert app.collect_shots(work, box.run_dir, task) == ["bad"]
    assert (box.run_dir / "shots" / "T1" / "good.png").stat().st_size > 1000
    out = check("echo no such module; exit 1", "good")
    assert out.code == app.NOT_READY and "no such module" in out.text


def test_a_session_uses_the_browser_on_localhost_and_the_web(box):
    work, log = box.run_dir / "work", box.run_dir / "log"
    (work / "index.html").write_text(PAGE)
    script = """python3 -m http.server 3000 >/dev/null 2>&1 & sleep 1
    playwright-cli open http://localhost:3000; playwright-cli click e2; playwright-cli snapshot
    playwright-cli goto https://pypi.org/simple/pip/; playwright-cli close"""
    out = box.agent(["bash", "-c", script], "", log, writable=True, minutes=1)
    assert "Page Title: Shop" in out.text and "Page Title: Links for pip" in out.text


def test_running_out_of_memory_is_named(box):
    box.cfg = dataclasses.replace(box.cfg, memory="200m")
    log, hungry = box.run_dir / "log", "python3 -c 'x = b\"x\" * 10**9'"
    assert box.check(f"exec {hungry}", log).code == 137
    out = box.check(app.wrap(with_app("python3 -m http.server 3000"), f"{hungry}; exit 1"), log)
    assert out.code == 137 and "OUT OF MEMORY" in out.text
