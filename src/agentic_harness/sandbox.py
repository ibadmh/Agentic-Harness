"""Containers. Three kinds, each with only what it needs:

    kind     network                credentials   used for
    setup    package registries     none          installing dependencies
    agent    Claude and registries  Claude only   a Claude Code session
    check    none                   none          tests, types and lint

"Network" is never open. The container sits on an internal Docker network with no route out, and
the only thing it can reach is a small proxy (docker/proxy.py) that allows a fixed list of hosts.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Protocol

from .config import Config
from .standby import Standby
from .state import write_atomic

# Runs a read-only command where the session is, and returns its output.
Look = Callable[[list[str]], str]

SECRETS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


class SandboxError(RuntimeError):
    """Docker itself failed, as opposed to the command run inside it."""


@dataclass
class Output:
    code: int
    text: str
    timed_out: bool = False


class Sandbox(Protocol):
    def setup(self, script: str, log: Path) -> Output: ...
    def check(self, script: str, log: Path) -> Output: ...
    def agent(
        self, args: list[str], prompt: str, log: Path, *, writable: bool, minutes: float
    ) -> Output: ...


def tail(path: Path, limit: int = 200_000) -> str:
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - limit))
        return f.read().decode("utf-8", errors="replace")


def read_untrusted(path: Path, limit: int) -> str:
    """Read a file that a container made: never through a link, and never from a pipe."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        return f.read(limit).decode("utf-8", errors="replace")


class DockerSandbox:
    def __init__(self, cfg: Config, run_dir: Path, standby: Standby, secrets: dict[str, str]):
        self.cfg = cfg
        self.run_dir = run_dir
        self.standby = standby
        self.secrets = secrets
        self.on_question: Callable[[str, Look], str] | None = None  # answers `scout "..."`
        self.prefix = f"swe-{run_dir.name}"
        self.network = f"{self.prefix}-net"
        self.proxy = f"{self.prefix}-proxy"
        for name in ("deps", "ask", "answers"):
            (run_dir / name).mkdir(exist_ok=True)

    # -- lifecycle ---------------------------------------------------------------------------

    @contextlib.contextmanager
    def running(self) -> Iterator[DockerSandbox]:
        """Start the proxy, and remove every container of this run at the end."""
        self.cleanup()
        try:
            self._docker("network", "create", "--internal", self.network)
            proxy = resources.files(__package__).joinpath("docker/proxy.py")
            self._docker(
                "create", "--name", self.proxy, "--label", self.cfg.label, "--memory", "128m",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                "--user", "65534:65534", self.cfg.image,
                "python3", "-c", proxy.read_text(), *self.cfg.allow_hosts,
            )  # fmt: skip
            self._docker("network", "connect", self.network, self.proxy)
            self._docker("start", self.proxy)
            yield self
        finally:
            self.cleanup()

    def cleanup(self) -> None:
        out = self._docker("ps", "-aq", "--filter", f"name=^{self.prefix}-", check=False)
        if out.split():
            self._docker("rm", "-f", *out.split(), check=False)
        self._docker("network", "rm", self.network, check=False)

    def _docker(self, *args: str, check: bool = True) -> str:
        p = subprocess.run(["docker", *args], capture_output=True, text=True)
        if check and p.returncode != 0:
            raise SandboxError(f"docker {args[0]}: {p.stderr.strip()}")
        return p.stdout

    # -- the three kinds ---------------------------------------------------------------------

    def setup(self, script: str, log: Path) -> Output:
        return self._run(
            ["bash", "-c", script], log, networked=True, minutes=self.cfg.gate_timeout_minutes
        )

    def check(self, script: str, log: Path) -> Output:
        return self._run(
            ["bash", "-c", script], log, networked=False, minutes=self.cfg.gate_timeout_minutes
        )

    def agent(
        self, args: list[str], prompt: str, log: Path, *, writable: bool, minutes: float
    ) -> Output:
        return self._run(
            args, log, networked=True, minutes=minutes, prompt=prompt, writable=writable,
            secrets=self.secrets, questions=writable and self.on_question is not None,
        )  # fmt: skip

    def _run(
        self,
        args: list[str],
        log: Path,
        *,
        networked: bool,
        minutes: float,
        prompt: str = "",
        writable: bool = True,
        secrets: dict[str, str] | None = None,
        questions: bool = False,
    ) -> Output:
        name = f"{self.prefix}-{uuid.uuid4().hex[:8]}"
        mode = "rw" if writable else "ro"
        cmd = [
            "docker", "run", "--rm", "-i", "--init", "--name", name, "--label", self.cfg.label,
            "--network", self.network if networked else "none",
            "--memory", self.cfg.memory, "--memory-swap", self.cfg.memory,
            "--cpus", str(self.cfg.cpus), "--pids-limit", str(self.cfg.pids),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--tmpfs", "/tmp:exec,mode=1777", "--tmpfs", "/home/agent:exec,mode=1777",
            "-e", "HOME=/home/agent",
            "-v", f"{self.run_dir / 'work'}:/work:{mode}",
            "-v", f"{self.run_dir / 'deps'}:/deps:{mode}",
            "-w", "/work",
        ]  # fmt: skip
        if networked:
            url = f"http://{self.proxy}:8888"
            for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                cmd += ["-e", f"{var}={url}"]
        if questions:
            client = self.run_dir / "scout"  # a copy, since installing may drop the execute bit
            client.write_text(resources.files(__package__).joinpath("docker/scout.py").read_text())
            client.chmod(0o755)
            cmd += [
                "-v", f"{client}:/usr/local/bin/scout:ro",
                "-v", f"{self.run_dir / 'ask'}:/ask:rw",
                "-v", f"{self.run_dir / 'answers'}:/answers:ro",
            ]  # fmt: skip
        env = dict(os.environ)
        for key in SECRETS:
            env.pop(key, None)
        for key, value in (secrets or {}).items():
            # The name goes on the command line and the value in the environment, so that the
            # secret does not show up in the process list.
            cmd += ["-e", key]
            env[key] = value
        cmd += [self.cfg.image, *args]

        # stderr is kept apart, so that Claude's JSON on stdout stays parseable.
        errors = log.with_name(log.name + ".err")
        with log.open("wb") as out, errors.open("wb") as err:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out, stderr=err, env=env)
            if questions:
                threading.Thread(target=self._answer_questions, args=(p, name), daemon=True).start()
            try:
                assert p.stdin is not None
                with contextlib.suppress(BrokenPipeError):
                    p.stdin.write(prompt.encode())
                with contextlib.suppress(BrokenPipeError):
                    p.stdin.close()
                timed_out = self._wait(p, name, minutes * 60)
            finally:
                if p.poll() is None:
                    self._docker("rm", "-f", name, check=False)
                    p.wait()
        if p.returncode == 125:
            raise SandboxError(f"docker run: {tail(errors, 2000).strip()}")
        text = tail(log)
        if errors.stat().st_size:
            text += "\n" + tail(errors)
        return Output(p.returncode, text, timed_out)

    def _answer_questions(self, p: subprocess.Popen[bytes], name: str) -> None:
        """Serve the `scout` command while the session runs, one question at a time."""
        assert self.on_question is not None

        def look(command: list[str]) -> str:
            # Runs in the session's own container, so it can reach nothing the session cannot.
            with contextlib.suppress(subprocess.TimeoutExpired):
                r = subprocess.run(
                    ["docker", "exec", name, *command], capture_output=True, timeout=20
                )
                return r.stdout[:200_000].decode("utf-8", errors="replace")
            return ""

        while p.poll() is None:
            for path in (self.run_dir / "ask").iterdir():
                if not re.fullmatch(r"[0-9a-f]{32}", path.name):
                    continue
                try:
                    question = read_untrusted(path, 4000)
                    path.unlink()
                except OSError:
                    continue
                try:
                    answer = self.on_question(question, look)
                except Exception as e:  # the session can always search by itself
                    answer = f"The scout is not available ({type(e).__name__}). Search yourself."
                write_atomic(self.run_dir / "answers" / path.name, answer)
            time.sleep(0.3)

    def _wait(self, p: subprocess.Popen[bytes], name: str, seconds: float) -> bool:
        """Wait for the process, freezing it during standby. Frozen time does not count."""
        used, last, frozen = 0.0, time.monotonic(), False
        while True:
            try:
                p.wait(timeout=2)
                return False
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                if self.standby.active() != frozen:
                    frozen = not frozen
                    # Something else on this machine may have done it already, so errors are fine.
                    self._docker("pause" if frozen else "unpause", name, check=False)
                elif not frozen:
                    used += now - last
                last = now
                if used > seconds:
                    return True
