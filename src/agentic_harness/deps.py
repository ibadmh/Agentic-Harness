"""Installed packages: when they are installed, and how a container sees them."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Config
from .repo import Repo
from .state import Run

if TYPE_CHECKING:
    from .sandbox import Sandbox


def mount_args(run_dir: Path, kind: str, *, writable: bool) -> list[str]:
    """The part of `docker run` that puts the project's packages at /deps.

    `kind` is setup, agent or check, as in network.py.
    """
    return ["-v", f"{run_dir / 'deps'}:/deps:{'rw' if writable else 'ro'}"]


def install(cfg: Config, run: Run, repo: Repo, sandbox: Sandbox) -> str:
    """Install dependencies when their manifest changed. Returns the error, or nothing."""
    if not cfg.setup:
        return ""
    digest = hashlib.sha256("\n".join(cfg.setup).encode())
    for name in cfg.setup_inputs:
        path = repo.work / name
        digest.update(name.encode())
        digest.update(path.read_bytes() if path.is_file() else b"-")
    if digest.hexdigest() == run.state.setup_hash:
        return ""
    run.event("setup")
    script = "set -e\n" + "\n".join(cfg.setup)
    out = sandbox.setup(script, run.dir / "logs" / "setup.log")
    if out.code != 0 or out.timed_out:
        return f"installing dependencies failed (exit {out.code})\n{out.text[-6000:]}"
    run.state.setup_hash = digest.hexdigest()
    run.save()
    return ""
