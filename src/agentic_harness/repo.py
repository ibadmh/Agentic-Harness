"""The run's private copy of the project.

History (`git/`) and files (`work/`) sit in separate folders, and containers only ever see
`work/`. So a model cannot rewrite history, or plant a git hook that would later run on the host.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

IDENTITY = {
    "GIT_AUTHOR_NAME": "agentic-harness",
    "GIT_AUTHOR_EMAIL": "agentic-harness@localhost",
    "GIT_COMMITTER_NAME": "agentic-harness",
    "GIT_COMMITTER_EMAIL": "agentic-harness@localhost",
}


SCRATCH = ".harness"  # where sessions put screenshots: never part of the work

# Ignored files that say nothing about the work: installed packages and caches.
CACHES = (
    SCRATCH, "node_modules", ".venv", "venv", "__pycache__", "*.pyc", "*.egg-info", ".*_cache",
    ".cache", ".tox", ".nox", ".next", ".turbo", ".vite", ".parcel-cache", ".svelte-kit",
    "*.tsbuildinfo", ".eslintcache", ".coverage", "coverage", "htmlcov", ".DS_Store",
)  # fmt: skip


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: Path | None = None, own: bool = False, ok: tuple[int, ...] = (0,)) -> str:
    """Run git. `own` is for the run's copies, where the person's git settings do not count.

    A .gitattributes file from a model can name any filter or merge driver in those settings, and
    git would run it on the host. Without the settings there is nothing to name.
    """
    env = dict(os.environ)
    if own:
        env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        # A clean-up in the background could take a file away while a child copies the history.
        args = ("-c", "gc.auto=0", "-c", "maintenance.auto=false", *args)
    p = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        errors="replace",
        env={**env, **IDENTITY, "GIT_TERMINAL_PROMPT": "0"},
    )
    if p.returncode not in ok:
        raise GitError(f"git {args[0]} failed: {p.stderr.strip()}")
    return p.stdout


class Repo:
    def __init__(self, folder: Path):
        self.git_dir = folder / "git"
        self.work = folder / "work"

    def _git(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        where = (f"--git-dir={self.git_dir}", f"--work-tree={self.work}")
        return git(*where, *args, cwd=self.work, own=True, ok=ok)

    @classmethod
    def copy(cls, source: Path, folder: Path, base: str, branch: str) -> Repo:
        """Copy the source at `base`. The source itself is only read."""
        repo = cls(folder)
        git("clone", "--bare", "--no-hardlinks", "--quiet", str(source), str(repo.git_dir))
        repo._start(branch, base)
        return repo

    @classmethod
    def for_child(cls, parent: Path, folder: Path, branch: str) -> Repo:
        """A copy of its own for one task, from the parent run's last commit.

        The history is hard-linked, which takes no time and no space. It is as safe as a full
        copy: git never writes into an object that exists, and deleting one, even in a clean-up,
        only removes that folder's link to it.
        """
        repo = cls(folder)
        git("clone", "--bare", "--single-branch", "--no-tags", "--quiet",
            str(parent / "git"), str(repo.git_dir), own=True)  # fmt: skip
        repo._start(branch, "HEAD")
        return repo

    def _start(self, branch: str, base: str) -> None:
        self.work.mkdir()
        # A bare clone refuses a work tree until this is off.
        git(f"--git-dir={self.git_dir}", "config", "core.bare", "false", own=True)
        self._git("remote", "remove", "origin")
        self._git("checkout", "--quiet", "-f", "-B", branch, base)

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def tree(self, commit: str = "HEAD") -> str:
        """The id of a commit's files. Two commits with the same id hold the same files."""
        return self._git("rev-parse", f"{commit}^{{tree}}").strip()

    def files(self) -> list[str]:
        return [f for f in self._git("ls-files", "-z").split("\0") if f]

    def discard(self) -> None:
        """Back to the last commit. Ignored files, such as installed packages, stay."""
        self.drop_nested_repos()
        scratch = self.work / SCRATCH
        if scratch.is_dir() and not scratch.is_symlink():
            shutil.rmtree(scratch)
        else:
            scratch.unlink(missing_ok=True)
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
        # Named here and not in an ignore file, which a model's own .gitignore could overrule.
        self._git("add", "-A", "--", ".", f":(exclude,top){SCRATCH}")
        return self.staged()

    def staged(self) -> list[str]:
        out = self._git("diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
        return [f for f in out.split("\0") if f]

    def ignored(self) -> list[str]:
        """Files that git ignores and that are not known packages or caches."""
        self.drop_nested_repos()
        out = self._git("ls-files", "-z", "--others", "--ignored", "--exclude-standard")
        return [
            f for f in out.split("\0")
            if f and not any(fnmatch.fnmatch(p, c) for p in PurePosixPath(f).parts for c in CACHES)
        ]  # fmt: skip

    def ignored_new(self, before: Iterable[str]) -> list[str]:
        """Ignored files made since `before`: a check can read them, but nobody will get them."""
        return sorted(set(self.ignored()) - set(before))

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
        """Undo whatever a command left behind, keeping what is staged and the scratch folder."""
        self.drop_nested_repos()
        self._git("checkout", "--quiet", "--", ".")
        self._git("clean", "-ffdq", "-e", f"/{SCRATCH}")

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
                self._delete(path)

    def load(self, tree: str) -> None:
        """Make the index and the clean folder exactly a saved tree, on top of the last commit."""
        self._git("read-tree", "--reset", "-u", tree)

    def _delete(self, path: str) -> None:
        """Delete a file in work/, but never through a link: that would reach the host's files."""
        folders = [self.work / p for p in PurePosixPath(path).parents if p.name]
        if any(f.is_symlink() or not f.is_dir() for f in folders):
            return  # the folder itself was replaced, so the file is gone already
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

    # -- joining a child's work (see merge.py) -----------------------------------------------

    def fetch(self, other: Repo) -> str:
        """Bring in the last commit of another run's copy, without changing any file here."""
        self._git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                  "--no-write-fetch-head", str(other.git_dir), "HEAD")  # fmt: skip
        return other.head()

    def merged_tree(self, commit: str) -> tuple[str, list[str], list[str]]:
        """Merge a commit into the last one, in the history only: no file in work/ changes.

        Returns the tree, the files in conflict (which hold conflict marks in that tree), and
        what git says about each conflict.
        """
        out = self._git("merge-tree", "--write-tree", "-z", "--name-only", "--messages",
                        "HEAD", commit, ok=(0, 1)).split("\0")  # fmt: skip
        end = out.index("") if "" in out else len(out)
        files, rest, notes = out[1:end], out[end + 1 :], []
        # Each note is: a number of paths, the paths, a kind and a text.
        while rest and rest[0].isdigit():
            n = int(rest[0])
            if rest[n + 1].startswith("CONFLICT"):
                notes.append(rest[n + 2].strip())
            rest = rest[n + 3 :]
        return out[0], files, notes

    def lay(self, tree: str) -> None:
        """Make the files and what is staged equal to a tree. The last commit stays the same."""
        self._git("read-tree", "--reset", "-u", tree)

    def staged_tree(self) -> str:
        return self._git("write-tree").strip()

    def commit_merge(self, tree: str, other: str, message: str) -> str:
        """Commit a tree as the merge of the last commit and another. One step moves the branch."""
        head = self.head()
        parents = ["-p", head] + (["-p", other] if other != head else [])
        commit = self._git("commit-tree", tree, *parents, "-m", message).strip()
        self._git("update-ref", "-m", "merge", "HEAD", commit, head)
        self.discard()
        return commit

    def read(self, commit: str, path: str, limit: int = 1_000_000) -> str:
        """A text file from the history, or nothing when it is not there, too large or binary."""
        try:
            if int(self._git("cat-file", "-s", f"{commit}:{path}")) > limit:
                return ""
            text = self._git("cat-file", "blob", f"{commit}:{path}")
        except GitError:
            return ""
        return "" if "\0" in text else text

    def fork_point(self, commit: str) -> str:
        return self._git("merge-base", "HEAD", commit).strip()

    def titles(self, since: str, path: str) -> list[str]:
        """The first lines of the main line's commits that changed a file."""
        return self._git("log", "--first-parent", "--format=%s", f"{since}..HEAD",
                         "--", f":(top,literal){path}").splitlines()  # fmt: skip

    def find(self, since: str, line: str) -> str:
        """The commit on the main line whose message has this line, or nothing."""
        out = self._git("log", "--first-parent", "--format=%H", "--fixed-strings",
                        f"--grep={line}", f"{since}..HEAD")  # fmt: skip
        return out.partition("\n")[0]

    def trailer(self, commit: str, key: str) -> str:
        form = f"--format=%(trailers:key={key},valueonly)"
        return self._git("log", "-1", "--no-walk", form, commit).strip()

    def unlock(self) -> None:
        """Remove locks of a git command that was cut off. Only for when nothing else runs."""
        for lock in (*self.git_dir.glob("*.lock"), *(self.git_dir / "refs").rglob("*.lock")):
            lock.unlink()

    def deliver(self, source: Path, branch: str) -> None:
        """Add the finished branch to the source repo. Its current checkout is not touched."""
        git("fetch", "--quiet", "--no-tags", str(self.git_dir), f"{branch}:{branch}", cwd=source)
