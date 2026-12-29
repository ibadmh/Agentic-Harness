"""Installed packages: when they are installed, and how a container sees them.

The top-level run keeps them, and its children share them:

    packages/<digest>/deps     one snapshot, seen at /deps by every container but setup's
    packages/<digest>/in-work  exists when that setup also changed work/
    packages/new/              the snapshot being made; setup writes here and nowhere else
    packages/cache/            what uv and npm downloaded; only setup can write it
    packages.json              in each run's own folder: which snapshot it uses

The digest covers the setup commands and the manifests. A finished snapshot never changes, so the
tools that judge a session are out of its reach. A new one starts as a plain copy of the last: with
hard links, an installer that writes into a file would change the old one too. As in 0.1, a package
that leaves the manifest stays installed unless the setup command removes it (`uv pip sync` does).

Sessions get /deps read-only too. A throw-away overlay layer works while all goes well, but a
session killed while it writes leaves folders of root's that we cannot delete, and volumes that
`docker volume prune` skips; and Docker Desktop cannot see the folders at all. So a session tries
a package out in /tmp, and names it in the manifest to keep it.

Limit: some setups also change work/, such as `npm ci`, which fills node_modules. That part cannot
be shared or protected. Setup then runs again in each child, with the shared cache, but a session
can still edit those packages, and the checks would use the edited ones. A manifest can also name
a changed tool; that at least is committed, where a review can see it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from .config import Config
from .network import SandboxError
from .repo import Repo
from .state import Run, write_atomic

if TYPE_CHECKING:
    from .sandbox import Sandbox

FLAT = "0" * 64  # stands for the packages of a 0.1 run whose manifests are not known


def mount_args(run_dir: Path, kind: str, *, writable: bool) -> list[str]:
    """The part of `docker run` that puts the project's packages at /deps.

    `kind` is setup, agent or check, as in network.py. `writable` is about work/: only setup can
    ever write packages.
    """
    if kind == "setup":
        new, cache = packages(run_dir) / "new" / "deps", packages(run_dir) / "cache"
        for folder in (new, cache):  # Docker would make a missing one, as root
            folder.mkdir(parents=True, exist_ok=True)
        return ["-v", f"{new}:/deps:rw", "-v", f"{cache}:/cache:rw", *cache_env("/cache")]
    snapshot = packages(run_dir) / (current(run_dir) or "none") / "deps"
    if not snapshot.is_dir():  # nothing to set up, or not installed yet
        return ["--tmpfs", "/deps:exec,mode=1777"]
    return ["-v", f"{snapshot}:/deps:ro", *cache_env("/tmp")]


def cache_env(folder: str) -> list[str]:
    """uv and npm need a cache they can write to, even to run what is installed."""
    return ["-e", f"UV_CACHE_DIR={folder}/uv-cache", "-e", f"npm_config_cache={folder}/npm-cache"]


def install(cfg: Config, run: Run, repo: Repo, sandbox: Sandbox) -> str:
    """Install dependencies when their manifest changed. Returns the error, or nothing."""
    store = packages(run.dir)
    if run.dir == store.parent:
        adopt(run, repo)
    if not cfg.setup:
        return ""
    digest = digest_of(cfg, repo)
    if run.state.setup_hash == current(run.dir) == digest and ready(run, digest):
        return ""
    store.mkdir(exist_ok=True)
    with (store / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # another child may be making this very snapshot
        if not ready(run, digest):
            problem = make(cfg, run, repo, sandbox, digest)
            if problem:
                return problem
        # Inside the lock, so that nobody clears the snapshot away before it counts as used.
        use(run, digest)
    return ""


def make(cfg: Config, run: Run, repo: Repo, sandbox: Sandbox, digest: str) -> str:
    """Run setup on a copy, and make it the snapshot `digest` only if that succeeds."""
    store = packages(run.dir)
    new, snapshot = store / "new", store / digest
    remove(new)  # left by a setup that was cut off
    clear_unused(store, keep=digest)
    base = snapshot if snapshot.is_dir() else store / (current(run.dir) or "none")
    (new / "deps").mkdir(parents=True)
    if base.is_dir():
        copy = ["cp", "-a", "--reflink=auto", f"{base}/deps/.", str(new / "deps")]
        done = subprocess.run(copy, capture_output=True, text=True, errors="replace")
        if done.returncode != 0:
            raise SandboxError(f"copying the installed packages failed: {done.stderr[-2000:]}")

    note(run, in_work="")  # until setup is done, work/ is half set up
    before = uncommitted(repo)
    run.event("setup")
    out = sandbox.setup("set -e\n" + "\n".join(cfg.setup), run.dir / "logs" / "setup.log")
    if out.code != 0 or out.timed_out:
        remove(new)
        return f"installing dependencies failed (exit {out.code})\n{out.text[-6000:]}"
    note(run, in_work=digest)
    if snapshot.is_dir():  # this run only needed what setup does in work/
        remove(new)
        return ""
    if (base / "in-work").exists() or uncommitted(repo).items() - before.items():
        (new / "in-work").touch()
    os.sync()  # or a power cut could leave a snapshot that looks finished, with empty files
    new.rename(snapshot)
    return ""


def digest_of(cfg: Config, repo: Repo) -> str:
    digest = hashlib.sha256("\n".join(cfg.setup).encode())
    top = repo.work.resolve()
    for name in cfg.setup_inputs:
        digest.update(name.encode())
        try:
            path = (top / name).resolve()  # a link may lead to another file of the project
            inside = path.is_relative_to(top) and path.is_file()
        except (OSError, RuntimeError):  # a link that leads to itself
            inside = False
        digest.update(path.read_bytes() if inside else b"-")
    return digest.hexdigest()


# -- which snapshot a run uses ---------------------------------------------------------------


def packages(run_dir: Path) -> Path:
    """The folder of all snapshots, in the top-level run."""
    if run_dir.parent.name == "children":
        return packages(run_dir.parent.parent)
    return run_dir / "packages"


def notes(run_dir: Path) -> dict[str, str]:
    """packages.json. Only the harness can write it, so what it names can be mounted."""
    try:
        found = json.loads((run_dir / "packages.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {str(k): str(v) for k, v in found.items()}


def note(run: Run, **changes: str) -> None:
    write_atomic(run.dir / "packages.json", json.dumps({**notes(run.dir), **changes}) + "\n")


def current(run_dir: Path) -> str:
    """The digest of the snapshot a run uses. A child starts with its parent's."""
    own = notes(run_dir).get("current", "")
    if not own and run_dir.parent.name == "children":
        return current(run_dir.parent.parent)
    return own


def use(run: Run, digest: str) -> None:
    note(run, current=digest)
    run.state.setup_hash = digest
    run.save()


def ready(run: Run, digest: str) -> bool:
    """The snapshot is there, and so is whatever its setup puts in this run's work/."""
    snapshot = packages(run.dir) / digest
    in_work = (snapshot / "in-work").exists()
    return snapshot.is_dir() and (not in_work or notes(run.dir).get("in_work") == digest)


def uncommitted(repo: Repo) -> dict[str, int]:
    """All in work/ that is not as committed, ignored or not, with the time it last changed.

    A folder that is not in git at all, such as node_modules, is one entry.
    """
    repo.drop_nested_repos()
    out = repo._git("ls-files", "-z", "--modified", "--others", "--directory")
    paths = {f: repo.work / f.rstrip("/") for f in out.split("\0") if f}
    return {f: os.lstat(p).st_mtime_ns if os.path.lexists(p) else 0 for f, p in paths.items()}


def adopt(run: Run, repo: Repo) -> None:
    """Take over the one flat folder of a 0.1 run as its first snapshot.

    Sessions could write to it, its caches included. The caches are dropped, so that nothing
    planted there is installed again.
    """
    flat, store, making = run.dir / "deps", packages(run.dir), run.dir / "packages.tmp"
    if store.exists():
        return
    if flat.is_dir() and any(flat.iterdir()):
        snapshot = making / (run.state.setup_hash or FLAT)
        snapshot.mkdir(parents=True, exist_ok=True)
        if uncommitted(repo):
            (snapshot / "in-work").touch()
        flat.rename(snapshot / "deps")
    elif not making.is_dir():  # it is there when a crash came after the rename
        return
    snapshot = next(making.iterdir())
    for name in ("uv-cache", "npm-cache"):
        remove(snapshot / "deps" / name)
    note(run, current=snapshot.name, in_work=snapshot.name)
    making.rename(store)


# -- clearing up -----------------------------------------------------------------------------


def clear_unused(store: Path, keep: str) -> None:
    """Remove the snapshots that no run uses. Call it with the lock held."""
    top = store.parent
    used = {keep, *(current(d) for d in [top, *top.glob("children/*")])}
    for path in store.iterdir():
        # What is left of a removal that was cut off, or a snapshot. Not the cache or the lock.
        if re.fullmatch(r"old-.*|[0-9a-f]{64}", path.name) and path.name not in used:
            remove(path)


def remove(path: Path) -> None:
    """Delete a folder that containers wrote, or a link in its place, without following links.

    It is renamed first: half a snapshot must never pass for a whole one.
    """
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        old = path.with_name(f"old-{uuid.uuid4().hex}")
        path.rename(old)
        # Some installers leave folders without write permission. chmod skips links in a tree.
        subprocess.run(["chmod", "-R", "u+rwX", str(old)], capture_output=True)
        shutil.rmtree(old, ignore_errors=True)
