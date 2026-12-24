"""The scout: a local model that reads so that the paid models read less.

Claude asks it things during a task, with the `scout` command, and the harness has it shorten long
logs. It has three read-only tools and a turn limit. Its answers are hints, never verdicts. If
Ollama is down or the model rambles, the work carries on without it.
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Protocol

from .config import Config
from .sandbox import Look


class Scout(Protocol):
    def shorten(self, log: str) -> str: ...
    def answer(self, question: str, look: Look) -> str: ...


class NoScout:
    def shorten(self, log: str) -> str:
        return ""

    def answer(self, question: str, look: Look) -> str:
        return "There is no scout. Search yourself."


ANSWER_SECONDS = 60  # a paid model is waiting, so stop looking around after this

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
        return (
            look(["grep", "-rnIiF", "-m", "8", *skip, "-e", text, "."])[:5000] or "no lines match"
        )
    if name == "read_file":
        # Numbered lines, because the answer has to say where things are.
        path = "./" + str(args.get("path", "")).removeprefix("./")
        return look(["cat", "-n", path])[:12_000] or "error: no such file"
    return f"error: unknown tool {name}"


def _tool(name: str, description: str, argument: str) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "required": [argument],
                "properties": {argument: {"type": "string"}},
            },
        },
    }


TOOLS = [
    _tool("list_files", "List tracked files whose path contains this text.", "contains"),
    _tool("search", "Find lines containing this exact text.", "text"),
    _tool("read_file", "Read the start of one file.", "path"),
]


class OllamaScout:
    def __init__(self, cfg: Config):
        self.role = cfg.roles["scout"]
        self.url = cfg.ollama_url + "/api/chat"
        self.num_ctx = cfg.ollama_num_ctx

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
        with urllib.request.urlopen(request, timeout=self.role.timeout_minutes * 60) as r:
            message = json.load(r)["message"]
        assert isinstance(message, dict)
        return message

    def answer(self, question: str, look: Look) -> str:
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
        for _ in range(self.role.max_turns):
            reply = self._chat(messages, tools=TOOLS)
            messages.append(reply)
            calls = reply.get("tool_calls") or []
            for call in calls:
                f = call["function"]
                result = look_up(look, f["name"], f.get("arguments") or {})
                messages.append({"role": "tool", "tool_name": f["name"], "content": result})
            if not calls or time.monotonic() > end:
                break
        if messages[-1].get("role") == "tool" or not messages[-1].get("content"):
            messages.append({"role": "user", "content": "Stop looking and answer now."})
            messages.append(self._chat(messages))
        return str(messages[-1]["content"]).strip()[:4000] or "The scout found no answer."

    def shorten(self, log: str) -> str:
        reply = self._chat(
            [
                {
                    "role": "user",
                    "content": "List each distinct failure in this log: the file and line, and the "
                    "error message copied exactly. At most 15 lines. Suggest no fixes.\n\n"
                    + log[-24_000:],
                }
            ]
        )
        return str(reply["content"]).strip()[:3000]


def make_scout(cfg: Config) -> Scout:
    return OllamaScout(cfg) if cfg.roles["scout"].provider == "ollama" else NoScout()
