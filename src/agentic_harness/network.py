"""What each kind of container can reach, and which secrets it is given.

    kind     network                              credentials
    setup    package registries                   none
    agent    Claude, and registries or the web    a placeholder
    check    none                                 none

Containers sit on internal Docker networks with no route out and no way to the host. The only ways
out are a small proxy for each kind (docker/proxy.py) and, for sessions, a gateway to Claude that
holds the sign-in (docker/gateway.py). What went through them is in logs/network.jsonl.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import uuid
from importlib import resources
from pathlib import Path

from .config import Config

SECRETS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


class SandboxError(RuntimeError):
    """Docker itself failed, as opposed to the command run inside it."""


def docker(*args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    """`env` is for `-e NAME`: a value on the command line would show in the process list."""
    p = subprocess.run(
        ["docker", *args], capture_output=True, text=True, env={**os.environ, **(env or {})}
    )
    if check and p.returncode != 0:
        raise SandboxError(f"docker {args[0]}: {p.stderr.strip()}")
    return p.stdout


def container_prefix(run_dir: Path) -> str:
    """Every container of a run is named `<prefix>.<something>`; dots cannot occur in task ids."""
    if run_dir.parent.name == "children":
        return f"{container_prefix(run_dir.parent.parent)}.{run_dir.name}"
    return f"swe-{run_dir.name}"


def own_addresses() -> list[str]:
    """This machine's IPv4 addresses, as the kernel lists them. None where it does not."""
    try:
        table = Path("/proc/net/fib_trie").read_text()
    except OSError:
        return []
    return sorted(set(re.findall(r"\|-- ([\d.]+)\n\s+/32 host LOCAL", table)))


class Network:
    """One closed network for each kind, so that `setup` cannot use the sessions' proxy."""

    upstream = "https://api.anthropic.com"

    def __init__(self, cfg: Config, run_dir: Path, prefix: str, secrets: dict[str, str]):
        self.cfg, self.run_dir, self.prefix = cfg, run_dir, prefix
        self._secrets = secrets
        self._placeholder = f"placeholder-{uuid.uuid4().hex}"
        self._logs: dict[str, subprocess.Popen[bytes]] = {}

    def start(self) -> None:
        hosts, own = ",".join(self.cfg.allow_hosts), ",".join(own_addresses())
        for kind, mode in (("setup", "allowlist"), ("agent", self.cfg.internet)):
            # "isolated" leaves the host without an address there. A plain internal network has
            # one, and a session could use it to reach the host's own services. Needs Docker 28.
            bridge = "com.docker.network.bridge.gateway_mode"
            docker(
                "network", "create", "--internal", "-o", f"{bridge}_ipv4=isolated",
                "-o", f"{bridge}_ipv6=isolated", f"{self.prefix}.net-{kind}",
            )  # fmt: skip
            self._helper("proxy", kind, [kind, mode, hosts, own])
        for secret in list(self._secrets.values())[:1]:  # a run has one sign-in
            env = {"SECRET": secret, "PLACEHOLDER": self._placeholder}
            self._helper("gateway", "agent", [self.upstream], env)

    def _helper(
        self, name: str, kind: str, args: list[str], env: dict[str, str] | None = None
    ) -> None:
        """A small server between a closed network and the internet."""
        script = resources.files(__package__).joinpath(f"docker/{name}.py").read_text()
        container = f"{self.prefix}.{name}-{kind}"
        docker(
            "create", "--name", container, "--label", self.cfg.label, "--memory", "128m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--user", "65534:65534", *(x for key in env or {} for x in ("-e", key)),
            self.cfg.image, "python3", "-c", script, *args, env=env,
        )  # fmt: skip
        docker("network", "connect", "--alias", name, f"{self.prefix}.net-{kind}", container)
        docker("start", container)
        self._follow(container)

    def _follow(self, container: str, *options: str) -> None:
        """Bring a helper's log lines into the run as they appear, until the helper is gone."""
        path = self.run_dir / "logs" / "network.jsonl"
        path.parent.mkdir(exist_ok=True)
        with path.open("ab") as out:
            self._logs[container] = subprocess.Popen(
                ["docker", "logs", "-f", *options, container],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                start_new_session=True,  # Ctrl-C must not lose the last lines
            )  # fmt: skip

    def stop(self) -> None:
        """Remove the networks. The sandbox has removed the containers by then."""
        for follower in self._logs.values():
            try:
                follower.wait(timeout=10)
            except subprocess.TimeoutExpired:
                follower.kill()
                follower.wait()
        self._logs.clear()
        # By prefix, like the containers, so that a parent also clears its children's away.
        mine = f"name=^{re.escape(self.prefix)}[.]"
        found = docker("network", "ls", "-q", "--filter", mine, check=False).split()
        if found:
            docker("network", "rm", *found, check=False)

    def down(self) -> list[str]:
        """The helpers that have stopped. A session that failed meanwhile is not to blame."""
        if not self._logs:
            return []
        state = "{{.Name}} {{.State.Running}}"
        found = docker("inspect", "-f", state, *self._logs, check=False).splitlines()
        running = {line.split()[0].strip("/") for line in found if line.endswith(" true")}
        return [name for name in self._logs if name not in running]

    def check(self) -> None:
        """Raise when a helper has stopped, which makes a failed session an outage."""
        if down := self.down():
            raise SandboxError(f"stopped while the session ran: {', '.join(down)}")

    def _revive(self) -> None:
        """Start helpers that stopped, or every later session would fail as well."""
        for name in self.down():
            docker("start", name)
            # Its follower ends with it. One that goes on means it was never down.
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._logs[name].wait(timeout=5)
                self._follow(name, "--tail", "0")

    def args(self, kind: str) -> list[str]:
        """The part of `docker run` that decides what a container can reach."""
        if kind == "check":
            return ["--network", "none"]
        self._revive()
        args = ["--network", f"{self.prefix}.net-{kind}"]
        for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            args += ["-e", f"{var}=http://proxy:8888"]
        for var in ("NO_PROXY", "no_proxy"):
            args += ["-e", f"{var}=localhost,127.0.0.1,::1,gateway"]
        if kind == "agent":
            args += ["-e", "ANTHROPIC_BASE_URL=http://gateway:8080"]
        for key in self.secrets(kind):
            args += ["-e", key]
        return args

    def secrets(self, kind: str) -> dict[str, str]:
        """Sign-in variables for this kind of container. The value is only a placeholder."""
        return dict.fromkeys(self._secrets, self._placeholder) if kind == "agent" else {}
