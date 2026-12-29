"""python -m ledger: the service."""

import argparse
import json
import re
import sqlite3
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

from . import service
from .values import Wrong

ROUTES = [
    (r"/accounts", {"GET": service.get_accounts}),
    (r"/accounts/([^/]+)", {"GET": service.get_account, "PUT": service.put_account}),
    (r"/accounts/([^/]+)/entries", {"GET": service.get_entries}),
    (r"/accounts/([^/]+)/balance", {"GET": service.get_balance}),
    (r"/accounts/([^/]+)/statement", {"GET": service.get_statement}),
    (r"/accounts/([^/]+)/interest", {"GET": service.get_interest}),
    (r"/entries/([^/]+)/reverse", {"POST": service.reverse}),
    (r"/rates", {"PUT": service.put_rate}),
    (r"/imports", {"POST": service.post_import}),
    (r"/totals", {"GET": service.get_totals}),
]


class Handler(BaseHTTPRequestHandler):
    db: sqlite3.Connection
    lock = threading.Lock()

    def __getattr__(self, name: str):
        if name.startswith("do_"):
            return self.answer
        raise AttributeError(name)

    def answer(self) -> None:
        try:
            status, data = self.route()
        except Wrong as e:
            status, data = e.status, {"error": str(e), **e.more}
        except Exception:
            traceback.print_exc()
            status, data = 400, {"error": "this request makes no sense"}
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def route(self):
        url = urlsplit(self.path)
        length = self.headers.get("Content-Length") or "0"
        body = self.rfile.read(int(length)) if re.fullmatch(r"[0-9]{1,8}", length) else b""
        match, methods = next(
            ((m, methods) for p, methods in ROUTES if (m := re.fullmatch(p, url.path))), (None, {})
        )
        if not match:
            raise Wrong("there is nothing here", 404)
        action = methods.get(self.command)
        if not action:
            raise Wrong(f"{self.command} does not work here", 405)
        data: object = {}
        if action is service.post_import:
            data = body
        elif self.command != "GET":
            data = self.parse(body)
        query = dict(parse_qsl(url.query, keep_blank_values=True))
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                answer = action(self.db, unquote(match[1]) if match.groups() else "", query, data)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
        return answer

    def parse(self, body: bytes) -> dict:
        try:
            data = json.loads(body)
            json.dumps(data, ensure_ascii=False).encode()  # refuses half of a surrogate pair
        except (ValueError, RecursionError):
            raise Wrong("the body is not JSON") from None
        if not isinstance(data, dict):
            raise Wrong("the body is not a JSON object")
        return data


def main() -> None:
    parser = argparse.ArgumentParser(prog="ledger")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="ledger.db")
    options = parser.parse_args()
    db = sqlite3.connect(options.db, check_same_thread=False, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(service.TABLES)
    Handler.db = db
    server = ThreadingHTTPServer(("127.0.0.1", options.port), Handler)
    print(f"ledger: http://127.0.0.1:{options.port}", file=sys.stderr, flush=True)
    server.serve_forever()


main()
