"""Entry script for tests/test_children.py: real parent and child processes, with a fake model.

    fake_run.py parent <run folder> <lab folder>     what `work` does for one run
    fake_run.py <run folder of a child>              what `child` does

The lab folder holds sessions.log, and a file `hold` that keeps builders busy while it exists.
"""

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

from conftest import LocalSandbox

from agentic_harness import children, runner
from agentic_harness.claude import Answer
from agentic_harness.merge import Merged
from agentic_harness.repo import GitError, Repo


def for_child(parent, folder, branch):
    return Repo.copy(parent / "git", folder, Repo(parent).head(), branch)


def merge(e, task, folder):
    """A real git merge, without the checks that merge.py makes."""
    child = Repo(folder)
    try:
        e.repo._git("fetch", "--quiet", str(child.git_dir), "HEAD")
        e.repo._git("merge", "--quiet", "--no-ff", "-m", f"merge {task.id}", "FETCH_HEAD")
    except GitError:
        problem = e.repo._git("diff")
        e.repo._git("merge", "--abort")
        return Merged(False, problem=f"conflict:\n{problem}")
    return Merged(True, e.repo.head())


class Sandbox(LocalSandbox):
    def __init__(self, cfg, run_dir, standby, login):
        super().__init__(run_dir / "work")
        self.run_dir = run_dir

    @contextlib.contextmanager
    def running(self):
        """The container is a process that outlives us, unless we clean up."""
        p = subprocess.Popen(["sleep", "300"], start_new_session=True)
        (self.run_dir / "container").write_text(str(p.pid))
        try:
            yield self
        finally:
            p.kill()
            p.wait()
            (self.run_dir / "container").unlink()


class Model:
    def __init__(self, sandbox, **_):
        self.work, self.lab = sandbox.work, Path(os.environ["LAB"])
        self.name = sandbox.run_dir.name

    def ask(self, role, prompt, schema, log, *, writable):
        with (self.lab / "sessions.log").open("a") as f:
            f.write(f"{self.name} {role.name}\n")
        if role.name == "tester":
            test = f"from {self.name} import f\n\nassert f() == 1\n"
            (self.work / f"test_{self.name}.py").write_text(test)
        else:
            while (self.lab / "hold").exists():
                time.sleep(0.05)
            (self.work / f"{self.name}.py").write_text("def f():\n    return 1\n")
        return Answer({"summary": f"built {self.name}", "test_problem": ""}, "", 1.0)


if __name__ == "__main__":
    runner.DockerSandbox = Sandbox
    runner.ClaudeCode = Model
    runner.secrets = lambda: {"ANTHROPIC_API_KEY": "none"}
    children.COMMAND = [sys.executable, __file__]
    Repo.for_child = for_child
    if sys.argv[1] == "parent":
        # Until the engine calls it by itself: the part of Engine.execute that matters here.
        def execute(e):
            if e.run.state.parent:
                return whole(e)
            e.run.requeue_interrupted()
            children.run_all(e, merge)

        whole, runner.Engine.execute = runner.Engine.execute, execute
        sys.exit(0 if runner.with_engine(Path(sys.argv[2]), "execute") else 1)
    sys.exit(children.main(Path(sys.argv[1])))
