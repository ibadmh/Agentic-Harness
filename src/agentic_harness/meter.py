"""What a run has used: dollars from the transcripts, and the plan's limits from the stream.

The transcripts are written in a container, so they are read as untrusted files. On a build of 82
sessions they came within 3% of the total that Claude Code itself reported, and unlike that total
they also count a session that was cut off.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

# Dollars per million tokens: input, cache read, output. The first name found in the model's id
# counts. From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-27.
PRICES = (
    ("fable-5-2", 8.0, 0.2, 40.0),
    ("fable-5-1", 10.0, 0.25, 50.0),
    ("opus-5-6", 4.0, 0.2, 20.0),
    ("opus-5-5", 4.0, 0.2, 20.0),
    ("opus", 5.0, 0.5, 25.0),
    ("sonnet-5-6", 2.0, 0.1, 10.0),
    ("sonnet-5-5", 2.0, 0.1, 10.0),
    ("sonnet-5", 2.0, 0.2, 10.0),
    ("sonnet", 3.0, 0.3, 15.0),
    ("haiku-5", 0.1, 0.01, 0.5),  # five times as much for a prompt over 100,000 tokens
    ("haiku", 1.0, 0.1, 5.0),
    ("", 10.0, 1.0, 50.0),  # unknown: the dearest, so that a limit is met early and not late
)
WRITE_5M, WRITE_1H = 1.25, 2.0  # writing to the cache, as a multiple of the input price
TRANSCRIPT_BYTES = 500_000_000


def number(value: Any) -> float:
    """A positive number, or 0. What comes out of a container can hold anything."""
    return float(value) if isinstance(value, int | float) and 0 < value < 1e15 else 0.0


def table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def objects(lines: list[str], word: str) -> Iterator[dict[str, Any]]:
    for line in lines:
        if line.startswith("{") and word in line:
            with contextlib.suppress(ValueError, RecursionError):  # such as a line cut by a kill
                yield json.loads(line)


def price(model: str, usage: dict[str, Any]) -> float:
    """What one message cost, in dollars."""
    name, fresh, read, output = next(row for row in PRICES if row[0] in model)
    new, written, cached = prompt_tokens(usage)
    short = min(
        number(table(usage.get("cache_creation")).get("ephemeral_5m_input_tokens")), written
    )
    dollars = (
        (new + short * WRITE_5M + (written - short) * WRITE_1H) * fresh
        + cached * read
        + number(usage.get("output_tokens")) * output
    ) / 1e6
    return dollars * 5 if name == "haiku-5" and new + written + cached > 100_000 else dollars


def prompt_tokens(usage: dict[str, Any]) -> tuple[float, float, float]:
    """Tokens sent with one message: new, written to the cache, and read from it."""
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    new, written, cached = (number(usage.get(k)) for k in keys)
    return new, written, cached


def read_untrusted(path: Path, limit: int) -> str:
    """Read a file that a container made: never through a link, and never from a pipe."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        return f.read(limit).decode("utf-8", errors="replace")


class Meter:
    def __init__(self, sessions: Path, clock: Callable[[], float] = time.time):
        self.sessions, self.clock = sessions, clock
        self.windows: dict[str, tuple[float, float]] = {}  # name: when it resets, share used
        self.paid_credits = False
        self._files: dict[Path, tuple[int, dict[str, tuple[str, float]]]] = {}
        self._log, self._offset = Path(), 0

    def spend(self) -> dict[str, float]:
        """Dollars by model, for all sessions so far. Files that did not grow are not read again."""
        for path in self.sessions.rglob("*.jsonl"):
            with contextlib.suppress(OSError):
                size = path.lstat().st_size
                if self._files.get(path, (-1,))[0] != size:
                    text = read_untrusted(path, TRANSCRIPT_BYTES)
                    self._files[path] = (size, self._messages(text.split("\n")))
        messages: dict[str, tuple[str, float]] = {}
        for _, found in self._files.values():
            messages |= found  # by id: a resumed session can repeat a message
        total: dict[str, float] = {}
        for model, dollars in messages.values():
            total[model] = total.get(model, 0.0) + dollars
        return total

    def _messages(self, lines: list[str]) -> dict[str, tuple[str, float]]:
        found = {}
        for data in objects(lines, '"assistant"'):
            message = table(table(data).get("message"))
            if usage := table(message.get("usage")):
                model = str(message.get("model"))
                if model != "<synthetic>":  # Claude Code's own notes about errors
                    found[str(message.get("id"))] = (model, price(model, usage))
        return found

    def listen(self, log: Path) -> None:
        """Read what is new in a session's stream about the plan's limits."""
        if log != self._log:
            self._log, self._offset = log, 0
        lines = []
        with contextlib.suppress(FileNotFoundError), log.open("rb") as f:
            f.seek(self._offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break  # still being written
                self._offset += len(line)
                if b'"rate_limit_event"' in line:
                    lines.append(line.decode(errors="replace"))
        for data in objects(lines, '"rate_limit_event"'):
            info = table(data.get("rate_limit_info"))
            self.paid_credits = self.paid_credits or info.get("isUsingOverage") is True
            for name, window in table(info.get("unifiedWindows")).items():
                ends = number(table(window).get("resetsAt"))
                ends = ends / 1000 if ends > 1e11 else ends  # milliseconds in some versions
                new = (ends, number(table(window).get("utilization")))
                # Within one window the share only grows, so a lower one is older news.
                self.windows[name] = max(new, self.windows.get(name, (0.0, 0.0)))

    def used(self, name: str) -> float:
        """The share of a window that is used, from 0 to 1. A window that has ended is empty."""
        ends, share = self.windows.get(name, (0.0, 0.0))
        return share if ends + 30 > self.clock() else 0.0
