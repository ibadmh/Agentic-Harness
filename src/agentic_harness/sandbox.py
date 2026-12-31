"""Containers. Three kinds, each with only what it needs:

    kind     used for                     /work
    setup    installing dependencies      the session's files, or the fresh copy
    agent    a Claude Code session        the session's files; for a review, the fresh copy
    check    tests, types and lint        the fresh copy

What each can reach, and why none of them holds the Claude sign-in, is in network.py. A
check has nothing but its own localhost, where the project's app can run beside a browser.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .config import Config, memory
from .network import SECRETS, Network, SandboxError, docker

# /tmp and the home folder are on disk. Kept in memory they counted towards the container's limit,
# and a session that filled /tmp was stuck for hours. Of the home only the transcripts outlive the
# container, so a session cannot leave settings or hooks for the next one.
HOME = "/tmp/home"
START = f"mkdir -p {HOME}/.claude && ln -s /session {HOME}/.claude/projects; " + 'exec "$@"'

# Playwright's own way of saying which proxy to use. Without the second one it also sends
# localhost, where the app runs, through the proxy.
BROWSER_PROXY = {
    "PLAYWRIGHT_MCP_PROXY_SERVER": "http://proxy:8888",
    "PLAYWRIGHT_MCP_PROXY_BYPASS": "localhost,127.0.0.1,[::1]",
}

Reason = Callable[[], str]  # empty while there is none


@dataclass
class Room:
    """A folder to work in, with the packages that belong to it."""

    work: Path
    deps: Path


@dataclass
class Output:
    code: int
    text: str
    ended: str = ""  # why the harness stopped it, if it did
    seconds: float = 0.0


@dataclass
class Watch:
    """What can freeze a container, and what can end it."""

    freeze: Reason = lambda: ""
    end: Reason = lambda: ""
    minutes: float = 0.0  # the longest it may run; 0 is no limit
    quiet_minutes: float = 0.0  # the longest it may say nothing; 0 is no limit
    tell: Callable[[str], None] = lambda _: None
    used: float = 0.0  # seconds that containers ran under this watch, and that they were frozen
    frozen: float = 0.0


@dataclass
class Mounts:
    """What a session sees besides /work and /deps. All paths are on the host."""

    git: Path
    sessions: Path
    read: dict[str, Path] = field(default_factory=dict)  # place in the container: folder
    write: dict[str, Path] = field(default_factory=dict)


class Sandbox(Protocol):
    def setup(self, script: str, room: Room, log: Path, watch: Watch) -> Output: ...
    def check(self, script: str, room: Room, log: Path, watch: Watch) -> Output: ...
    def agent(
        self, args: list[str], prompt: str, room: Room, mounts: Mounts, log: Path, watch: Watch
    ) -> Output: ...


def tail(path: Path, limit: int = 200_000) -> str:
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - limit))
        return f.read().decode("utf-8", errors="replace")


class DockerSandbox:
    def __init__(self, cfg: Config, run_dir: Path, secrets: dict[str, str]):
        self.cfg, self.run_dir = cfg, run_dir
        self.prefix = f"swe-{run_dir.name}"  # every container of a run is named <prefix>.<other>
        self.network = Network(cfg, run_dir, self.prefix, secrets)
        self.cache = run_dir / "cache"  # what uv and npm downloaded; only setup can write it

    @contextlib.contextmanager
    def running(self) -> Iterator[DockerSandbox]:
        """Start the proxies, and remove every container of this run at the end."""
        self.cleanup()
        try:
            self.network.start()
            yield self
        finally:
            self.cleanup()

    def cleanup(self) -> None:
        mine = f"name=^{re.escape(self.prefix)}[.]"
        if found := docker("ps", "-aq", "--filter", mine, check=False).split():
            docker("rm", "-f", *found, check=False)
        self.network.stop()

    # -- the three kinds ---------------------------------------------------------------------

    def setup(self, script: str, room: Room, log: Path, watch: Watch) -> Output:
        self.cache.mkdir(exist_ok=True)
        more = ["-v", f"{self.cache}:/cache:rw", "-e", "UV_CACHE_DIR=/cache/uv",
                "-e", "npm_config_cache=/cache/npm"]  # fmt: skip
        return self._run("setup", ["bash", "-c", script], "", room, more, log, watch)

    def check(self, script: str, room: Room, log: Path, watch: Watch) -> Output:
        return self._run("check", ["bash", "-c", script], "", room, [], log, watch)

    def agent(
        self, args: list[str], prompt: str, room: Room, mounts: Mounts, log: Path, watch: Watch
    ) -> Output:
        # The place where the session's own git is mounted. Docker would make it as root.
        (room.work / ".git").mkdir(exist_ok=True)
        more = ["-v", f"{mounts.git}:/work/.git:rw", "-v", f"{mounts.sessions}:/session:rw"]
        for mode, folders in (("ro", mounts.read), ("rw", mounts.write)):
            more += [x for to, path in folders.items() for x in ("-v", f"{path}:{to}:{mode}")]
        for key, value in BROWSER_PROXY.items():
            more += ["-e", f"{key}={value}"]
        out = self._run("agent", ["sh", "-c", START, "sh", *args], prompt, room, more, log, watch)
        if out.code != 0 and not out.ended:
            self.network.check()  # it may have failed only because Claude was out of reach
        return out

    def _run(
        self, kind: str, args: list[str], prompt: str, room: Room, more: list[str], log: Path,
        watch: Watch,
    ) -> Output:  # fmt: skip
        name = f"{self.prefix}.{uuid.uuid4().hex[:8]}"
        room.deps.mkdir(parents=True, exist_ok=True)
        size = memory(self.cfg)
        cmd = [
            "docker", "run", "--rm", "-i", "--init", "--name", name, "--label", self.cfg.label,
            *self.network.args(kind),
            "--memory", size, "--memory-swap", size, "--pids-limit", str(self.cfg.pids),
            *(["--cpus", str(self.cfg.cpus)] if self.cfg.cpus else []),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", f"{os.getuid()}:{os.getgid()}", "-e", f"HOME={HOME}",
            "-v", f"{room.work}:/work:rw", "-v", f"{room.deps}:/deps:rw", "-w", "/work",
            *more,
        ]  # fmt: skip
        env = {k: v for k, v in os.environ.items() if k not in SECRETS}
        # Names go on the command line and values in the environment, so that a secret does not
        # show up in the process list.
        env |= self.network.secrets(kind)
        # stderr is kept apart, so that Claude's JSON on stdout stays parseable.
        errors = log.with_name(log.name + ".err")
        with log.open("wb") as out, errors.open("wb") as err:
            p = subprocess.Popen(
                [*cmd, self.cfg.image, *args], stdin=subprocess.PIPE, stdout=out, stderr=err,
                env=env,
            )  # fmt: skip
            try:
                assert p.stdin is not None
                with contextlib.suppress(BrokenPipeError):
                    p.stdin.write(prompt.encode())
                with contextlib.suppress(BrokenPipeError):
                    p.stdin.close()
                before = watch.used
                ended = follow(
                    p, watch, [log, errors],
                    lambda freeze: docker("pause" if freeze else "unpause", name, check=False),
                )  # fmt: skip
            finally:
                if p.poll() is None:
                    docker("rm", "-f", name, check=False)
                    p.wait()
        if p.returncode == 125:
            raise SandboxError(f"docker run: {tail(errors, 2000).strip()}")
        text = tail(log)
        if errors.stat().st_size:
            text += "\n" + tail(errors)
        return Output(p.returncode, text, ended, watch.used - before)


def follow(
    p: subprocess.Popen[bytes], watch: Watch, logs: list[Path], freeze: Callable[[bool], object],
    step: float = 2.0,
) -> str:  # fmt: skip
    """Wait for a process. Returns why it has to be ended, or nothing when it ended by itself."""
    start = spoke = watch.used
    last, size, reason = time.monotonic(), -1, ""
    while True:
        try:
            p.wait(timeout=step)
            watch.used += time.monotonic() - last
            return ""
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if reason:
            watch.frozen += now - last
        else:
            watch.used += now - last
        last = now
        if ended := watch.end():
            return ended
        if bool(why := watch.freeze()) != bool(reason):
            freeze(bool(why))
            watch.tell(f"frozen: {why}" if why else "goes on")
        reason = why
        grown = sum(log.stat().st_size for log in logs)
        if grown != size:
            size, spoke = grown, watch.used
        if watch.quiet_minutes and watch.used - spoke > watch.quiet_minutes * 60:
            return f"it said nothing for {watch.quiet_minutes:g} minutes"
        if watch.minutes and watch.used - start > watch.minutes * 60:
            return f"it ran for more than {watch.minutes:g} minutes"
