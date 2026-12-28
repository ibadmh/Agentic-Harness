"""Accounts to test with: each test uses its own, so that all can share one server."""

import itertools
from http.cookies import SimpleCookie
from urllib.parse import urlencode

from checks import Reply, Server

PASSWORD = "correct horse"
numbers = itertools.count(1)


class Person:
    def __init__(self, server: Server, email: str = "", sign: str = "up"):
        self.server, self.cookie = server, ""
        self.email = email or f"person{next(numbers)}@example.com"
        if sign:
            answer = self.sign(sign)
            assert answer.status == (201 if sign == "up" else 200), answer.text

    def ask(self, method: str, path: str, body: object = None, **headers: str) -> Reply:
        if self.cookie:
            headers["Cookie"] = f"session={self.cookie}"
        answer = self.server.ask(method, path, body, **headers)
        assert answer.status < 500, (method, path, answer.status)
        return answer

    def sign(self, way: str, password: str = PASSWORD) -> Reply:
        data = {"email": self.email, "password": password}
        answer = self.server.ask("POST", f"/api/sign{way}", data)
        if answer.status < 300:
            self.cookie = SimpleCookie(answer.headers["Set-Cookie"])["session"].value
        return answer

    def note(self, title: str = "A note", **fields: object) -> dict:
        answer = self.ask("POST", "/api/notes", {"title": title, **fields})
        assert answer.status == 201, answer.text
        return answer.data

    def find(self, **query: object) -> dict:
        answer = self.ask("GET", "/api/notes?" + urlencode(query, doseq=True))
        assert answer.status == 200, answer.text
        return answer.data

    def titles(self, **query: object) -> list[str]:
        return [n["title"] for n in self.find(**query)["notes"]]

    def share(self, note: dict) -> str:
        answer = self.ask("POST", f"/api/notes/{note['id']}/share")
        assert answer.status == 200, answer.text
        return answer.data["url"]
