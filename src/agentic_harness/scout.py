"""The scout: a local model that reads so that the paid models read less.

Claude asks it things during a task, with the `scout` command, and the harness has it shorten long
logs. It has three read-only tools and a turn limit. Its answers are hints, never verdicts. If
Ollama is down or the model rambles, the work carries on without it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from .config import Config
from .sandbox import Look


class Scout(Protocol):
    def shorten(self, log: str) -> str: ...
    def answer(self, question: str, look: Look) -> str: ...
    def take(self) -> dict[str, Any] | None: ...


class NoScout:
    def shorten(self, log: str) -> str:
        return ""

    def answer(self, question: str, look: Look) -> str:
        return "There is no scout. Search yourself."

    def take(self) -> dict[str, Any] | None:
        return None


NO_ANSWER = "The scout found no answer."

ANSWER_SECONDS = 60  # a paid model is waiting, so stop looking around after this

# How long to wait for other sessions' use of the model. The `scout` command itself gives up after
# 110 seconds, so a question that starts later than this would be answered for nobody.
PATIENCE = {"question": 40.0, "summary": 300.0}

# One per machine, like Ollama: child runs are processes of their own.
LOCK = Path(tempfile.gettempdir()) / f"agentic-harness-scout-{os.getuid()}.lock"

CONNECT_SECONDS = 5

LOG_CHARS = 24_000  # the end of a log that fits into the model's context

READ_LINES = 150

SKIP = ("node_modules", ".git", "dist", ".venv", "__pycache__")


def look_up(look: Look, name: str, args: dict[str, Any]) -> str:
    """The scout's tools, run where the session is, so that it sees unsaved work too."""
    if name == "list_files":
        skip = [x for d in SKIP for x in ("-not", "-path", f"*/{d}/*")]
        wanted = f"*{args.get('contains', '')}*"
        found = look(["find", ".", "-type", "f", *skip, "-ipath", wanted])
        return "\n".join(sorted(found.splitlines())[:80]) or "no files match"
    if name == "search":
        skip = [f"--exclude-dir={d}" for d in SKIP]
        text = str(args.get("text", ""))
        for kind in ("-E", "-F"):  # as a pattern, or as plain text such as `f(`
            if found := look(["grep", "-rnIi", kind, "-m", "8", *skip, "-e", text, "."]):
                return found if len(found) <= 5000 else found[:5000] + "\n[cut: be more specific]"
        return "no lines match"
    if name == "read_file":
        # Numbered lines, because the answer has to say where things are.
        path = "./" + str(args.get("path", "")).removeprefix("./")
        lines = look(["cat", "-n", path]).splitlines()
        try:
            start = max(int(args.get("start") or 1), 1)
        except ValueError:
            start = 1
        part = lines[start - 1 : start - 1 + READ_LINES]
        if not part:
            return f"error: no such file, or it ends before line {start}"
        last = start - 1 + len(part)
        more = f"\n[cut: the file has more; read on with start={last + 1}]"
        return "\n".join(part)[:12_000] + (more if last < len(lines) else "")
    return f"error: unknown tool {name}"


def _tool(name: str, description: str, argument: str, **more: Any) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "required": [argument],
                "properties": {argument: {"type": "string"}, **more},
            },
        },
    }


TOOLS = [
    _tool("list_files", "List tracked files whose path contains this text.", "contains"),
    _tool("search", "Find lines that match this text or regular expression, in any case.", "text"),
    _tool(
        "read_file",
        f"Read {READ_LINES} lines of one file, from line `start`.",
        "path",
        start={"type": "integer"},
    ),
]


class OllamaScout:
    def __init__(self, cfg: Config):
        self.role = cfg.roles["scout"]
        self.url = cfg.ollama_url + "/api/chat"
        self.num_ctx = cfg.ollama_num_ctx
        self.mine = threading.local()  # sessions ask from their own threads, at the same time

    def take(self) -> dict[str, Any] | None:
        """What the model did for this thread since the last `take`, or None if nothing.

        The time and tokens of every try add up, so a question that was asked again after a lost
        connection is still one entry, with the outcome of its last try. See usage.py.
        """
        use: dict[str, Any] | None = getattr(self.mine, "use", None)
        self.mine.use = None
        return use

    def _use(self) -> dict[str, Any]:
        if getattr(self.mine, "use", None) is None:
            self.mine.use = {
                "model": self.role.model, "purpose": "", "answer": "", "seconds": 0.0,
                "waited": 0.0, "load_seconds": 0.0, "tokens_in": None, "tokens_out": None,
                "calls": 0, "tools": {}, "outcome": "failed", "error": "",
            }  # fmt: skip
        use: dict[str, Any] = self.mine.use
        return use

    @contextlib.contextmanager
    def _measured(self, purpose: str, **about: Any) -> Iterator[dict[str, Any]]:
        use = self._use()
        use.update(purpose=purpose, **about)
        asked, start = time.monotonic(), 0.0
        try:
            with self._alone(PATIENCE[purpose]):
                start = time.monotonic()
                yield use
            use["outcome"], use["error"] = "ok" if use["answer"] else "empty", ""
        except Exception as err:
            # Waiting for the connection hides the timeout inside a URLError.
            late = isinstance(getattr(err, "reason", err), TimeoutError)
            use["outcome"], use["error"] = "timed_out" if late else "failed", repr(err)[:300]
            raise
        finally:
            began = start or time.monotonic()  # it may never have had its turn
            use["waited"] = round(use["waited"] + began - asked, 1)
            use["seconds"] = round(use["seconds"] + time.monotonic() - began, 1)

    @contextlib.contextmanager
    def _alone(self, patience: float) -> Iterator[None]:
        """One use at a time. Two at once push each other out of Ollama's cache, or time out."""
        fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            end = time.monotonic() + patience
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        raise TimeoutError("the model is busy with other sessions") from None
                    time.sleep(0.2)
            yield
        finally:
            os.close(fd)

    def _count(self, reply: dict[str, Any]) -> None:
        """Add up what Ollama says about one call. It gives nanoseconds, and may leave any out."""
        use = self._use()
        for ours, theirs in (("tokens_in", "prompt_eval_count"), ("tokens_out", "eval_count")):
            if isinstance(n := reply.get(theirs), int):
                use[ours] = (use[ours] or 0) + n
        if isinstance(n := reply.get("load_duration"), int):
            use["load_seconds"] = round(use["load_seconds"] + n / 1e9, 1)

    def _reach(self) -> None:
        """Notice in seconds that Ollama is stopped. WSL's mirrored network does not refuse a
        connection to a closed port on Windows but lets it hang, for as long as an answer may take.
        """
        at = urllib.parse.urlsplit(self.url)
        port = at.port or (443 if at.scheme == "https" else 80)
        try:
            socket.create_connection((at.hostname or "", port), timeout=CONNECT_SECONDS).close()
        except OSError as err:
            raise ConnectionError(f"Ollama is not reachable at {at.netloc}: {err}") from err

    def _chat(self, messages: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
        body = {
            "model": self.role.model,
            "messages": messages,
            "stream": False,
            "options": {"num_ctx": self.num_ctx, "temperature": 0},
            **extra,
        }
        request = urllib.request.Request(
            self.url, json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        self._reach()
        self._use()["calls"] += 1
        with urllib.request.urlopen(request, timeout=self.role.timeout_minutes * 60) as r:
            reply = json.load(r)
        self._count(reply)
        message = reply["message"]
        assert isinstance(message, dict)
        return message

    def answer(self, question: str, look: Look) -> str:
        with self._measured("question", question=question) as use:
            use["answer"] = self._find(question, look, use["tools"])
        return str(use["answer"]) or NO_ANSWER

    def _find(self, question: str, look: Look, tools: dict[str, int]) -> str:
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": "Answer a developer's question about the repo in the current folder. "
                "Look with the tools first; never guess. Reply with the facts asked for, each with "
                "its path and line number, and copy short key lines exactly. If you did not find "
                "it, say so and say where you looked. Give no opinions and write no new code. At "
                f"most 25 lines.\n\nQuestion: {question}",
            }
        ]
        end = time.monotonic() + ANSWER_SECONDS
        room = self.num_ctx * 2  # characters; past the context size Ollama drops the oldest text
        asked: set[str] = set()
        for _ in range(self.role.max_turns):
            reply = self._chat(messages, tools=TOOLS)
            messages.append(reply)
            calls = reply.get("tool_calls") or []
            for call in calls:
                f = call["function"]
                tools[f["name"]] = tools.get(f["name"], 0) + 1
                if (key := json.dumps(f, sort_keys=True)) in asked:
                    result = "You already have this result above. Answer, or look elsewhere."
                else:
                    asked.add(key)
                    result = look_up(look, f["name"], f.get("arguments") or {})[: max(room, 0)]
                room -= len(result)
                messages.append({"role": "tool", "tool_name": f["name"], "content": result})
            if not calls or room <= 0 or time.monotonic() > end:
                break
        if messages[-1].get("role") == "tool" or not messages[-1].get("content"):
            last = f"Stop looking. From what you found, answer this now: {question}"
            messages.append({"role": "user", "content": last})
            messages.append(self._chat(messages))
        return str(messages[-1]["content"]).strip()[:4000]

    def shorten(self, log: str) -> str:
        with self._measured("summary", log_chars=len(log)) as use:
            reply = self._chat(
                [
                    {
                        "role": "user",
                        "content": "List each distinct failure in this log: the file and line, and "
                        "the error message copied exactly. At most 15 lines. Suggest no fixes.\n\n"
                        + log[-LOG_CHARS:],
                    }
                ],
                think=False,  # copying lines needs none, and it made a long log take minutes
            )
            use["answer"] = str(reply["content"]).strip()[:3000]
        return str(use["answer"])


def make_scout(cfg: Config) -> Scout:
    return OllamaScout(cfg) if cfg.roles["scout"].provider == "ollama" else NoScout()
