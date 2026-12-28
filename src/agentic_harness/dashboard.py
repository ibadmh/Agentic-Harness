"""A live, view-only page about runs, served to this machine only.

Everything it shows was written by a model, a website or a project's tests, so the page inserts it
as text, and the browser is told to run nothing but the page's own script. The page asks for what
is new since a byte offset. That needs no memory here, so either side can restart.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import re
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .web import reading
from .web.reading import Entry
from .web.summary import Runs

PNG = b"\x89PNG\r\n\x1a\n"
FILE_BYTES = 8 * 1024 * 1024  # the largest packet or screenshot that is sent


def policy(page: str) -> str:
    """Allow the page's own script and style by their hash, and nothing else."""

    def own(tag: str) -> str:
        text = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.S)
        digest = hashlib.sha256((text[1] if text else "").encode()).digest()
        return f"'sha256-{base64.b64encode(digest).decode()}'"

    return (
        f"default-src 'none'; script-src {own('script')}; style-src {own('style')}; "
        "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types 'none'"
    )


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, home: Path, port: int):
        super().__init__(("127.0.0.1", port), Handler)
        self.runs = Runs(home)
        page = resources.files(__package__).joinpath("web/index.html").read_text(encoding="utf-8")
        self.page, self.policy = page.encode(), policy(page)
        self.latest: dict[str, tuple[str, Entry]] = {}
        self.busy = threading.Lock()  # two open pages need a summary to be made only once

    @property
    def addresses(self) -> set[str]:
        return {f"{name}:{self.server_port}" for name in ("127.0.0.1", "localhost")}

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exception(), ConnectionError | TimeoutError):  # a closed tab
            super().handle_error(request, client_address)

    # -- what can be asked for ---------------------------------------------------------------

    def run(self, run: str, have: str = "") -> Entry:
        """The summary if it is not the one that the page has, and the running sessions."""
        if run not in {r["id"] for r in self.runs.all()}:
            raise FileNotFoundError(run)
        with self.busy:
            version = self.runs.version(run)
            if self.latest.get(run, ("",))[0] != version:
                self.latest[run] = (version, self.runs.summary(run))
            summary = self.latest[run][1]
        answer = {"version": version, "now": time.time()}
        if live := self.runs.live(run, summary["sessions"]):
            answer["live"] = live
        return answer if have == version else {**answer, "summary": summary}

    def answer(self, path: str, q: dict[str, str]) -> Any:
        """Raises OSError for what is not there, and ValueError for a question that is not one."""
        if path == "/api/runs":
            return self.runs.all()
        run, child, name = q.get("run", ""), q.get("child", ""), q.get("name", "")
        if path == "/api/run":
            return self.run(run, q.get("have", ""))
        folder, base = self.runs.folder, self.runs.base(run, child)
        after, before = (int(q[k]) if k in q else None for k in ("after", "before"))
        if path in {"/api/log", "/api/entry"}:
            with reading.open_file(folder, *base, "logs", f"{name}.json") as f:
                if path == "/api/entry":
                    return reading.whole_entry(f, int(q.get("at", "")), int(q.get("part", "")))
                return reading.transcript(f, q.get("id", ""), after, before)
        if path == "/api/text" and name.endswith((".log", ".log.err")):
            with reading.open_file(folder, *base, "logs", name) as f:
                return reading.text_part(f, before)
        if path == "/api/packet":
            with reading.open_file(folder, *base, "packets", f"{name}.md") as f:
                text = f.read(FILE_BYTES).decode("utf-8", "replace")
                return reading.sections(reading.redact(text))
        raise FileNotFoundError(path)

    def shot(self, q: dict[str, str]) -> bytes:
        base = self.runs.base(q.get("run", ""), q.get("child", ""))
        names = (*base, "shots", q.get("task", ""), q.get("name", ""))
        with reading.open_file(self.runs.folder, *names) as f:
            data = f.read(FILE_BYTES)
        if not data.startswith(PNG):
            raise FileNotFoundError("not a screenshot")
        return data


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    timeout = 60  # an idle connection

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if problem := self.refuse():
            self.close_connection = True
            self.reply(problem, "text/plain; charset=utf-8", f"{problem.phrase}\n".encode())
            return False
        return True

    def refuse(self) -> HTTPStatus | None:
        """Only this machine's own browser, on this page, may ask.

        A website can point its name at 127.0.0.1 and then read answers as its own. The Host
        header gives it away.
        """
        if self.command != "GET":
            return HTTPStatus.METHOD_NOT_ALLOWED
        ours = self.server.addresses
        if self.headers.get_all("Host", []) not in [[a] for a in ours]:
            return HTTPStatus.FORBIDDEN
        if any(o not in {f"http://{a}" for a in ours} for o in self.headers.get_all("Origin", [])):
            return HTTPStatus.FORBIDDEN
        # A link on another page may open this one, but no other page may load a part of it.
        site = self.headers.get("Sec-Fetch-Site", "none")
        if site not in {"none", "same-origin"} and urlsplit(self.path).path != "/":
            return HTTPStatus.FORBIDDEN
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            return HTTPStatus.BAD_REQUEST
        return None

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/":
                return self.reply(HTTPStatus.OK, "text/html; charset=utf-8", self.server.page)
            if url.path == "/api/shot":
                return self.reply(HTTPStatus.OK, "image/png", self.server.shot(query))
            data = json.dumps(self.server.answer(url.path, query), default=str)
        except ConnectionError:
            raise
        except OSError:
            return self.reply(HTTPStatus.NOT_FOUND, "application/json", b"{}")
        except ValueError:
            return self.reply(HTTPStatus.BAD_REQUEST, "application/json", b"{}")
        self.reply(HTTPStatus.OK, "application/json", reading.redact(data).encode())

    def reply(self, status: HTTPStatus, kind: str, body: bytes) -> None:
        self.send_response(status)
        for name, value in (
            ("Content-Type", kind),
            ("Content-Length", str(len(body))),
            ("Content-Security-Policy", self.server.policy),
            ("X-Content-Type-Options", "nosniff"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Cross-Origin-Opener-Policy", "same-origin"),
            ("Referrer-Policy", "no-referrer"),
            ("Cache-Control", "no-store"),
        ):
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def version_string(self) -> str:
        return "agentic-harness"

    def log_message(self, format: str, *args: Any) -> None:
        """Quiet: an open page asks every second or two."""


def serve(home: Path, port: int) -> int:
    """Serve until interrupted. Reads the run folders and changes nothing."""
    try:
        server = Server(home, port)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        raise OSError(f"port {port} is in use; choose another with --port") from None
    with server:
        print(
            f"Watching {home / 'runs'}\nOpen http://127.0.0.1:{server.server_port} (Ctrl+C stops)"
        )
        sys.stdout.flush()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print()
    return 0
