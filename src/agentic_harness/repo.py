"""The run's private copy of the project.

History (`git/`) and files (`work/`) sit in separate folders, and containers only ever see
`work/`. So a model cannot rewrite history, or plant a git hook that would later run on the host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

IDENTITY = {
    "GIT_AUTHOR_NAME": "agentic-harness",
    "GIT_AUTHOR_EMAIL": "agentic-harness@localhost",
    "GIT_COMMITTER_NAME": "agentic-harness",
    "GIT_COMMITTER_EMAIL": "agentic-harness@localhost",
}


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: Path | None = None) -> str:
    p = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, **IDENTITY, "GIT_TERMINAL_PROMPT": "0"},
    )
    if p.returncode != 0:
        raise GitError(f"git {args[0]} failed: {p.stderr.strip()}")
    return p.stdout


class Repo:
    def __init__(self, folder: Path):
        self.git_dir = folder / "git"
        self.work = folder / "work"

    def _git(self, *args: str) -> str:
        return git(f"--git-dir={self.git_dir}", f"--work-tree={self.work}", *args, cwd=self.work)

    @classmethod
    def copy(cls, source: Path, folder: Path, base: str, branch: str) -> Repo:
        """Copy the source at `base`. The source itself is only read."""
        repo = cls(folder)
        git("clone", "--bare", "--no-hardlinks", "--quiet", str(source), str(repo.git_dir))
        repo.work.mkdir()
        # A bare clone refuses a work tree until this is off.
        git(f"--git-dir={repo.git_dir}", "config", "core.bare", "false")
        repo._git("remote", "remove", "origin")
        repo._git("checkout", "--quiet", "-f", "-b", branch, base)
        return repo

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def files(self) -> list[str]:
        return [f for f in self._git("ls-files", "-z").split("\0") if f]

    def discard(self) -> None:
        """Back to the last commit. Ignored files, such as installed packages, stay."""
        self.drop_nested_repos()
        self._git("reset", "--quiet", "--hard", "HEAD")
        self._git("clean", "-ffdq")

    def drop_nested_repos(self) -> None:
        """git would read the config of a repo a model created inside work/, so remove any."""
        for root, dirs, names in os.walk(self.work):
            if ".git" not in dirs and ".git" not in names:
                continue
            found = Path(root) / ".git"
            if found.is_dir() and not found.is_symlink():
                shutil.rmtree(found)
                dirs.remove(".git")
            else:
                found.unlink()

    def stage(self) -> list[str]:
        """Stage everything and return the changed paths."""
        self.drop_nested_repos()
        self._git("add", "-A")
        out = self._git("diff", "--cached", "--name-only", "--no-renames", "-z")
        return [f for f in out.split("\0") if f]

    def restore(self, paths: list[str]) -> list[str]:
        """Put committed versions of these files back. Returns the ones that had been changed."""
        tracked = set(self._git("ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"))
        paths = [p for p in paths if p in tracked]
        if not paths:
            return []
        changed = [f for f in self.stage() if f in set(paths)]
        if changed:
            self._git("checkout", "--quiet", "HEAD", "--", *changed)
        return changed

    def put_back(self, paths: list[str], commit: str) -> None:
        """Stage these files as they were in an older commit."""
        self._git("checkout", "--quiet", commit, "--", *paths)

    def unstage(self, paths: list[str]) -> None:
        """Drop changes to these paths, including files that are new."""
        self._git("reset", "--quiet", "HEAD", "--", *paths)
        self._git("checkout", "--quiet", "--", ".")
        self._git("clean", "-ffdq", "--", *paths)

    def tidy(self) -> None:
        """Undo whatever a command left behind, keeping what is staged."""
        self.drop_nested_repos()
        self._git("checkout", "--quiet", "--", ".")
        self._git("clean", "-ffdq")

    def set_aside(self) -> tuple[str, list[str]]:
        """Save uncommitted work as a git tree and go back to the last commit."""
        changed = self.stage()
        tree = self._git("write-tree").strip()
        self.discard()
        return tree, changed

    def bring_back(self, saved: tuple[str, list[str]], keep: list[str]) -> None:
        """Lay saved work over the current commit, leaving the files in `keep` as they are."""
        tree, changed = saved
        there = set(self._git("ls-tree", "-r", "-z", "--name-only", tree).split("\0"))
        for path in changed:
            if path in keep:
                continue
            if path in there:
                self._git("checkout", "--quiet", tree, "--", path)
            else:
                (self.work / path).unlink(missing_ok=True)

    def remove(self, paths: list[str]) -> None:
        self._git("rm", "--quiet", "--ignore-unmatch", "--", *paths)

    def commit(self, message: str) -> str:
        """Commit exactly what was staged, whatever the checks did to the folder since."""
        self._git("commit", "--quiet", "--allow-empty", "--no-verify", "-m", message)
        self.discard()
        return self.head()

    def diff(self, base: str, stat: bool = False) -> str:
        args = ["--stat=160"] if stat else []
        return self._git("diff", *args, "--no-ext-diff", "--no-textconv", base, "HEAD")

    @classmethod
    def for_child(cls, parent: Path, folder: Path, branch: str) -> Repo:
        """A copy of its own for one task, from the parent run's last commit."""
        raise NotImplementedError

    def deliver(self, source: Path, branch: str) -> None:
        """Add the finished branch to the source repo. Its current checkout is not touched."""
        git("fetch", "--quiet", "--no-tags", str(self.git_dir), f"{branch}:{branch}", cwd=source)
