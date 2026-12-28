"""Package snapshots, with setup commands that run on this machine instead of in a container."""

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agentic_harness import deps
from agentic_harness.config import parse
from agentic_harness.network import SandboxError
from agentic_harness.repo import Repo, git
from agentic_harness.sandbox import Output
from agentic_harness.state import Run, RunState

SETUP = "mkdir -p $DEPS/bin; echo $(cat reqs.txt) > $DEPS/bin/tool; echo ran >> $CACHE/runs"


def config(setup=SETUP):
    return parse(f"[gate]\nsetup = [{json.dumps(setup)}]\nsetup_inputs = ['reqs.txt']\n")


def mounts(run_dir, kind, writable=True):
    """What `docker run` is told, as {place in the container: (folder here, mode)}."""
    args = deps.mount_args(run_dir, kind, writable=writable)
    volumes = [b.rsplit(":", 2) for a, b in zip(args, args[1:], strict=False) if a == "-v"]
    return {place: (Path(folder), mode) for folder, place, mode in volumes}


class Box:
    """Runs setup with the folders that the real container would get."""

    def __init__(self, run_dir):
        self.dir = run_dir

    def setup(self, script, log):
        at = mounts(self.dir, "setup")
        env = {**os.environ, "DEPS": str(at["/deps"][0]), "CACHE": str(at["/cache"][0])}
        p = subprocess.run(
            ["bash", "-c", script], cwd=self.dir / "work", env=env, capture_output=True, text=True
        )
        return Output(p.returncode, p.stdout + p.stderr)


class Project:
    """A run, or a child of one, with the calls that the engine makes."""

    def __init__(self, folder, repo, parent=""):
        state = RunState(id=folder.name, source="", base="", branch="b", parent=parent)
        self.dir, self.repo, self.run = folder, repo, Run(folder, state)
        for sub in ("logs", "deps"):
            (folder / sub).mkdir(exist_ok=True)
        self.run.save()

    def install(self, reqs=None, setup=SETUP, box=None):
        if reqs is not None:
            (self.repo.work / "reqs.txt").write_text(reqs)
        return deps.install(config(setup), self.run, self.repo, box or Box(self.dir))

    def tool(self, kind="check"):
        return (mounts(self.dir, kind)["/deps"][0] / "bin" / "tool").read_text().strip()

    def child(self, name):
        folder = self.dir / "children" / name
        folder.mkdir(parents=True)
        return Project(folder, Repo.for_child(self.dir, folder, name), parent="r")

    def setups(self):
        return len((self.dir / "packages" / "cache" / "runs").read_text().splitlines())

    def snapshots(self):
        return {p.name for p in (self.dir / "packages").iterdir() if len(p.name) == 64}


@pytest.fixture
def top(tmp_path, source):
    (source / "reqs.txt").write_text("one")
    (source / ".gitignore").write_text("node_modules/\n")
    git("add", "-A", cwd=source)
    git("commit", "-q", "-m", "manifest", cwd=source)
    folder = tmp_path / "run"
    folder.mkdir()
    return Project(folder, Repo.copy(source, folder, "main", "b"))


def test_what_each_container_sees(top):
    # Nothing installed yet: a folder that is gone with the container, never one on this machine.
    for kind in ("agent", "check"):
        args = deps.mount_args(top.dir, kind, writable=True)
        assert args == ["--tmpfs", "/deps:exec,mode=1777"]
    assert top.install() == ""
    snapshot = top.dir / "packages" / top.run.state.setup_hash / "deps"
    for kind, writable in (("agent", True), ("agent", False), ("check", True)):
        assert mounts(top.dir, kind, writable) == {"/deps": (snapshot, "ro")}
    # Only setup writes, and it writes to neither the snapshot nor a cache that others see.
    at = mounts(top.dir, "setup")
    assert at["/deps"] == (top.dir / "packages" / "new" / "deps", "rw")
    assert at["/cache"] == (top.dir / "packages" / "cache", "rw")


def test_no_setup_configured(top):
    assert deps.install(parse(""), top.run, top.repo, Box(top.dir)) == ""
    assert not (top.dir / "packages").exists()


def test_new_manifest_and_back(top):
    top.install()
    first = top.run.state.setup_hash
    old = top.dir / "packages" / first / "deps" / "bin" / "tool"
    top.install("two", setup=SETUP)
    assert top.tool() == "two" and old.read_text().strip() == "one"  # written into, not replaced
    assert top.install("one") == "" and top.tool() == "one"
    assert top.run.state.setup_hash == first and top.setups() == 2
    assert Run.load(top.dir).state.setup_hash == first
    assert top.install() == "" and top.setups() == 2


def test_starts_from_the_previous_snapshot(top):
    top.install()
    setup = "cp $DEPS/bin/tool $DEPS/bin/before; echo new > $DEPS/bin/tool"
    assert top.install("two", setup) == ""
    assert (mounts(top.dir, "check")["/deps"][0] / "bin" / "before").read_text() == "one\n"


def test_failed_setup_changes_nothing(top):
    top.install()
    problem = top.install("two", "echo broken > $DEPS/bin/tool; echo no such package; exit 3")
    assert "exit 3" in problem and "no such package" in problem
    assert top.tool() == "one" and len(top.snapshots()) == 1
    assert not (top.dir / "packages" / "new").exists()
    assert top.install("one") == "" and top.setups() == 1


def test_failed_copy_is_a_fault_of_the_machine(top, monkeypatch):
    top.install()
    monkeypatch.setenv("PATH", str(top.dir / "bin"))
    (top.dir / "bin").mkdir()
    (top.dir / "bin" / "cp").write_text("#!/bin/sh\necho disk full >&2; exit 1\n")
    (top.dir / "bin" / "cp").chmod(0o755)
    monkeypatch.setattr(deps, "clear_unused", lambda *a, **k: None)
    with pytest.raises(SandboxError, match="disk full"):
        top.install("two")


def test_interrupted_setup(top):
    top.install()

    class Killed(Box):
        def setup(self, script, log):
            super().setup("echo half > $DEPS/bin/half", log)
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        top.install("two", box=Killed(top.dir))
    assert top.tool() == "one"
    again = Project(top.dir, top.repo)  # as after a restart, with nothing kept in memory
    assert again.install() == "" and again.tool() == "two"
    assert not (mounts(top.dir, "check")["/deps"][0] / "bin" / "half").exists()


def test_planted_links(top, tmp_path):
    """Links in packages stay links, and clearing up never reaches through one."""
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "keep").write_text("x")
    plant = f"{SETUP}; ln -sfn {mine} $DEPS/link; ln -sfn {mine} $DEPS/uv-cache"
    for reqs in ("one", "two", "three", "four"):
        assert top.install(reqs, plant) == ""
    link = mounts(top.dir, "check")["/deps"][0] / "link"
    assert link.is_symlink() and len(top.snapshots()) == 2
    deps.remove(link)
    assert (mine / "keep").read_text() == "x" and not link.is_symlink()

    # A manifest that is a link is read only when it stays inside the project.
    work = top.repo.work
    (work / "reqs.txt").unlink()
    digests = []
    (work / "real.txt").write_text("a")
    for target in ("real.txt", mine / "keep", "/dev/zero", "reqs.txt", "missing"):
        (work / "reqs.txt").symlink_to(target)
        digests.append(deps.digest_of(config(), top.repo))
        (work / "reqs.txt").unlink()
    assert digests[0] != digests[1] and len(set(digests[1:])) == 1


def test_folders_without_write_permission_can_go(top):
    locked = "mkdir -p $DEPS/mod; echo x > $DEPS/mod/f; chmod 555 $DEPS/mod; echo $RANDOM"
    for reqs in ("one", "two", "three"):
        assert top.install(reqs, locked) == ""
    assert len(top.snapshots()) == 2
    assert not list((top.dir / "packages").glob("old-*"))


def test_children_share_and_do_not_disturb_each_other(top):
    top.install()
    a, b = top.child("a"), top.child("b")
    assert a.tool() == "one"  # even before its first install
    assert a.install() == b.install() == "" and top.setups() == 1
    a.install("two")
    b.install("three")
    assert (top.tool(), a.tool(), b.tool()) == ("one", "two", "three")
    assert not (a.dir / "packages").exists()
    # One that somebody uses stays, however many come after it.
    for reqs in ("four", "five", "six"):
        a.install(reqs)
    assert (top.tool(), a.tool(), b.tool()) == ("one", "six", "three")
    assert len(top.snapshots()) == 4  # these three, and the one that `a` used before
    top.install("six")
    assert top.setups() == 6 and top.tool() == "six"


@pytest.mark.parametrize("other", ["two", "three"])
def test_two_children_install_at_the_same_time(top, other):
    top.install()
    children = [top.child("a"), top.child("b")]
    slow = "echo in >> $CACHE/turns; sleep 0.5; echo out >> $CACHE/turns; " + SETUP
    # Each opens the lock file for itself, so threads wait for each other as processes do.
    with ThreadPoolExecutor() as pool:
        jobs = [
            pool.submit(c.install, r, slow) for c, r in zip(children, ("two", other), strict=True)
        ]
        assert [job.result(30) for job in jobs] == ["", ""]
    assert [c.tool() for c in children] == ["two", other]
    same = other == "two"
    assert top.setups() == (2 if same else 3)
    turns = (top.dir / "packages" / "cache" / "turns").read_text().split()
    assert turns == ["in", "out"] * (1 if same else 2)


NPM = "rm -rf node_modules; mkdir node_modules; cp reqs.txt node_modules/x; echo ran >> $CACHE/runs"


def test_packages_in_the_work_folder(top):
    def inside(project):
        return (project.repo.work / "node_modules" / "x").read_text()

    assert top.install(setup=NPM) == "" and top.install(setup=NPM) == "" and top.setups() == 1
    child = top.child("a")
    assert child.install(setup=NPM) == "" and inside(child) == "one" and top.setups() == 2
    assert child.install(setup=NPM) == "" and top.setups() == 2

    time.sleep(0.01)
    assert child.install("two", NPM) == "" and inside(child) == "two" and inside(top) == "one"
    assert child.install("one", NPM) == "" and inside(child) == "one"
    # A failed setup leaves work/ half changed, so going back must set it up again.
    assert child.install("bad", NPM + "; test $(cat reqs.txt) != bad") != ""
    assert child.install("one", NPM) == "" and inside(child) == "one"


def test_a_lock_file_that_setup_brings_up_to_date(top):
    """The second child to make a change needs the new lock file as much as the first."""
    (top.repo.work / "reqs.lock").write_text("one")
    top.repo.stage()
    top.repo.commit("lock")
    setup = f"{SETUP}; cmp -s reqs.txt reqs.lock || cp reqs.txt reqs.lock"
    top.install(setup=setup)
    for child in (top.child("a"), top.child("b")):
        assert child.install("two", setup) == ""
        assert (child.repo.work / "reqs.lock").read_text() == "two"
    assert len(top.snapshots()) == 2


def test_a_run_from_version_0_1(top):
    top.run.state.setup_hash = known = deps.digest_of(config(), top.repo)
    for name in ("bin", "uv-cache", "npm-cache"):
        (top.dir / "deps" / name).mkdir()
    (top.dir / "deps" / "bin" / "tool").write_text("from 0.1")
    assert top.install() == "" and top.tool() == "from 0.1"
    assert top.run.state.setup_hash == known
    folder = mounts(top.dir, "check")["/deps"][0]
    assert [p.name for p in folder.iterdir()] == ["bin"]  # sessions could have poisoned the caches
    assert top.install("two") == "" and top.tool() == "two" and top.setups() == 1


def test_a_run_from_version_0_1_without_setup(top):
    """Its sessions installed what they needed by hand, and its checks rely on that."""
    (top.dir / "deps" / "bin").mkdir()
    (top.dir / "deps" / "bin" / "tool").write_text("by hand")
    # A crash right after the folder was moved, before anything was noted.
    snapshot = top.dir / "packages.tmp" / deps.FLAT
    snapshot.mkdir(parents=True)
    (top.dir / "deps").rename(snapshot / "deps")
    (top.dir / "deps").mkdir()
    assert deps.install(parse(""), top.run, top.repo, Box(top.dir)) == ""
    assert top.tool() == top.child("a").tool() == "by hand"


def test_a_merge_that_was_cut_off(top):
    """merge.py empties setup_hash first. The packages of the main line must survive that."""
    top.install()
    top.run.state.setup_hash = ""
    top.install("two")
    assert top.install("one") == "" and top.setups() == 2
