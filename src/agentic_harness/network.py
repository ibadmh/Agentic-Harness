"""What each kind of container can reach, and which secrets it is given.

    kind     network                credentials
    setup    package registries     none
    agent    Claude and registries  Claude only
    check    none                   none

Containers sit on an internal Docker network with no route out. The only way out is a small proxy
(docker/proxy.py).
"""

from __future__ import annotations

import subprocess
from importlib import resources
from pathlib import Path

from .config import Config

SECRETS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


class SandboxError(RuntimeError):
    """Docker itself failed, as opposed to the command run inside it."""


def docker(*args: str, check: bool = True) -> str:
    p = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SandboxError(f"docker {args[0]}: {p.stderr.strip()}")
    return p.stdout


def container_prefix(run_dir: Path) -> str:
    """Every container of a run is named `<prefix>.<something>`; dots cannot occur in task ids."""
    if run_dir.parent.name == "children":
        return f"{container_prefix(run_dir.parent.parent)}.{run_dir.name}"
    return f"swe-{run_dir.name}"


class Network:
    def __init__(self, cfg: Config, run_dir: Path, prefix: str, secrets: dict[str, str]):
        self.cfg, self.run_dir, self._secrets = cfg, run_dir, secrets
        self.name = f"{prefix}.net"
        self.proxy = f"{prefix}.proxy"

    def start(self) -> None:
        docker("network", "create", "--internal", self.name)
        proxy = resources.files(__package__).joinpath("docker/proxy.py")
        docker(
            "create", "--name", self.proxy, "--label", self.cfg.label, "--memory", "128m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--user", "65534:65534", self.cfg.image,
            "python3", "-c", proxy.read_text(), *self.cfg.allow_hosts,
        )  # fmt: skip
        docker("network", "connect", "--alias", "proxy", self.name, self.proxy)
        docker("start", self.proxy)

    def stop(self) -> None:
        """Remove the network. The sandbox has removed the containers by then."""
        docker("network", "rm", self.name, check=False)

    def args(self, kind: str) -> list[str]:
        """The part of `docker run` that decides what a container can reach."""
        if kind == "check":
            return ["--network", "none"]
        args = ["--network", self.name]
        for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            args += ["-e", f"{var}=http://proxy:8888"]
        for key in self.secrets(kind):
            args += ["-e", key]
        return args

    def secrets(self, kind: str) -> dict[str, str]:
        """Secret variables for this kind of container, by name."""
        return dict(self._secrets) if kind == "agent" else {}
