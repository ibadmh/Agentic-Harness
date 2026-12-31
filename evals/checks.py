"""What the hidden tests of every design share. A pytest plugin: `pytest -p checks`.

Each test names the group it counts for and the sentences of the design that it checks. Results
go out as one line per test, as they happen, so that a test run that is cut off still counts.
"""

import contextlib
import http.client
import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

PROJECT = Path(os.environ.get("PROJECT", ".")).resolve()
MARK = "##check "
# Taken before pytest captures the output.
OUT = os.fdopen(os.dup(1), "w", encoding="utf-8") if "PROJECT" in os.environ else sys.stdout


def says(group: str, *sentences: str) -> pytest.MarkDecorator:
    """This test counts for `group` and follows from these sentences of the design."""
    return pytest.mark.says(group, sentences)


def tell(**data: object) -> None:
    print("\n" + MARK + json.dumps(data), file=OUT, flush=True)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "says(group, sentences): what the design says")


def pytest_collection_finish(session: pytest.Session) -> None:
    for item in session.items:
        mark = item.get_closest_marker("says")
        assert mark, f"{item.name} does not say which sentence it follows from"
        tell(name=item.name, group=mark.args[0], says=mark.args[1])


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    name = report.nodeid.rpartition("::")[2]
    if report.skipped:
        tell(name=name, outcome="not run", why=str(report.longrepr[-1])[:300])  # type: ignore[index]
    elif report.failed:
        crash = getattr(report.longrepr, "reprcrash", None)
        tell(name=name, outcome="failed", why=str(getattr(crash, "message", report.longrepr))[:500])
    elif report.when == "call":
        tell(name=name, outcome="passed")


class Reply:
    def __init__(self, status: int, headers: http.client.HTTPMessage, body: bytes):
        self.status, self.headers, self.body = status, headers, body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    @property
    def data(self) -> dict:
        return json.loads(self.body)


def free_port() -> int:
    """Below the ports that the system gives to outgoing connections: a test that runs at the same
    time could be given a port of those between this look and the start of the server."""
    for port in random.sample(range(20_000, 32_000), 100):
        with socket.socket() as s, contextlib.suppress(OSError):
            s.bind(("127.0.0.1", port))
            return port
    raise RuntimeError("found no free port")


class Server:
    """The project's own server on a free port, with its data in a folder of its own."""

    def __init__(self, module: str, folder: Path, *options: str):
        self.module, self.folder, self.options = module, folder, options
        self.start()

    def start(self) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        command = [sys.executable, "-B", "-m", self.module, "--port", str(self.port)]
        command += ["--db", str(self.folder / "data.db"), *self.options]
        with (self.folder / "server.log").open("ab") as log:
            self.process = subprocess.Popen(
                command, cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True,
            )  # fmt: skip
        end = time.monotonic() + 15
        while time.monotonic() < end and self.process.poll() is None:
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            time.sleep(0.02)
        self.stop()
        raise RuntimeError(f"the server did not start: {self.log()[-400:]}")

    def log(self) -> str:
        return (self.folder / "server.log").read_text(encoding="utf-8", errors="replace")

    def stop(self, sign: int = signal.SIGKILL) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.process.pid, sign)
        self.process.wait(10)

    def restart(self) -> None:
        """Without a warning, as in a power cut: what was answered must be on the disk."""
        self.stop()
        self.start()

    def ask(self, method: str, path: str, body: object = None, **headers: str) -> Reply:
        """`body` may be bytes or text, which are sent as they are, or data to send as JSON."""
        if body is not None and not isinstance(body, bytes | str):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            names = {k.replace("_", "-"): v for k, v in headers.items()}
            link.request(method, path, body, names)
            answer = link.getresponse()
            return Reply(answer.status, answer.headers, answer.read())
        finally:
            link.close()


def all_at_once(actions: list[Callable[[], object]]) -> list[object]:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(len(actions)) as pool:
        return [f.result() for f in [pool.submit(a) for a in actions]]
