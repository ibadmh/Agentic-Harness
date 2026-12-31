"""The run's private copy of the project.

History (`git/`) and files (`work/`) sit in separate folders, and containers only ever see the
files. So a model cannot rewrite history, or plant a git hook that would later run on the host.
A session does get a git of its own, made by `history`: the harness never looks at it again.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from fnmatch import fnmatch
from pathlib import Path

IDENTITY = {
    "GIT_AUTHOR_NAME": "agentic-harness",
    "GIT_AUTHOR_EMAIL": "agentic-harness@localhost",
    "GIT_COMMITTER_NAME": "agentic-harness",
    "GIT_COMMITTER_EMAIL": "agentic-harness@localhost",
}


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: Path | None = None, own: bool = False, index: Path | None = None) -> str:
    """Run git. `own` is for the run's copies, where the person's git settings do not count.

    A .gitattributes file from a model can name any filter or merge driver in those settings, and
    git would run it on the host. Without the settings there is nothing to name.
    """
    env = dict(os.environ)
    if own:
        env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    p = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=cwd, capture_output=True, text=True, errors="replace",
        env={**env, **IDENTITY, "GIT_TERMINAL_PROMPT": "0"},
    )  # fmt: skip
    if p.returncode != 0:
        raise GitError(f"git {args[0]} failed: {p.stderr.strip()}")
    return p.stdout


def remove_tree(folder: Path) -> None:
    """Remove a folder that containers wrote, or a link in its place, without following links."""
    if folder.is_symlink() or folder.is_file():
        folder.unlink()
        return
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():  # some installers leave folders without write permission
        subprocess.run(["chmod", "-R", "u+rwX", "--", str(folder)], capture_output=True)
        shutil.rmtree(folder)


class Repo:
    def __init__(self, folder: Path):
        self.dir = folder
        self.git_dir = folder / "git"
        self.work = folder / "work"

    def _git(self, *args: str, index: Path | None = None) -> str:
        where = (f"--git-dir={self.git_dir}", f"--work-tree={self.work}")
        return git(*where, *args, cwd=self.work, own=True, index=index)

    @classmethod
    def copy(cls, source: Path, folder: Path, base: str, branch: str) -> Repo:
        """Copy the source at `base`. The source itself is only read."""
        repo = cls(folder)
        git("clone", "--bare", "--no-hardlinks", "--quiet", str(source), str(repo.git_dir))
        repo.work.mkdir()
        # A bare clone refuses a work tree until this is off.
        git(f"--git-dir={repo.git_dir}", "config", "core.bare", "false", own=True)
        repo._git("remote", "remove", "origin")
        repo._git("checkout", "--quiet", "-f", "-B", branch, base)
        return repo

    def tree(self, commit: str = "HEAD") -> str:
        """The id of a commit's files. Two commits with the same id hold the same files."""
        return self._git("rev-parse", f"{commit}^{{tree}}").strip()

    def drop_nested_repos(self) -> None:
        """git would read the config of a repo a model created inside work/, so remove any."""
        for root, dirs, names in os.walk(self.work):
            if ".git" in dirs:
                dirs.remove(".git")
            elif ".git" not in names:
                continue
            remove_tree(Path(root) / ".git")

    def commit(self, message: str) -> None:
        """Commit everything that git does not ignore. The files stay as they are."""
        self.drop_nested_repos()
        self._git("add", "-A")
        self._git("commit", "--quiet", "--allow-empty", "--no-verify", "-m", message)

    def export(self, commit: str, folder: Path) -> None:
        """Write the files of a commit, and nothing else, into an empty folder."""
        with tempfile.TemporaryDirectory(dir=self.dir) as t:
            index = Path(t) / "index"
            self._git("read-tree", commit, index=index)
            self._git("checkout-index", "-a", "-f", f"--prefix={folder}/", index=index)

    def history(self, target: Path, *commits: str) -> None:
        """A git folder that a session may use as it likes, with these states of the files.

        It holds no older history and no names: what was once committed by mistake stays private.
        """
        remove_tree(target)
        git("init", "--quiet", "--bare", "-b", "main", str(target), own=True)
        for key, value in (("core.bare", "false"), ("user.name", "session"),
                           ("user.email", "session@localhost")):  # fmt: skip
            git(f"--git-dir={target}", "config", key, value, own=True)
        for commit in commits:
            with tempfile.TemporaryDirectory(dir=self.dir) as t:
                self.export(commit, Path(t))
                where = (f"--git-dir={target}", f"--work-tree={t}")
                git(*where, "add", "-A", "-f", ".", cwd=Path(t), own=True)
                git(*where, "commit", "--quiet", "--allow-empty", "-m", "state", own=True)

    def older_tests_changed(self, base: str, patterns: tuple[str, ...]) -> list[str]:
        out = self._git(
            "diff", "--name-only", "--no-renames", "--diff-filter=MDT", "-z", base, "HEAD"
        )
        return [f for f in out.split("\0") if f and any(fnmatch(f, p) for p in patterns)]

    def size(self, base: str) -> str:
        return self._git("diff", "--shortstat", "--no-ext-diff", base, "HEAD").strip()

    def deliver(self, source: Path, branch: str) -> None:
        """Add the finished branch to the source repo. Its current checkout is not touched."""
        git("fetch", "--quiet", "--no-tags", str(self.git_dir), f"{branch}:{branch}", cwd=source)
