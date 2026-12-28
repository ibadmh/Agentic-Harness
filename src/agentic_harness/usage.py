"""How much the local model was used, by whom and how well, from logs/scout.jsonl.

One line per question or log summary. Nothing here measures what the paid models saved by it, so
nothing here says that they saved anything.
"""

from __future__ import annotations

import fcntl
import json
import re
import statistics
import time
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .scout import NO_ANSWER
from .state import Run

if TYPE_CHECKING:
    from .engine import Engine

Entry = dict[str, Any]

# What a line holds. None means that nobody counted, which is not the same as zero. `waited` is the
# time before its turn, while other sessions used the model, and is not part of `seconds`.
BLANK: Entry = {
    "at": "", "model": "", "role": "", "task": "", "purpose": "question", "question": "",
    "log_chars": 0, "answer": "", "seconds": 0.0, "waited": 0.0, "load_seconds": None,
    "tokens_in": None, "tokens_out": None, "calls": None, "tools": {}, "outcome": "ok", "error": "",
}  # fmt: skip

STOPPED = {"planned", "paused", "finished"}  # after these events a run waits for a person


# -- writing ---------------------------------------------------------------------------------


def note(e: Engine, role: str, session: str) -> None:
    """Record what the scout just did on this thread, if anything.

    `session` is the name of the session that asked, such as `T07-1-builder` or `T07-tests-1`.
    """
    if use := e.scout.take():
        # `a-1-builder` is the first try of task a, even if there is a task a-1 too.
        ids = [t.id for t in e.run.state.tasks
               if re.match(re.escape(t.id) + r"-(\d+|tests)-", session)]  # fmt: skip
        record(e.run, {**use, "role": role, "task": max(ids, key=len, default="")})


def record(run: Run, entry: Entry) -> None:
    """Write one line to logs/scout.jsonl and one to the console. See BLANK for the fields."""
    entry = {**BLANK, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
    with (run.dir / "logs" / "scout.jsonl").open("ab+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # other sessions write here too; closing the file unlocks it
        torn = False
        if f.seek(0, 2):  # a power cut can leave half a line, which must not swallow this one
            f.seek(-1, 2)
            torn = f.read(1) != b"\n"
        f.write(b"\n" * torn + json.dumps(entry).encode() + b"\n")
        print(f"[{entry['at'][11:19]}] {console_line(entry)}", flush=True)


def console_line(u: Entry) -> str:
    n = sum(u["tools"].values())
    parts = ["local model", _who(u), u["purpose"], _span(u["seconds"]), _tokens(u)]
    if u["waited"] >= 1:
        parts.append(f"after waiting {_span(u['waited'])}")
    if u["purpose"] == "question":
        parts.append(f"{n} look-up{'' if n == 1 else 's'}")
    parts.append(u["outcome"].replace("_", " ") + (f" ({_short(u['error'])})" * bool(u["error"])))
    parts.append(_quoted(u) if u["purpose"] == "question" else f"log of {u['log_chars']:,} chars")
    return "  ".join(_clean(p) for p in parts if p)


# -- reading ---------------------------------------------------------------------------------


def totals(folder: Path) -> Entry:
    """Use of the local model in a run and its children. A run without any gives zeros.

    - `uses`: how many questions and summaries.
    - `all`: a group (below) of every use.
    - `roles`, `tasks`, `purposes`: a group for each role, task id and purpose (`question` or
      `summary`), busiest first. The key is "" where a line of version 0.1 does not say.
    - `busy_seconds`: when the model was answering, look-ups included. Uses at the same time in
      two children count once, so this can be less than `all.seconds`.
    - `run_seconds`: how long the run worked, without the time it waited for a person.
    - `busy_share`: the first divided by the second, 0 to 1, or None if that is not known.
    - `slowest`: the ten slowest questions, as entries with the fields of BLANK.
    - `asked_again`: how many questions had been asked before in this run, in the same words.
    - `repeated`: those questions, the most asked first: `question` and `times`. At most ten.

    A group has `count`, `failures` (failed or timed out), `empty` (no answer), `tokens_in`,
    `tokens_out`, `uncounted` (uses without token counts, which the sums leave out), `seconds`,
    `median` and `longest` (seconds of one use).

    Questions, errors and names are text from models: escape them before showing them.
    """
    uses = [u for f in (folder, *sorted(folder.glob("children/*"))) for u in _read(f)]
    questions = [u for u in uses if u["purpose"] == "question"]
    wording: dict[str, list[str]] = {}
    for u in questions:
        wording.setdefault(_same(u["question"]), []).append(u["question"])
    repeated = sorted((w for w in wording.values() if len(w) > 1), key=len, reverse=True)
    busy, worked = _busy_seconds(uses), _run_seconds(folder, uses)
    return {
        "uses": len(uses),
        "all": _group(uses),
        "roles": _groups(uses, "role"),
        "tasks": _groups(uses, "task"),
        "purposes": _groups(uses, "purpose"),
        "busy_seconds": round(busy, 1),
        "run_seconds": round(worked, 1),
        "busy_share": min(busy / worked, 1.0) if worked else None,
        "slowest": sorted(questions, key=lambda u: -u["seconds"])[:10],
        "asked_again": len(questions) - len(wording),
        "repeated": [{"question": w[0], "times": len(w)} for w in repeated[:10]],
    }


def show(folder: Path) -> int:
    """Print totals for a run. Returns the exit code."""
    t = totals(folder)
    if not t["uses"]:
        print("The local model was not used in this run.")
        return 0
    share = t["busy_share"]
    of_run = f", {share:.1%} of the {_span(t['run_seconds'])} the run worked" if share else ""
    print(f"The local model was used {t['uses']} time{'s' * (t['uses'] != 1)} and was busy for "
          f"{_span(t['busy_seconds'])}{of_run}.")  # fmt: skip
    if t["all"]["uncounted"]:
        print(f"{t['all']['uncounted']} of these have no token counts, so the sums leave them out.")
    heads = ("uses", "failed", "empty", "tokens in", "tokens out", "busy", "median", "longest")
    for title, groups in (
        ("role", t["roles"]), ("purpose", t["purposes"]), ("task", t["tasks"]),
    ):  # fmt: skip
        if title == "task" and set(groups) == {""}:
            continue
        print(f"\n{'By ' + title:<16}" + "".join(f"{h:>11}" for h in heads))
        for name, g in list(groups.items())[:15]:
            none = g["uncounted"] == g["count"]
            tokens = ["-" if none else f"{g[k]:,}" for k in ("tokens_in", "tokens_out")]
            cells = (g["count"], g["failures"], g["empty"], *tokens,
                     _span(g["seconds"]), _span(g["median"]), _span(g["longest"]))  # fmt: skip
            print(f"  {_clean(name) or 'not recorded':<14}" + "".join(f"{c:>11}" for c in cells))
        if len(groups) > 15:
            print(f"  and {len(groups) - 15} more")
    if t["slowest"]:
        print("\nSlowest questions")
    for u in t["slowest"]:
        parts = (f"{_span(u['seconds']):>8}", _who(u), u["outcome"].replace("_", " "), _quoted(u))
        print("  ".join(_clean(p) for p in parts if p))
    print(f"\nQuestions that had been asked before: {t['asked_again']}")
    for r in t["repeated"]:
        print(f"  {r['times']} times  {_quoted(r)}")
    return 0


def _lines(path: Path) -> Iterator[Entry]:
    """The whole lines of a log. One that was cut off, or is still being written, is left out."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry


def _read(folder: Path) -> Iterator[Entry]:
    for line in _lines(folder / "logs" / "scout.jsonl"):
        if "outcome" not in line:  # version 0.1 wrote only question, answer and s
            line["seconds"] = line.pop("s", 0)
            line["outcome"] = "empty" if line.get("answer") in {"", NO_ANSWER} else "ok"
        yield {**BLANK, **line}


def _group(uses: list[Entry]) -> Entry:
    seconds = [u["seconds"] for u in uses]
    return {
        "count": len(uses),
        "failures": sum(u["outcome"] in {"failed", "timed_out"} for u in uses),
        "empty": sum(u["outcome"] == "empty" for u in uses),
        "tokens_in": sum(u["tokens_in"] or 0 for u in uses),
        "tokens_out": sum(u["tokens_out"] or 0 for u in uses),
        "uncounted": sum(u["tokens_in"] is None and u["tokens_out"] is None for u in uses),
        "seconds": round(sum(seconds), 1),
        "median": round(statistics.median(seconds), 1) if seconds else 0.0,
        "longest": max(seconds, default=0.0),
    }


def _groups(uses: list[Entry], field: str) -> dict[str, Entry]:
    found: dict[str, list[Entry]] = {}
    for u in uses:
        found.setdefault(u[field], []).append(u)
    groups = {name: _group(some) for name, some in found.items()}
    return dict(sorted(groups.items(), key=lambda g: -g[1]["seconds"]))


def _busy_seconds(uses: list[Entry]) -> float:
    """Overlapping uses count once. An old line has no time, so it counts in full."""
    total, end = 0.0, 0.0
    timed = [(at - u["seconds"], at) for u in uses if (at := _when(u))]
    for start, stop in sorted(timed):
        total += max(stop - max(start, end), 0)
        end = max(end, stop)
    return total + sum(u["seconds"] for u in uses if not _when(u))


def _run_seconds(folder: Path, uses: Iterable[Entry]) -> float:
    events = [(_when(e), e.get("event")) for e in _lines(folder / "events.jsonl")]
    # A parent can be silent while its children work, so their uses count as signs of life.
    moments = sorted((m for m in [*events, *((_when(u), "") for u in uses)] if m[0]),
                     key=lambda m: m[0])  # fmt: skip
    pairs = zip(moments, moments[1:], strict=False)
    return sum(after - before for (before, kind), (after, _) in pairs if kind not in STOPPED)


def _when(line: Entry) -> float:
    """Seconds since 1970, or 0 if the line does not say."""
    try:
        return datetime.fromisoformat(line.get("at", "")).timestamp()
    except (TypeError, ValueError):
        return 0.0


# -- wording ---------------------------------------------------------------------------------


def _clean(text: str) -> str:
    """A session writes the questions, so control characters must not reach the terminal."""
    return "".join(c if c.isprintable() else " " for c in text)


def _short(text: str, limit: int = 80) -> str:
    text = " ".join(_clean(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _quoted(u: Entry) -> str:
    return f'"{_short(u["question"])}"'


def _same(question: str) -> str:
    return " ".join(question.lower().split()).rstrip("?. ")


def _who(u: Entry) -> str:
    return f"{u['role']} {u['task']}".strip()


def _tokens(u: Entry) -> str:
    if u["tokens_in"] is None and u["tokens_out"] is None:
        return "no token counts"
    return f"{u['tokens_in'] or 0:,} in / {u['tokens_out'] or 0:,} out"


def _span(seconds: float) -> str:
    s = round(seconds)
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m {s % 60:02d}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60:02d}m"
