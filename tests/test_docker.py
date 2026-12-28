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
from agentic_harness.sandbox import DockerSandbox
from agentic_harness.standby import Standby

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

    # A session gets a stand-in for the sign-in. The repo is read-only when it should be.
    script = 'cat; echo " $ANTHROPIC_API_KEY"; touch /work/no || echo readonly; id -u'
    out = box.agent(["bash", "-c", script], "the prompt", log, writable=False, minutes=1)
    assert "the prompt placeholder-" in out.text and "readonly" in out.text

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
    assert len(left.split()) == 3  # only the two proxies and the gateway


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


def session(box, script, minutes=1.0):
    log = box.run_dir / "log"
    return box.agent(["bash", "-c", script], "", log, writable=True, minutes=minutes)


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
    out = session(open_box, "python3 try.py; echo finished", 2)
    assert "finished" in out.text and "FROM-THE-HOST" not in out.text and not host.seen
    # `setup` cannot find the gateway, nor the outside by name.
    out = open_box.setup("getent hosts gateway pypi.org || echo none", open_box.run_dir / "log")
    assert "none" in out.text


def test_sign_in_stays_out_of_sessions(open_box, host):
    ask = 'curl -sS -m 5 -H "x-api-key: $ANTHROPIC_API_KEY" $ANTHROPIC_BASE_URL/v1/x; '
    wrong = "curl -sS -m 5 -H 'x-api-key: wrong' $ANTHROPIC_BASE_URL/v1/x; "
    look = "env; cat /proc/*/environ /proc/*/cmdline 2>/dev/null | tr '\\0' '\\n'; "
    files = "grep -rIl 'sk-tes[t]' /work /shared /deps /home /tmp /etc /run; echo looked"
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
