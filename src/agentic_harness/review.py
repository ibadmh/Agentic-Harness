"""The review: a strong model reads the branch, and its blocking findings become tasks."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .context import packet, rules, template
from .sessions import STR, ask, object_schema
from .state import DONE, QUEUED, Task, write_atomic

if TYPE_CHECKING:
    from .engine import Engine

REVIEW_SCHEMA = object_schema(
    summary=STR,
    findings={
        "type": "array",
        "items": object_schema(
            title=STR,
            severity={"type": "string", "enum": ["blocking", "minor"]},
            file=STR,
            problem=STR,
            how_to_test=STR,
        ),
    },
)


def review(e: Engine) -> bool:
    """Review the whole branch. Returns True when it added tasks to work on."""
    state = e.run.state
    if state.reviewed or not any(t.status == DONE for t in state.tasks):
        return False
    # Every session can read shared/, and only the harness writes there.
    write_atomic(e.run.dir / "shared" / "branch.diff", e.repo.diff(state.base))
    unfinished = [
        {"id": t.id, "title": t.title, "status": t.status} for t in state.tasks if t.status != DONE
    ]
    prompt = packet(
        template("review", diff="/shared/branch.diff"),
        [
            ("project_rules", rules(e.repo)),
            ("design", e.run.design),
            ("changed_files", e.repo.diff(state.base, stat=True)[-8000:]),
            ("unfinished_tasks", json.dumps(unfinished, indent=1) if unfinished else ""),
        ],
    )
    n = state.review_round + 1
    answer = ask(e, "reviewer", prompt, REVIEW_SCHEMA, f"review-{n}")
    if answer.data is None:
        state.note = f"The review did not finish: {answer.problem}"
        state.reviewed = True
        e.run.save()
        return False
    (e.run.dir / f"review-{n}.json").write_text(json.dumps(answer.data, indent=2))
    blocking = [f for f in answer.data["findings"] if f["severity"] == "blocking"]
    e.run.event("reviewed", blocking=len(blocking), all=len(answer.data["findings"]))
    if blocking and state.review_round < e.cfg.review_rounds:
        state.review_round = n
        state.tasks += [fix_task(e, n, i, f) for i, f in enumerate(blocking, 1)]
        e.run.save()
        return True
    state.open_findings = [f"{f['title']} ({f['file']})" for f in blocking]
    state.reviewed = True
    e.run.save()
    return False


def fix_task(e: Engine, n: int, i: int, finding: dict[str, str]) -> Task:
    """A blocking finding becomes a normal task, with a test that shows the problem first."""
    ident, name = f"R{n}-{i:02d}", f"review_{n}_{i:02d}"
    # Put the new test beside an existing one, in the same language as the faulty file.
    known = [p for t in e.run.state.tasks for p in t.acceptance]
    suffix = PurePosixPath(finding["file"]).suffix
    beside = PurePosixPath(next((p for p in known if p.endswith(suffix)), known[0]))
    stem, _, rest = beside.name.partition(".")
    test = beside.with_name(f"{'test_' if stem.startswith('test_') else ''}{name}.{rest}")
    return Task(
        id=ident,
        title=finding["title"],
        description=f"A review found this problem in {finding['file']}: {finding['problem']}",
        files=[finding["file"]] if finding["file"] else [],
        acceptance=[str(test)],
        criteria=[finding["how_to_test"]],
        status=QUEUED,
    )
