"""Which tasks to start next. Plain functions, so that every rule is easy to test."""

from __future__ import annotations

import math
import re
from collections.abc import Collection
from pathlib import Path, PurePosixPath

from .state import DONE, QUEUED, Task


def pick(
    tasks: list[Task], running: Collection[str], workers: int, free_mb: float, need_mb: float
) -> list[Task]:
    """The tasks to start now, in plan order. `running` holds the ids being built or merged."""
    done = {t.id for t in tasks if t.status == DONE}
    busy = [t for t in tasks if t.id in running]
    picked: list[Task] = []
    for task in tasks:
        if task.status != QUEUED or task.id in running or not set(task.depends_on) <= done:
            continue
        beside = busy + picked
        # With nothing running, one task always starts. Otherwise a run could stand still.
        if beside and free_mb < need_mb * (len(picked) + 1):
            break
        # A solo task holds back the ones after it, or a long plan would keep it waiting.
        if len(beside) >= workers or any(t.solo for t in beside) or (task.solo and beside):
            break
        if not any(overlap(task, other) for other in beside):
            picked.append(task)
    return picked


def overlap(a: Task, b: Task) -> bool:
    """Whether two tasks list the same file, or a folder and a file inside it."""
    return any(
        x.is_relative_to(y) or y.is_relative_to(x) for x in _claims(a) for y in _claims(b)
    )  # fmt: skip


def _claims(task: Task) -> set[PurePosixPath]:
    paths = {PurePosixPath(p) for p in [*task.files, *task.acceptance]}
    # Migrations are numbered: two tasks that each add the next one would pick the same number.
    return {p.parent / "<numbered>" if re.match(r"[vV]?\d+_", p.name) else p for p in paths}


def free_memory_mb() -> float:
    """Memory that new processes can use. Where Linux does not say, it holds nothing back."""
    try:
        found = re.search(r"MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text())
    except OSError:
        found = None
    return int(found[1]) / 1024 if found else math.inf


def megabytes(memory: str) -> float:
    """Docker's way of writing an amount of memory, such as 512m or 2g."""
    found = re.fullmatch(r"([\d.]+)([bkmg]?)b?", memory.strip().lower())
    if not found:
        return 0.0
    return float(found[1]) * {"g": 1024, "m": 1, "k": 1 / 1024}.get(found[2], 1 / 1024**2)
