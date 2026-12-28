"""Reading a run's files while others write them, and never leaving the run's folder.

A transcript can be 50 MB, so it is read in parts by byte offset, the end first. An offset is
always the start of a line, and a last line that is still being written waits for its end.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

PART = 256 * 1024  # read at a time
LONGEST = 8 * 1024 * 1024  # a longer line is skipped
SHOWN = 6000  # characters of one message or result, before the reader asks for all of it

SECRETS = (
    re.compile(r"sk-ant-[\w-]+"),
    re.compile(r"(?<=/webhooks/)[^\s\"'\\<>]+"),
)
WORD_END = re.compile(rb"^[\w/-]+")

Entry = dict[str, Any]


def redact(text: str) -> str:
    for pattern in SECRETS:
        text = pattern.sub("[hidden]", text)
    return text


# -- finding files ---------------------------------------------------------------------------


def _open(folder: Path, names: tuple[str, ...]) -> int:
    """Go down one name at a time. Each has to be in the listing, and none may be a link.

    `read_untrusted` guards only the last part of a path, but a container can also swap a folder
    for a link. And a name that is only compared with a listing cannot lead out of it.
    """
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    for name in names:
        try:
            if name not in os.listdir(fd):
                raise FileNotFoundError(name)
            inner = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        finally:
            os.close(fd)
        fd = inner
    return fd


def open_file(folder: Path, *names: str) -> BinaryIO:
    fd = _open(folder, names)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise FileNotFoundError(names[-1])
    return os.fdopen(fd, "rb")


def listing(folder: Path, *names: str) -> dict[str, os.stat_result]:
    """Files and folders in a folder of the run, without links. Empty when there is none."""
    try:
        fd = _open(folder, names)
    except OSError:
        return {}
    try:
        found = {}
        for name in os.listdir(fd) if stat.S_ISDIR(os.fstat(fd).st_mode) else ():
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:  # gone since
                continue
            if not stat.S_ISLNK(info.st_mode):
                found[name] = info
        return dict(sorted(found.items()))
    finally:
        os.close(fd)


# -- parts of a file -------------------------------------------------------------------------


def size_of(f: BinaryIO) -> int:
    return os.fstat(f.fileno()).st_size


def lines_before(f: BinaryIO, end: int, part: int = PART) -> tuple[int, int, bytes]:
    """The whole lines that end at or before `end`, about one part of them: (start, end, bytes)."""
    start = max(0, end - part)
    f.seek(start)
    data = f.read(end - start)
    first = data.find(b"\n") + 1 if start else 0  # the line cut here belongs to the part before
    last = data.rfind(b"\n") + 1
    if first >= last:
        if start and part < LONGEST:
            return lines_before(f, end, part * 4)
        return start + first, start + first, b""
    return start + first, start + last, data[first:last]


def lines_after(f: BinaryIO, start: int, part: int = PART) -> tuple[int, bytes]:
    """The whole lines from `start`, about one part of them: (end, bytes)."""
    f.seek(start)
    data = f.read(part)
    last = data.rfind(b"\n") + 1
    if not last and len(data) == part:
        if part < LONGEST:
            return lines_after(f, start, part * 4)
        last = part  # what is left of this line will not parse, and is passed over
    return start + last, data[:last]


def identity(f: BinaryIO) -> str:
    """Changes when a new session writes over the file. Empty while it is still very short."""
    f.seek(0)
    head = f.read(400)
    return hashlib.sha256(head).hexdigest()[:12] if len(head) == 400 else ""


def text_part(f: BinaryIO, end: int | None = None, part: int = PART) -> Entry:
    """Plain text: the last part, or the one before `end`."""
    size = size_of(f)
    end = size if end is None else max(0, min(end, size))
    start = max(0, end - part)
    f.seek(start)
    data = f.read(end - start)
    if start:
        # Start at a line. A cut inside a token would hide its beginning from `redact`.
        cut = data.find(b"\n") + 1
        if cut and cut < len(data):
            start, data = start + cut, data[cut:]
        else:
            data = WORD_END.sub(b"", data)
    return {"start": start, "end": end, "size": size, "text": data.decode("utf-8", "replace")}


def sections(packet: str) -> list[Entry]:
    """A packet's parts, as context.packet writes them: instructions, then <name> blocks."""
    found: list[Entry] = []
    at = 0
    for m in re.finditer(r"^<([a-z_]+)>\n(.*?)\n</\1>$", packet, re.M | re.S):
        if before := packet[at : m.start()].strip():
            found.append({"name": "instructions" if not found else "text", "text": before})
        found.append({"name": m[1], "text": m[2]})
        at = m.end()
    if rest := packet[at:].strip():
        found.append({"name": "text" if found else "instructions", "text": rest})
    return found


# -- transcripts -----------------------------------------------------------------------------


def table(value: Any) -> Entry:
    return value if isinstance(value, dict) else {}


def items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def number(value: Any) -> float:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else 0


def when(text: Any) -> float:
    """Seconds since 1970, or 0. Safari cannot read the times in events.jsonl."""
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0


def _whole(digits: str) -> int | None:
    return int(digits) if len(digits) < 17 else None


def _finite(text: str) -> float | None:
    return x if math.isfinite(x := float(text)) else None


def parse(raw: bytes) -> Entry:
    """One JSON object, without tokens. Numbers that a browser cannot read become null."""
    text = redact(raw.decode("utf-8", "replace"))
    try:
        return table(json.loads(text, parse_constant=lambda _: None, parse_int=_whole,
                                parse_float=_finite))  # fmt: skip
    except (ValueError, RecursionError):
        return {}


def in_context(event: Entry) -> int:
    """Tokens in the main session's context when it wrote this. 0 when the event does not say."""
    if event.get("type") != "assistant" or event.get("parent_tool_use_id"):
        return 0
    usage = table(table(event.get("message")).get("usage"))
    names = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return int(sum(number(usage.get(name)) for name in names))


def _text(value: Any) -> str:
    """The text of a tool result: a string, or a list of parts."""
    if isinstance(value, str):
        return value
    parts = [table(p) for p in items(value)]
    return "\n".join(str(p.get("text") or f"[{p.get('type', 'something')}]") for p in parts)


def _short(text: str) -> Entry:
    """Both ends: the first lines say what it is, and the last ones how it ended."""
    if len(text) <= SHOWN:
        return {"text": text}
    head, tail = text[: SHOWN * 2 // 3], text[-SHOWN // 3 :]
    return {"text": head, "tail": tail, "cut": len(text) - len(head) - len(tail)}


def _input(value: Any) -> Entry:
    """A tool's input, with long values cut. The page asks for all of it when it is opened."""
    short = {str(k): v if isinstance(v, int | float | bool) else _text(v) or json.dumps(v)
             for k, v in table(value).items()}  # fmt: skip
    cut = any(isinstance(v, str) and len(v) > SHOWN for v in short.values())
    out = {k: v[:SHOWN] if isinstance(v, str) else v for k, v in short.items()}
    return {"input": out, **({"cut": True} if cut else {})}


def entries(at: int, event: Entry, whole: bool = False) -> Iterator[Entry]:
    """What the console shows of one event. Heartbeats and empty thoughts are left out."""
    kind, sub = event.get("type"), event.get("subtype")
    base: Entry = {"at": at, "time": when(event.get("timestamp") or event.get("written_at"))}
    if event.get("parent_tool_use_id"):
        base["inner"] = True  # a helper session inside this one
    if kind in {"assistant", "user"}:
        message = table(event.get("message"))
        content = message.get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else items(content)
        for i, part in enumerate(map(table, parts)):
            what, here = part.get("type"), {**base, "part": i}
            if tokens := in_context(event):
                here |= {"tokens": tokens, "message": message.get("id")}
            if what in {"text", "thinking"} and (text := str(part.get(what) or "").strip()):
                name = "say" if what == "text" and kind == "assistant" else what
                yield {**here, "kind": name, **({"text": text} if whole else _short(text))}
            elif what == "tool_use":
                name, given = str(part.get("name")), part.get("input")
                shown = {"input": given} if whole else _input(given)
                yield {**here, "kind": "tool", "name": name, "id": part.get("id"), **shown}
            elif what == "tool_result":
                text = _text(part.get("content"))
                yield {**here, "kind": "result", "id": part.get("tool_use_id"),
                       "error": part.get("is_error") is True,
                       **({"text": text} if whole else _short(text))}  # fmt: skip
    elif kind == "result":
        yield {**base, "kind": "end", "outcome": str(sub), "error": event.get("is_error") is True,
               "turns": event.get("num_turns"), "cost": event.get("total_cost_usd"),
               "seconds": number(event.get("duration_ms")) / 1000,
               "text": "" if sub == "success" else str(event.get("result") or "")[:SHOWN],
               "window": window_of(event)}  # fmt: skip
    elif sub == "compact_boundary":
        about = table(event.get("compact_metadata"))
        yield {**base, "kind": "compact", "before": about.get("pre_tokens"),
               "after": about.get("post_tokens"), "trigger": about.get("trigger")}  # fmt: skip
    elif sub == "init":
        yield {**base, "kind": "start", "model": event.get("model"),
               "tools": [str(t) for t in items(event.get("tools"))]}  # fmt: skip
    elif sub in {"api_retry", "permission_denied"}:
        text = event.get("message") or f"Claude did not answer, try {event.get('attempt')}"
        yield {**base, "kind": "notice", "text": str(text)[:SHOWN]}


def window_of(result: Entry) -> int:
    """The context window that a result line reports for the model that did most of the work."""
    used = [table(u) for u in table(result.get("modelUsage")).values()]
    most = max(used, key=lambda u: number(u.get("costUSD")), default={})
    return int(number(most.get("contextWindow")))


def transcript(
    f: BinaryIO, known: str = "", after: int | None = None, before: int | None = None
) -> Entry:
    """Part of a transcript for the console: the end, what follows `after`, or what is before."""
    size, ident = size_of(f), identity(f)
    fresh = after is None or after > size or bool(known and ident and known != ident)
    if before is not None and not (known and ident and known != ident):
        start, end, data = lines_before(f, max(0, min(before, size)))
        fresh = False
    elif fresh:
        start, end, data = lines_before(f, size)
    else:
        assert after is not None
        start = max(0, after)
        end, data = lines_after(f, start)
    found: list[Entry] = []
    at = start
    for raw in data.splitlines(keepends=True):
        found += entries(at, parse(raw))
        at += len(raw)
    return {"id": ident, "fresh": fresh, "size": size, "start": start, "end": end,
            "more": not fresh and before is None and bool(data) and end < size,
            "entries": found}  # fmt: skip


def whole_entry(f: BinaryIO, at: int, part: int) -> Entry:
    """One entry in full, for a reader who opened it."""
    _, data = lines_after(f, max(0, at))
    event = parse(data.partition(b"\n")[0])
    return next((e for e in entries(at, event, whole=True) if e.get("part") == part), {})


def _act(part: Any) -> str:
    """What a message does, in one line."""
    part = table(part)
    if part.get("type") == "text":
        return " ".join(str(part.get("text")).split())[:200]
    if part.get("type") != "tool_use":
        return ""
    given = table(part.get("input"))
    first = given.get("command") or given.get("file_path") or next(iter(given.values()), "")
    return f"{part.get('name')} {' '.join(str(first).split())}"[:200]


def vitals(f: BinaryIO) -> Entry:
    """How full the context is now and what the last message did, from the transcript's end."""
    end, size, model, ended, act = size_of(f), size_of(f), "", False, ""
    while size - end < LONGEST and end > 0:
        start, _, data = lines_before(f, end)
        for raw in reversed(data.splitlines()):
            if b'"assistant"' not in raw and b'"result"' not in raw and b"compact_b" not in raw:
                continue
            event = parse(raw)
            ended = ended or event.get("type") == "result"
            message = table(event.get("message"))
            model = model or str(message.get("model") or "")
            act = act or next(filter(None, map(_act, items(message.get("content")))), "")
            tokens = in_context(event)
            if event.get("subtype") == "compact_boundary":
                tokens = int(number(table(event.get("compact_metadata")).get("post_tokens")))
            if tokens:
                return {"tokens": tokens, "model": model, "ended": ended, "act": act}
        if start >= end:
            break
        end = start
    return {"tokens": 0, "model": model, "ended": ended, "act": act}
