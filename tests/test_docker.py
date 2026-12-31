"""Checks the walls of the real containers. Skipped where there is no Docker or no image."""

import json
import subprocess
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_harness.config import parse
from agentic_harness.network import SandboxError, docker, own_addresses
from agentic_harness.repo import Repo, git
from agentic_harness.sandbox import DockerSandbox, Mounts, Room, Watch
from agentic_harness.standby import Standby

pytestmark = pytest.mark.docker
CFG = parse("")
WATCH = {"minutes": 1.0}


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
    sandbox = DockerSandbox(CFG, folder, {"ANTHROPIC_API_KEY": "sk-test"})
    with sandbox.running():
        yield sandbox


def room(box):
    return Room(box.run_dir / "work", box.run_dir / "deps")


def check(box, script, **watch):
    return box.check(script, room(box), box.run_dir / "log", Watch(**{**WATCH, **watch}))


def setup(box, script):
    return box.setup(script, room(box), box.run_dir / "log", Watch(**WATCH))


def session(box, script, prompt="", read=None, **watch):
    for name in ("own", "sessions", "notes", "brief"):
        (box.run_dir / name).mkdir(exist_ok=True)
    mounts = Mounts(box.run_dir / "own", box.run_dir / "sessions",
                    read={"/brief": box.run_dir / "brief"},
                    write={"/notes": box.run_dir / "notes"})  # fmt: skip
    log, args = box.run_dir / "log", ["bash", "-c", script]
    return box.agent(args, prompt, room(box), mounts, log, Watch(**{**WATCH, **watch}))


def test_walls(box, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "from-the-host")
    # A check has no network and no secrets, and its files belong to the person running it.
    out = check(box, "env; echo hi > made; curl -sS -m 5 https://pypi.org || echo offline")
    assert "offline" in out.text and "sk-test" not in out.text and "from-the-host" not in out.text
    assert (box.run_dir / "work" / "made").owner()

    # Setup reaches the proxy, which refuses other hosts, and there is no way around it.
    curl = "curl -sS -m 8 -o /dev/null -w '%{http_connect}' "
    out = setup(box, f"env; {curl} https://example.com; {curl} --noproxy '*' https://1.1.1.1")
    assert "403" in out.text and "sk-test" not in out.text
    assert "Failed to connect" in out.text or "Could not" in out.text or "timed out" in out.text

    # A session gets a stand-in for the sign-in, and cannot change what it was asked for.
    out = session(box, 'cat; echo " $ANTHROPIC_API_KEY"; touch /brief/no || echo readonly', "hey")
    assert "hey placeholder-" in out.text and "readonly" in out.text

    assert check(box, "exit 7").code == 7
    assert "ran for more than" in session(box, "sleep 60", minutes=0.05).ended

    # Standby freezes a running container, and the frozen time does not use up its limit.
    flag = box.run_dir / "STANDBY"
    script = "for i in $(seq 8); do sleep 1; done; echo finished"
    with ThreadPoolExecutor() as pool:
        job = pool.submit(session, box, script, minutes=0.25, freeze=Standby(flag))
        time.sleep(3)
        flag.touch()
        time.sleep(12)
        assert "Paused" in docker("ps", "--filter", f"name=^{box.prefix}[.]")
        flag.unlink()
        assert "finished" in job.result().text

    left = docker("ps", "-q", "--filter", f"name=^{box.prefix}[.]")
    assert len(left.split()) == 3  # only the two proxies and the gateway


def test_a_session_has_a_git_and_packages_of_its_own(box):
    """A lead without git could not see what a writer had changed, and restored it from memory."""
    source = box.run_dir / "source"
    source.mkdir()
    (source / "test_base.py").write_text("def test_base():\n    assert True\n")
    git("init", "-q", "-b", "main", cwd=source)
    git("add", "-A", cwd=source)
    git("commit", "-q", "-m", "start", cwd=source)
    base = git("rev-parse", "HEAD", cwd=source).strip()
    (box.run_dir / "work").rmdir()
    repo = Repo.copy(source, box.run_dir, base, "b")
    repo.history(box.run_dir / "own", base)
    script = """set -e
    echo '# changed' >> test_base.py; git diff --stat; git commit -qam mine; git log --format=%s
    git config core.hooksPath /work; touch /deps/tool; echo kept > /notes/NOTES.md
    git checkout HEAD~1 -- test_base.py; git status --short; head -c 300M /dev/zero > /tmp/big"""
    box.cfg = replace(box.cfg, memory="200m")  # /tmp is on disk, and does not count
    out = session(box, script)
    assert out.code == 0 and "1 file changed" in out.text and "mine\nstate" in out.text
    assert "M  test_base.py" in out.text and (box.run_dir / "deps" / "tool").exists()
    assert (box.run_dir / "notes" / "NOTES.md").read_text() == "kept\n"
    repo.commit("the harness")  # has a history of its own, whatever the session did to its git
    assert git(f"--git-dir={repo.git_dir}", "log", "-1", "--format=%s").strip() == "the harness"


class Host(ThreadingHTTPServer):
    """A server on this machine, on all its addresses: the kind a session must not reach.

    It also stands in for Claude's API, since the gateway may go anywhere.
    """

    daemon_threads = True

    def __init__(self):
        super().__init__(("0.0.0.0", 0), Answers)
        self.seen: list[str] = []


class Answers(BaseHTTPRequestHandler):
    server: Host

    def do_GET(self):
        self.server.seen.append(str(self.headers))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"FROM-THE-HOST")

    def log_message(self, *args):
        pass


@pytest.fixture
def host():
    with Host() as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def open_box(box, host, monkeypatch):
    """The same sandbox with the open internet and a stand-in for Claude's API on this machine."""
    box.cleanup()
    bridge = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    monkeypatch.setattr(box.network, "upstream", f"http://{bridge.strip()}:{host.server_port}")
    monkeypatch.setattr(box.network, "cfg", replace(CFG, internet="open"))
    box.network.start()
    return box


def test_host_is_out_of_reach(open_box, host):
    """A plain internal network let sessions reach the host's services through its address."""
    port = host.server_port
    addresses = [a for a in own_addresses() if a != "127.0.0.1"]
    assert addresses
    script = f"""
    import ipaddress, socket, subprocess
    own = ipaddress.ip_interface(socket.gethostbyname(socket.gethostname()) + "/16").network
    for a in {addresses!r} + [str(own[1]), "host.docker.internal"]:
        for way in (["--noproxy", "*"], []):
            r = subprocess.run(["curl", "-sS", "-m", "1", *way, f"http://{{a}}:{port}/"],
                               capture_output=True, text=True)
            print(a, way, r.stdout, r.stderr)
    """
    (open_box.run_dir / "work" / "try.py").write_text(textwrap.dedent(script))
    out = session(open_box, "python3 try.py; echo finished", minutes=2)
    assert "finished" in out.text and "FROM-THE-HOST" not in out.text and not host.seen
    # `setup` cannot find the gateway, nor the outside by name.
    out = setup(open_box, "getent hosts gateway pypi.org || echo none")
    assert "none" in out.text


def test_sign_in_stays_out_of_sessions(open_box, host):
    ask = 'curl -sS -m 5 -H "x-api-key: $ANTHROPIC_API_KEY" $ANTHROPIC_BASE_URL/v1/x; '
    wrong = "curl -sS -m 5 -H 'x-api-key: wrong' $ANTHROPIC_BASE_URL/v1/x; "
    look = "env; cat /proc/*/environ /proc/*/cmdline 2>/dev/null | tr '\\0' '\\n'; "
    files = "grep -rIl 'sk-tes[t]' /work /notes /deps /home /tmp /etc /run; echo looked"
    out = session(open_box, ask + wrong + look + files)
    assert "FROM-THE-HOST" in out.text and "looked" in out.text
    assert "sk-test" not in out.text and "token gateway: Unauthorized" in out.text
    assert len(host.seen) == 1 and "x-api-key: sk-test" in host.seen[0]


def test_local_server_and_log(open_box):
    serve = "python3 -m http.server 8123 --bind 127.0.0.1 & sleep 1; "
    curl = "curl -sS -m 9 -o /dev/null -w '%{http_code} %{http_connect}\\n' "
    script = serve + curl + "http://localhost:8123; " + curl + "http://127.0.0.1:8123; "
    out = session(open_box, script + curl + "-d x http://example.com; true")
    assert out.text.count("200 000") == 2 and "403 000" in out.text
    path = open_box.run_dir / "logs" / "network.jsonl"
    deadline = time.monotonic() + 5
    while "example.com" not in (text := path.read_text()) and time.monotonic() < deadline:
        time.sleep(0.1)
    line = json.loads(text.splitlines()[-1])
    assert (line["kind"], line["host"], line["allowed"]) == ("agent", "example.com", False)


def test_dead_gateway_is_an_outage(open_box, host):
    """Every session after it failed as well, and each one counted against the task."""
    gateway = f"{open_box.prefix}.gateway-agent"
    with ThreadPoolExecutor() as pool:
        job = pool.submit(session, open_box, "sleep 5; exit 1")
        time.sleep(2)
        docker("kill", gateway)
        with pytest.raises(SandboxError, match="gateway"):
            job.result()
    ask = 'curl -sS -m 5 --retry 5 --retry-connrefused -H "x-api-key: $ANTHROPIC_API_KEY" '
    assert "FROM-THE-HOST" in session(open_box, ask + "$ANTHROPIC_BASE_URL").text
    open_box.cleanup()
    assert not docker("network", "ls", "-q", "--filter", f"name=^{open_box.prefix}[.]")


PAGE = """<!doctype html><title>Shop</title><button onclick="n.textContent=1">Buy</button>
<p id=n>0</p>"""


def test_a_session_uses_the_browser_on_localhost_and_the_web(box):
    (box.run_dir / "work" / "index.html").write_text(PAGE)
    script = """python3 -m http.server 3000 >/dev/null 2>&1 & sleep 1
    playwright-cli open http://localhost:3000; playwright-cli click e2; playwright-cli snapshot
    playwright-cli goto https://pypi.org/simple/pip/; playwright-cli close"""
    out = session(box, script)
    assert "Page Title: Shop" in out.text and "Page Title: Links for pip" in out.text


def test_running_out_of_memory_is_named(box):
    box.cfg = replace(box.cfg, memory="200m")
    assert check(box, "exec python3 -c 'x = b\"x\" * 10**9'").code == 137


def test_only_the_transcript_of_a_session_stays(box):
    first = "mkdir -p ~/.claude/projects/-work && echo said > ~/.claude/projects/-work/1.jsonl"
    out = session(box, first + " && echo hook > ~/.claude/settings.json && echo made")
    assert "made" in out.text
    out = session(box, "cat ~/.claude/projects/-work/1.jsonl; ls -A ~/.claude")
    assert out.text.split() == ["said", "projects"]
