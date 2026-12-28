"""The API: one function per route. Each gets the open transaction and the request."""

import json
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field

from . import rules
from .rules import Problem
from .store import note


@dataclass
class Request:
    db: object
    options: object
    account: object = None  # the row of whoever is signed in
    token: str = ""
    id: str = ""
    query: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)  # of the answer


def start_session(r: Request, account: int) -> None:
    token = secrets.token_urlsafe(32)
    r.db.execute("INSERT INTO sessions VALUES (?, ?)", (token, account))
    r.headers["Set-Cookie"] = f"session={token}; HttpOnly; SameSite=Lax; Path=/"


def signup(r: Request):
    email, password = rules.email(r.data), rules.password(r.data)
    if r.db.execute("SELECT 1 FROM accounts WHERE email = ?", (email,)).fetchone():
        raise Problem(409, "this email address already has an account")
    new = r.db.execute(
        "INSERT INTO accounts (email, password) VALUES (?, ?)", (email, rules.hashed(password))
    )
    start_session(r, new.lastrowid)
    return 201, {"email": email}


def signin(r: Request):
    email, password = rules.text(r.data, "email").strip().lower(), rules.text(r.data, "password")
    failed = r.db.execute("SELECT * FROM failures WHERE email = ?", (email,)).fetchone()
    count = failed["count"] if failed else 0
    if count >= 5:
        if time.time() < failed["until"]:
            raise Problem(429, "too many failed sign-ins, please wait")
        count = 0
    row = r.db.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
    if not rules.matches(password, row["password"] if row else "00:00") or not row:
        until = time.time() + r.options.lock_seconds
        r.db.execute("REPLACE INTO failures VALUES (?, ?, ?)", (email, count + 1, until))
        return 401, {"error": "wrong email or password"}  # returned, so that the count is kept
    r.db.execute("DELETE FROM failures WHERE email = ?", (email,))
    start_session(r, row["id"])
    return 200, {"email": email}


def signout(r: Request):
    r.db.execute("DELETE FROM sessions WHERE token = ?", (r.token,))
    r.headers["Set-Cookie"] = "session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
    return 204, None


def me(r: Request):
    return 200, {"email": r.account["email"]}


def check_password(r: Request, name: str) -> None:
    if not rules.matches(rules.text(r.data, name), r.account["password"]):
        raise Problem(403, "this is not your password")


def change_password(r: Request):
    new = rules.password(r.data, "new")
    check_password(r, "current")
    who = r.account["id"]
    r.db.execute("UPDATE accounts SET password = ? WHERE id = ?", (rules.hashed(new), who))
    r.db.execute("DELETE FROM sessions WHERE account = ? AND token != ?", (who, r.token))
    return 204, None


def delete_account(r: Request):
    check_password(r, "password")
    r.db.execute("DELETE FROM accounts WHERE id = ?", (r.account["id"],))
    return 204, None


# -- notes ---------------------------------------------------------------------------------------


def own(r: Request):
    row = r.db.execute(
        "SELECT * FROM notes WHERE CAST(id AS TEXT) = ? AND account = ?", (r.id, r.account["id"])
    ).fetchone()
    if not row:
        raise Problem(404, "there is no such note")
    return row


def room_for(r: Request, more: int) -> None:
    who = r.account["id"]
    have = r.db.execute("SELECT count(*) FROM notes WHERE account = ?", (who,)).fetchone()[0]
    if have + more > r.options.max_notes:
        raise Problem(409, f"an account can have {r.options.max_notes} notes")


def insert(r: Request, title: str, body: str, tags: list, created: str, updated: str) -> int:
    return r.db.execute(
        "INSERT INTO notes (account, title, body, tags, created, updated)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (r.account["id"], title, body, json.dumps(tags), created, updated),
    ).lastrowid


def create(r: Request):
    values = rules.title(r.data), rules.body(r.data), rules.tags(r.data)
    room_for(r, 1)
    at = rules.now()
    r.id = str(insert(r, *values, at, at))
    return 201, note(own(r))


def read(r: Request):
    return 200, note(own(r))


def change(r: Request):
    row = own(r)
    version = r.data.get("version")
    if type(version) is not int:
        raise Problem(400, "version must be a whole number")
    old = note(row)
    new = {**old, **{k: r.data[k] for k in ("title", "body", "tags") if k in r.data}}
    title, body, tags = rules.title(new), rules.body(new), rules.tags(new)
    if version != row["version"]:
        raise Problem(409, "this note was changed somewhere else", note=old)
    r.db.execute(
        "UPDATE notes SET title = ?, body = ?, tags = ?, version = version + 1, updated = ?"
        " WHERE id = ?",
        (title, body, json.dumps(tags), rules.now(), row["id"]),
    )
    return 200, note(own(r))


def delete(r: Request):
    r.db.execute("DELETE FROM notes WHERE id = ?", (own(r)["id"],))
    return 204, None


def everything(r: Request, order: str) -> list[dict]:
    rows = r.db.execute(
        f"SELECT * FROM notes WHERE account = ? ORDER BY {order}", (r.account["id"],)
    )
    return [note(row) for row in rows]


def find(r: Request):
    page = r.query.get("page", ["1"])[-1]
    if not page.isascii() or not page.isdigit() or not page.strip("0"):
        raise Problem(400, "page must be a whole number from 1 upwards")
    words = r.query.get("q", [""])[-1].casefold().split()
    wanted = {t.strip().lower() for t in r.query.get("tag", [])}

    def fits(n: dict) -> bool:
        places = [n["title"].casefold(), n["body"].casefold(), *(t.casefold() for t in n["tags"])]
        return wanted <= set(n["tags"]) and all(any(w in p for p in places) for w in words)

    found = [n for n in everything(r, "updated DESC, id DESC") if fits(n)]
    size = r.account["page_size"]
    pages = max(1, -(-len(found) // size))
    number = int(page) if len(page) < 10 else 10**9
    shown = found[(number - 1) * size : number * size]
    return 200, {"notes": shown, "total": len(found), "page": number, "pages": pages}


def tag_counts(r: Request):
    counts = Counter(t for n in everything(r, "id") for t in n["tags"])
    ordered = sorted(counts.items(), key=lambda c: (-c[1], c[0]))
    return 200, {"tags": [{"tag": tag, "count": n} for tag, n in ordered]}


def share(r: Request):
    row = own(r)
    link = row["link"] or secrets.token_urlsafe(24)
    r.db.execute("UPDATE notes SET link = ? WHERE id = ?", (link, row["id"]))
    return 200, {"url": f"/s/{link}"}


def unshare(r: Request):
    r.db.execute("UPDATE notes SET link = NULL WHERE id = ?", (own(r)["id"],))
    return 204, None


def export(r: Request):
    names = ("title", "body", "tags", "created", "updated")
    r.headers["Content-Disposition"] = 'attachment; filename="notes-export.json"'
    notes = [{k: n[k] for k in names} for n in everything(r, "id")]
    return 200, {"exported": rules.now(), "notes": notes}


def take_in(r: Request):
    notes = r.data.get("notes")
    if not isinstance(notes, list) or not all(isinstance(n, dict) for n in notes):
        raise Problem(400, "notes must be a list of notes")
    for n in notes:
        insert(r, rules.title(n), rules.body(n), rules.tags(n),
               rules.moment(n, "created"), rules.moment(n, "updated"))  # fmt: skip
    room_for(r, 0)
    return 201, {"imported": len(notes)}


def settings(r: Request):
    a = r.account
    return 200, {
        "page_size": a["page_size"], "theme": a["theme"], "show_email": bool(a["show_email"])
    }  # fmt: skip


def change_settings(r: Request):
    new = {**settings(r)[1], **rules.settings(r.data)}
    r.db.execute(
        "UPDATE accounts SET page_size = ?, theme = ?, show_email = ? WHERE id = ?",
        (new["page_size"], new["theme"], new["show_email"], r.account["id"]),
    )
    return 200, new


OPEN = {signup, signin}
ROUTES = {
    "/api/signup": {"POST": signup},
    "/api/signin": {"POST": signin},
    "/api/signout": {"POST": signout},
    "/api/me": {"GET": me},
    "/api/password": {"POST": change_password},
    "/api/account": {"DELETE": delete_account},
    "/api/notes": {"GET": find, "POST": create},
    "/api/notes/ID": {"GET": read, "PUT": change, "DELETE": delete},
    "/api/notes/ID/share": {"POST": share, "DELETE": unshare},
    "/api/tags": {"GET": tag_counts},
    "/api/export": {"GET": export},
    "/api/import": {"POST": take_in},
    "/api/settings": {"GET": settings, "PUT": change_settings},
}
NEEDS_BODY = {
    signup, signin, change_password, delete_account, create, change, take_in, change_settings
}  # fmt: skip
