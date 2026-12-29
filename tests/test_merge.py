"""The merge queue: children made side by side join the parent one at a time."""

import os
from pathlib import Path

import pytest
from conftest import CONFIG, FakeAgent, LocalSandbox, task, write

from agentic_harness import merge as merging
from agentic_harness.config import parse
from agentic_harness.deps import current, digest_of
from agentic_harness.engine import Engine
from agentic_harness.merge import clean_up, merge
from agentic_harness.repo import Repo, git
from agentic_harness.sandbox import Output
from agentic_harness.scout import NoScout
from agentic_harness.standby import Standby
from agentic_harness.state import DONE, Run, RunState, Task

GOOD_A = "def f():\n    return 1\n"
SETUP = CONFIG.replace("[gate]", '[gate]\nsetup = ["install"]\nsetup_inputs = ["needs.txt"]')


def test_for(ident: str) -> str:
    return f"import {ident}\n\n\ndef test_{ident}():\n    assert {ident}\n"


test_for.__test__ = False  # type: ignore[attr-defined]


class CountingGate:
    """The real gate, with a count of how often it ran and on what."""

    def __init__(self, e: Engine):
        self.gate, self.seen = e.gate, []

    def check(self, task: Task, label: str, changed: list[str] | None = None):  # type: ignore[no-untyped-def]
        self.seen.append((label, changed))
        return self.gate.check(task, label, changed)


@pytest.fixture
def parent(make):  # type: ignore[no-untyped-def]
    def build(*tasks: Task, config: str = CONFIG, **files: str) -> Engine:
        engine, _ = make(*tasks, config=config)
        engine.run.state.baseline_failing = []
        for name, text in files.items():
            put(engine.repo, {name.replace("__", "."): text})
        if files:
            engine.repo.stage()
            engine.repo.commit("files to start with")
        engine.gate = CountingGate(engine)
        return engine

    return build


def put(repo: Repo, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = repo.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink()
        else:
            path.write_text(text)


def start(e: Engine, ident: str) -> tuple[Run, Repo]:
    folder = e.run.dir / "children" / ident
    folder.parent.mkdir(exist_ok=True)
    mine = Run.load(e.run.dir).state.tasks  # copies, as in a process of its own
    state = RunState(id=ident, source="", base=e.repo.head(), branch=f"harness/r-{ident}")
    state.parent, state.baseline_failing = e.run.state.id, []
    state.tasks = [t for t in mine if t.status == DONE or t.id == ident]
    config = (e.run.dir / "config.toml").read_text()
    run = Run.create(folder, state, "", config)
    return run, Repo.for_child(e.run.dir, folder, state.branch)


def finish(child: tuple[Run, Repo], files: dict[str, str | None]) -> Path:
    """What a child leaves behind: a commit with tests, a commit with the work, and its state."""
    run, repo = child
    t = next(t for t in run.state.tasks if t.id == run.state.id)
    put(repo, {t.acceptance[0]: test_for(t.id)})
    repo.stage()
    repo.commit(f"{t.id}: acceptance tests")
    put(repo, {f"{t.id}.py": "x = 1\n", **files})
    repo.stage()
    t.commit = repo.commit(f"{t.id}: {t.title}\n\nok")
    t.status, t.tests_ready, t.attempts, t.note = DONE, True, 2, "a note"
    t.history = [{"attempt": 1}]
    run.add_progress(f"{t.id} {t.title}: did it")
    run.state.status = "finished"
    run.save()
    return run.dir


def join(e: Engine, ident: str) -> merging.Merged:
    t = next(t for t in e.run.state.tasks if t.id == ident)
    return merge(e, t, e.run.dir / "children" / ident)


def events(e: Engine, kind: str) -> list[str]:
    text = (e.run.dir / "events.jsonl").read_text() if (e.run.dir / "events.jsonl").exists() else ""
    return [x for x in text.splitlines() if f'"event": "{kind}"' in x]


def unchanged(e: Engine, head: str) -> bool:
    status = git(f"--git-dir={e.repo.git_dir}", f"--work-tree={e.repo.work}", "status",
                 "--porcelain", cwd=e.repo.work)  # fmt: skip
    return e.repo.head() == head and status == ""


# -- the copy ---------------------------------------------------------------------------------


def test_a_child_shares_history_but_cannot_damage_it(parent, tmp_path):
    e = parent(task("a"))
    _, repo = start(e, "a")
    assert repo.head() == e.repo.head() and not (repo.work / ".git").exists()
    objects = [p for p in (repo.git_dir / "objects").rglob("*") if p.is_file()]
    assert any(p.stat().st_nlink > 1 for p in objects)
    assert not (repo.git_dir / "objects/info/alternates").exists()
    # The worst a child can do is to throw its whole history away, and so can the parent.
    for p in objects:
        p.unlink()
    git(f"--git-dir={e.repo.git_dir}", "fsck", "--full")
    e.run.state.tasks.append(task("b"))
    e.run.save()
    _, other = start(e, "b")
    git(f"--git-dir={e.repo.git_dir}", "gc", "--quiet", "--prune=now")
    git(f"--git-dir={other.git_dir}", "fsck", "--full")


# -- merging ----------------------------------------------------------------------------------


def test_an_unmoved_parent_takes_the_childs_verdict_and_a_moved_one_does_not(parent):
    e = parent(task("a"), task("b"))
    a, b = start(e, "a"), start(e, "b")
    finish(a, {})
    finish(b, {})
    first, second = join(e, "a"), join(e, "b")
    assert first.ok and second.ok
    assert e.gate.seen == [("b-merge-1", ["b.py", "test_b.py"])]
    assert ['"gate": "skipped"' in x for x in events(e, "merged")] == [True, False]
    done = Run.load(e.run.dir).state.tasks
    assert [(t.status, t.attempts, t.note, t.tests_ready) for t in done] == [
        (DONE, 2, "a note", True)
    ] * 2
    assert done[1].commit == second.commit == e.repo.head() and done[1].history == [{"attempt": 1}]
    log = git(f"--git-dir={e.repo.git_dir}", "log", "--format=%s")
    for title in ("a: Add a", "a: acceptance tests", "b: Add b", "b: acceptance tests"):
        assert title in log
    assert (e.run.dir / "progress.md").read_text() == "a Add a: did it\n\nb Add b: did it\n\n"


def test_children_that_really_ran_are_joined_and_delivered(parent, source):
    """End to end: two whole child runs, side by side from the same commit, then the branch."""
    e = parent(task("a"), task("b"))
    for ident, (run, repo) in {i: start(e, i) for i in "ab"}.items():
        agent = FakeAgent(repo.work)
        agent.then("tester", write(**{f"test_{ident}": test_for(ident)}))
        agent.then("builder", write(**{ident: "x = 1\n"}))
        sandbox = LocalSandbox(repo.work)
        Engine(parse(CONFIG), run, repo, sandbox, agent, NoScout(), Standby(None)).execute()
    assert join(e, "a").ok and join(e, "b").ok
    assert len(e.gate.seen) == 1  # the first was checked by its child already
    e.repo.deliver(source, "harness/r")
    files = git("ls-tree", "--name-only", "harness/r", cwd=source).split()
    assert {"a.py", "b.py", "test_a.py", "test_b.py"} <= set(files)


@pytest.mark.parametrize("reason", ["not finished", "failing", "config", "ignored"])
def test_the_gate_runs_when_the_child_did_not_check_everything(parent, reason):
    files = {}
    e = parent(task("a"), **{"__gitignore": "data/\n"})
    child = start(e, "a")
    if reason == "ignored":
        files = {"data/v.txt": "1"}
    folder = finish(child, files)
    run = child[0]
    if reason == "not finished":
        run.state.status = "paused"
    if reason == "failing":
        run.state.baseline_failing = ["all"]
    if reason == "config":
        (folder / "config.toml").write_text("")
    run.save()
    assert join(e, "a").ok
    assert len(e.gate.seen) == 1


def test_a_child_that_changed_nothing_is_done(parent):
    e = parent(task("a"), a__py="x = 1\n")
    run, repo = start(e, "a")
    run.state.tasks[0].status, run.state.status = DONE, "finished"
    put(e.repo, {"test_a.py": test_for("a")})
    run.save()
    before = e.repo.tree()
    e.run.state.tasks[0].acceptance = []
    assert join(e, "a").ok
    assert e.run.state.tasks[0].status == DONE and e.repo.tree() == before


def test_an_unfinished_child_is_not_merged(parent):
    e = parent(task("a"))
    start(e, "a")
    head = e.repo.head()
    assert "not finished" in join(e, "a").problem and unchanged(e, head)


def test_two_children_edit_the_same_line(parent):
    e = parent(task("a"), task("b"), shared__py="# HEAD request\nlimit = 1\n")
    a, b = start(e, "a"), start(e, "b")
    finish(a, {"shared.py": "# HEAD request\nlimit = 2\n"})
    finish(b, {"shared.py": "# HEAD request\nlimit = 3\n"})
    head = join(e, "a").commit
    result = join(e, "b")
    assert not result.ok and unchanged(e, head) and e.gate.seen == []
    assert "- shared.py, changed since you started by a (Add a)" in result.problem
    hunk = "# HEAD request\n<<<<<<< the main line\nlimit = 2\n=======\nlimit = 3\n>>>>>>> your work"
    assert hunk in result.problem
    assert e.run.state.tasks[1].status != DONE


def test_both_add_a_migration_with_the_same_number(parent):
    e = parent(task("a"), task("b"))
    a, b = start(e, "a"), start(e, "b")
    finish(a, {"migrations/002.sql": "create table a;\n"})
    finish(b, {"migrations/002.sql": "create table b;\n"})
    head = join(e, "a").commit
    result = join(e, "b")
    assert not result.ok and unchanged(e, head)
    assert "add/add" in result.problem and "create table a;" in result.problem


def test_a_clean_merge_that_fails_together_is_put_back(parent):
    e = parent(task("a"), task("b"), shared__py="def f(x):\n    return x\n")
    a, b = start(e, "a"), start(e, "b")
    finish(a, {"shared.py": "def f(x, y):\n    return x\n"})
    finish(b, {"b.py": "from shared import f\n\nx = f(1)\n"})
    head = join(e, "a").commit
    result = join(e, "b")
    assert not result.ok and unchanged(e, head) and not (e.repo.work / "b.py").exists()
    assert "passed all checks by itself" in result.problem and "TypeError" in result.problem


def test_deleted_on_one_side_and_edited_on_the_other(parent):
    e = parent(task("a"), task("b"), old__py="y = 1\n")
    a, b = start(e, "a"), start(e, "b")
    finish(a, {"old.py": None})
    finish(b, {"old.py": "y = 2\n"})
    head = join(e, "a").commit
    result = join(e, "b")
    assert not result.ok and unchanged(e, head)
    assert "modify/delete" in result.problem and "a (Add a)" in result.problem


def test_an_edit_follows_a_file_that_was_renamed(parent):
    lines = [f"v{n} = {n}\n" for n in range(20)]
    e = parent(task("a"), task("b"), old__py="".join(lines))
    a, b = start(e, "a"), start(e, "b")
    finish(a, {"old.py": None, "new.py": "".join(lines)})
    finish(b, {"old.py": "".join(lines).replace("v9 = 9", "v9 = 99")})
    assert join(e, "a").ok and join(e, "b").ok
    assert "v9 = 99" in (e.repo.work / "new.py").read_text()
    assert not (e.repo.work / "old.py").exists()


def test_a_large_binary_file(parent):
    e = parent(task("a"), task("b"))
    a, b = start(e, "a"), start(e, "b")
    data = os.urandom(8_000_000)
    for child, tail in ((a, b"a"), (b, b"b")):
        (child[1].work / "big.bin").write_bytes(data + tail)
        finish(child, {})
    assert join(e, "a").ok
    assert (e.repo.work / "big.bin").read_bytes() == data + b"a"
    result = join(e, "b")
    assert not result.ok and "big.bin" in result.problem and len(result.problem) < 3000


# -- finished tasks' tests --------------------------------------------------------------------


def test_finished_tests_stay_unless_the_child_may_change_them(parent):
    e = parent(task("a"), task("b"), task("c"), task("d"), task("e"))
    for ident in ("a", "b", "c"):
        start(e, ident)
        finish((Run.load(e.run.dir / "children" / ident), child_repo(e, ident)), {})
    assert all(join(e, i).ok for i in ("a", "b", "c"))
    e.run.state.tasks[3].files.append("test_b.py")  # named in the approved plan
    e.run.save()
    d = start(e, "d")
    d[0].state.tasks[-1].borrowed = ["test_c.py"]  # corrected by the child's tester
    edited = "def test_nothing():\n    pass\n"
    e.gate.seen.clear()
    finish(d, {"test_a.py": edited, "test_b.py": edited, "test_c.py": edited})
    assert join(e, "d").ok
    assert [(e.repo.work / f"test_{i}.py").read_text() == edited for i in "abc"] == [
        False, True, True,
    ]  # fmt: skip
    assert "test_a.py" in e.run.state.tasks[3].note
    assert len(e.gate.seen) == 1  # these are not the files the child's gate saw


def child_repo(e: Engine, ident: str) -> Repo:
    return Repo(e.run.dir / "children" / ident)


def test_a_folder_of_tests_swapped_for_a_link_is_put_back(parent, tmp_path):
    first = task("a")
    first.acceptance = ["checks/test_a.py"]
    e = parent(first, task("b"), config=CONFIG.replace('"test_*.py"', '"*test_*.py"'))
    finish(start(e, "a"), {})
    assert join(e, "a").ok
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_a.py").write_text("mine")
    child = start(e, "b")
    put(child[1], {"checks/test_a.py": None})
    (child[1].work / "checks").rmdir()
    os.symlink(outside, child[1].work / "checks")
    finish(child, {})
    assert join(e, "b").ok
    assert not (e.repo.work / "checks").is_symlink()
    assert (e.repo.work / "checks/test_a.py").read_text() == test_for("a")
    assert (outside / "test_a.py").read_text() == "mine"


# -- untrusted contents -----------------------------------------------------------------------


def test_nothing_a_child_commits_runs_on_the_host(parent, tmp_path, monkeypatch):
    """The person's own git settings can define drivers, and a file from a model can name them."""
    proof, outside = tmp_path / "ran", tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine")
    settings = tmp_path / "gitconfig"
    settings.write_text(
        f'[filter "x"]\n\tclean = touch {proof}; cat\n\tsmudge = touch {proof}; cat\n'
        f'[merge "x"]\n\tdriver = touch {proof}\n[diff "x"]\n\ttextconv = touch {proof}; cat\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    e = parent(task("a"), task("b"), shared__txt="1\n2\n3\n4\n5\n6\n7\n")
    a, b = start(e, "a"), start(e, "b")
    finish(
        a, {".gitattributes": "* filter=x merge=x diff=x\n", "shared.txt": "0\n2\n3\n4\n5\n6\n7\n"}
    )
    os.symlink(outside, b[1].work / "link")
    nested = b[1].work / "nested"
    nested.mkdir()
    git("init", "-q", cwd=nested)
    (nested / ".git/config").write_text(f"[core]\n\tfsmonitor = touch {proof}\n")
    finish(b, {"shared.txt": "1\n2\n3\n4\n5\n6\n8\n", "nested/n.txt": "n"})
    assert join(e, "a").ok and join(e, "b").ok
    assert not proof.exists()
    assert (e.repo.work / "shared.txt").read_text() == "0\n2\n3\n4\n5\n6\n8\n"
    assert (e.repo.work / "link").is_symlink() and not (e.repo.work / "nested/.git").exists()
    assert [p.name for p in outside.iterdir()] == ["keep.txt"]


# -- packages ---------------------------------------------------------------------------------


def test_packages_follow_the_merged_manifest_and_go_back_with_it(parent):
    e = parent(task("a"), task("b"), config=SETUP, needs__txt="one\n")
    installed = []

    def setup(script, log):
        text = (e.repo.work / "needs.txt").read_text()
        installed.append(text)
        return Output(1, "no such package") if "bad" in text else Output(0, "")

    e.sandbox.setup = setup
    a, b = start(e, "a"), start(e, "b")
    finish(a, {"needs.txt": "one\ntwo\n"})
    finish(b, {"needs.txt": "bad\none\n"})
    assert join(e, "a").ok
    head = e.repo.head()
    result = join(e, "b")
    if not result.ok and "no such package" not in result.problem:
        pytest.fail(result.problem)
    assert not result.ok and unchanged(e, head)
    # The failed install touched only its own copy, so the old packages need no new install.
    assert installed == ["one\ntwo\n", "bad\none\ntwo\n"]
    assert e.run.state.setup_hash == current(e.run.dir) == digest_of(e.cfg, e.repo)


# -- killed ------------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["lay", "gate", "commit_merge", "record", "save"])
def test_a_parent_killed_in_a_merge_neither_loses_nor_repeats_it(parent, monkeypatch, where):
    e = parent(task("a"), task("b"))
    a, b = start(e, "a"), start(e, "b")
    finish(a, {})
    finish(b, {"b.py": "x = 2\n"})
    join(e, "a")
    head = e.repo.head()

    def die(*_args, **_named):
        raise KeyboardInterrupt

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        if where in ("lay", "commit_merge"):
            m.setattr(Repo, where, die)
        elif where == "gate":
            m.setattr(e.gate, "check", die)
        elif where == "record":
            m.setattr(merging, "record", die)
        else:
            m.setattr(Run, "save", die)
        join(e, "b")
    (e.repo.git_dir / "index.lock").touch()  # a git command that was cut off leaves this
    e.run = e.gate.gate.run = Run.load(e.run.dir)
    clean_up(e)
    second = e.run.state.tasks[1]
    if where in ("record", "save"):
        assert second.status == DONE and second.commit == e.repo.head() != head
        clean_up(e)
    else:
        assert second.status != DONE and unchanged(e, head)
        assert join(e, "b").ok
    commit = e.repo.head()
    assert join(e, "b").commit == commit == e.repo.head()
    assert (e.run.dir / "progress.md").read_text().count("b Add b") == 1
    assert len(events(e, "merged")) == 2


def test_a_half_made_child_does_not_stop_the_clean_up(parent):
    e = parent(task("a"))
    folder = start(e, "a")[0].dir
    (folder / "git/HEAD").unlink()
    clean_up(e)
    assert e.run.state.tasks[0].status != DONE


# -- ignored files and scratch space ----------------------------------------------------------


def test_new_ignored_files_are_found_but_packages_are_not(parent):
    e = parent(__gitignore="data/\nnode_modules/\n*.log\n")
    put(e.repo, {"old.log": "x"})
    before = e.repo.ignored()
    put(e.repo, {"data/v.txt": "1", "web/node_modules/p/i.js": "1", "seen.txt": "1"})
    assert before == ["old.log"] and e.repo.ignored_new(before) == ["data/v.txt"]


def test_screenshots_are_never_committed(parent, tmp_path):
    e = parent(__gitignore="!.harness/\n")
    put(e.repo, {".harness/shot.png": "x", "a.py": "x = 1\n"})
    assert e.repo.stage() == ["a.py"]
    e.repo.tidy()
    assert (e.repo.work / ".harness/shot.png").exists()
    e.repo.commit("work")
    assert not (e.repo.work / ".harness").exists() and ".harness/shot.png" not in e.repo.files()
    (tmp_path / "shot.png").write_text("mine")
    os.symlink(tmp_path, e.repo.work / ".harness")
    assert e.repo.stage() == []
    e.repo.discard()
    assert not (e.repo.work / ".harness").is_symlink() and (tmp_path / "shot.png").exists()


@pytest.mark.parametrize("becomes", ["link", "file"])
def test_saved_work_that_replaced_a_folder_deletes_nothing_outside(parent, tmp_path, becomes):
    """bring_back deleted `x/keep.txt` through the link `x`, in a folder of the host."""
    e = parent()
    put(e.repo, {"x/keep.txt": "old"})
    e.repo.stage()
    e.repo.commit("a folder")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine")
    put(e.repo, {"x/keep.txt": None})
    (e.repo.work / "x").rmdir()
    if becomes == "link":
        os.symlink(outside, e.repo.work / "x")
    else:
        put(e.repo, {"x": "a file now"})
    saved = e.repo.set_aside()
    assert (e.repo.work / "x/keep.txt").read_text() == "old"
    e.repo.bring_back(saved, keep=[])
    assert (e.repo.work / "x").is_symlink() == (becomes == "link")
    assert not (e.repo.work / "x").is_dir() or becomes == "link"
    assert (outside / "keep.txt").read_text() == "mine"
