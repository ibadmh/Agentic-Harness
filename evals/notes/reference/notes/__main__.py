"""python -m notes: the server."""

import argparse
import json
import re
import sys
import traceback
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import api
from .rules import Problem
from .store import Store, note

STATIC = Path(__file__).parent / "static"
TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}


class Handler(BaseHTTPRequestHandler):
    store: Store
    options: argparse.Namespace

    def __getattr__(self, name: str):
        if name.startswith("do_"):  # whatever the method is, `answer` decides about it
            return self.answer
        raise AttributeError(name)

    def answer(self) -> None:
        self.extra: dict[str, str] = {}
        try:
            status, body = self.route()
        except Problem as e:
            status, body = e.status, e.body
        except Exception:
            traceback.print_exc()
            status, body = 400, {"error": "this request makes no sense"}
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode()
            self.extra.setdefault("Content-Type", "application/json; charset=utf-8")
        self.send_response(status)
        for name, value in self.extra.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body or b"")))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body or b"")

    def route(self):
        url = urlsplit(self.path)
        path = url.path
        if match := re.fullmatch(r"(/api/notes/)([^/]+)(/share)?", path):
            methods = api.ROUTES[f"{match[1]}ID{match[3] or ''}"]
        elif path in api.ROUTES:
            methods = api.ROUTES[path]
        else:
            methods = {"GET": None}
            if not path.startswith(("/s/", "/static/")) and path not in {
                "/", "/settings", "/signin", "/signup", "/healthz"
            }:  # fmt: skip
                raise Problem(404, "there is nothing here")
        if self.command not in methods:
            raise Problem(405, f"{self.command} does not work here")
        origin = self.headers.get("Origin")
        foreign = urlsplit(origin or "").netloc.lower() != self.headers.get("Host", "").lower()
        if self.command != "GET" and origin is not None and foreign:
            raise Problem(403, "this request comes from another site")
        raw = self.read(5_000_000 if path == "/api/import" else 100_000)
        action = methods[self.command]
        if action is None:
            return self.page(path)
        with self.store.change() as db:
            account, token = self.signed_in(db)
            if not account and action not in api.OPEN:
                raise Problem(401, "please sign in")
            r = api.Request(db, self.options, account, token, match[2] if match else "",
                            parse_qs(url.query, keep_blank_values=True),
                            headers=self.extra)  # fmt: skip
            if match:
                api.own(r)
            if action in api.NEEDS_BODY:
                r.data = self.parse(raw)
            return action(r)

    def read(self, limit: int) -> bytes:
        length = self.headers.get("Content-Length") or "0"
        size = int(length) if re.fullmatch(r"[0-9]{1,12}", length) else limit + 1
        if size > limit:
            left = min(size, 50_000_000)
            while left > 0 and (part := self.rfile.read(min(left, 65536))):
                left -= len(part)  # an answer before the end would be lost on the way
            raise Problem(413, f"a body has at most {limit} bytes here")
        return self.rfile.read(size)

    def parse(self, raw: bytes) -> dict:
        try:
            data = json.loads(raw)
            json.dumps(data, ensure_ascii=False).encode()  # refuses half of a surrogate pair
        except (ValueError, RecursionError):
            raise Problem(400, "the body is not JSON") from None
        if not isinstance(data, dict):
            raise Problem(400, "the body is not a JSON object")
        return data

    def signed_in(self, db):
        try:
            token = SimpleCookie(self.headers.get("Cookie", "")).get("session")
        except CookieError:
            token = None
        value = token.value if token else ""
        found = db.execute(
            "SELECT accounts.* FROM sessions JOIN accounts ON accounts.id = account"
            " WHERE token = ?", (value,),
        ).fetchone()  # fmt: skip
        return found, value

    # -- pages -----------------------------------------------------------------------------------

    def page(self, path: str):
        if path == "/healthz":
            return 200, {"ok": True}
        if path.startswith("/s/"):
            return self.shared(path[3:])
        if path.startswith("/static/"):
            file = STATIC / path[8:]
            if "/" in path[8:] or file.suffix not in {".js", ".css"} or not file.is_file():
                raise Problem(404, "there is nothing here")
            self.extra["Content-Type"] = TYPES[file.suffix]
            return 200, file.read_bytes()
        self.extra["Content-Type"] = "text/html; charset=utf-8"
        self.extra["Cache-Control"] = "no-store"
        name = path[1:] or "notes"
        text = (STATIC / f"{name}.html").read_text(encoding="utf-8")
        if name in {"notes", "settings"}:
            with self.store.change() as db:
                account, _ = self.signed_in(db)
            if not account:
                self.extra["Location"] = "/signin"
                return 303, b""
            text = text.replace("<html", f'<html data-theme="{account["theme"]}"', 1)
        return 200, text.encode()

    def shared(self, token: str):
        with self.store.change() as db:
            row = db.execute(
                "SELECT notes.*, email, show_email FROM notes JOIN accounts"
                " ON accounts.id = account WHERE link = ?", (token,),
            ).fetchone()  # fmt: skip
        self.extra |= {
            "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store", "Content-Type": "text/html; charset=utf-8",
        }  # fmt: skip
        if not row:
            return 404, page("Not found", "<h1>Not found</h1><p>This link does not work.</p>")
        n = note(row)
        tags = "".join(f"<li>#{escape(t)}</li>" for t in n["tags"])
        by = f"<p>Shared by {escape(row['email'])}</p>" if row["show_email"] else ""
        return 200, page(
            n["title"],
            f"<h1>{escape(n['title'])}</h1><div class=body>\n{escape(n['body'])}</div>"
            f"<ul class=tags>{tags}</ul>{by}",
        )


def page(title: str, body: str) -> bytes:
    return (
        '<!doctype html><html lang=en><head><meta charset="utf-8">'
        '<meta name=viewport content="width=device-width, initial-scale=1">'
        f'<link rel=icon href="data:,"><link rel=stylesheet href="/static/style.css">'
        f"<title>{escape(title)}</title></head><body><main>{body}</main></body></html>"
    ).encode()


def main() -> None:
    parser = argparse.ArgumentParser(prog="notes")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="notes.db")
    parser.add_argument("--lock-seconds", type=float, default=900)
    parser.add_argument("--max-notes", type=int, default=1000)
    options = parser.parse_args()
    handler = type("Bound", (Handler,), {"store": Store(options.db), "options": options})
    server = ThreadingHTTPServer(("127.0.0.1", options.port), handler)
    print(f"notes: http://127.0.0.1:{options.port}", file=sys.stderr, flush=True)
    server.serve_forever()


main()
