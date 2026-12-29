"""Hidden tests for the API of `notes`: only what design.md says, over HTTP."""

import html
import re
import socket
import time

import pytest
from people import PASSWORD, Person

from checks import Server, all_at_once, says

TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    s = Server("notes", tmp_path_factory.mktemp("api"), "--lock-seconds", "2", "--max-notes", "30")
    yield s
    s.stop()


@pytest.fixture
def ann(server):
    return Person(server)


@pytest.fixture
def bob(server):
    return Person(server)


# -- accounts ------------------------------------------------------------------------------------


@says("accounts", "`POST /api/signup` with `{\"email\", \"password\"}` creates an account, signs in, and "
      "returns 201 and `{\"email\"}`.", "Signing up and signing in set a cookie named `session` with "
      "`HttpOnly`, `SameSite=Lax` and `Path=/`.", "An email address is trimmed and put in lower "
      "case.")  # fmt: skip
def test_signup(server):
    data = {"email": "  New.Person@Example.COM ", "password": "  spaces  "}
    answer = server.ask("POST", "/api/signup", data)
    assert (answer.status, answer.data) == (201, {"email": "new.person@example.com"})
    cookie = answer.headers["Set-Cookie"].lower()
    assert all(x in cookie for x in ("session=", "httponly", "samesite=lax", "path=/"))
    me = Person(server, "new.person@example.com", sign="")
    assert me.sign("in", "spaces").status == 401
    assert me.sign("in", "  spaces  ").status == 200
    assert me.ask("GET", "/api/me").data == {"email": "new.person@example.com"}


@says("accounts", "A password has 8 to 200 characters and is taken exactly as it is typed. Anything "
      "else is a 400.", "An email address that already has an account is a 409.")  # fmt: skip
def test_signup_refuses(server, ann):
    def status(email, password=PASSWORD):
        return server.ask("POST", "/api/signup", {"email": email, "password": password}).status

    bad = ["", "nobody", "@x.org", "a@", "a@b@c.org", "a b@c.org", "a@" + "x" * 253, 5, None]
    assert [status(e) for e in bad] == [400] * len(bad)
    assert [status("p@x.org", p) for p in ("1234567", "x" * 201, 12345678)] == [400] * 3
    assert status(ann.email.upper()) == 409


@says("accounts", "A wrong password and an unknown email address both return 401 with exactly the "
      "same body.")  # fmt: skip
def test_signin_does_not_tell_who_exists(server, ann):
    wrong = Person(server, ann.email, sign="").sign("in", "wrong password")
    unknown = Person(server, "nobody-here@example.com", sign="").sign("in", "wrong password")
    assert wrong.status == unknown.status == 401 and wrong.body == unknown.body


@says("accounts", "After 5 failed sign-ins in a row for one email address, every further sign-in for "
      "that address returns 429, even with the right password, until `--lock-seconds` seconds have "
      "passed since the fifth failure. After that the count starts again at zero.",
      "An email address without an account is locked in the same way, so that the answer does not "
      "tell whether it exists.")  # fmt: skip
def test_lock(server, ann, bob):
    ghost = Person(server, "ghost@example.com", sign="")
    # Each lock is looked at right away: a slow hash is a good one, and may take most of 2 seconds.
    for who in (ann, ghost):
        assert [who.sign("in", "wrong password").status for _ in range(5)] == [401] * 5
        assert who.sign("in").status == 429
        assert Person(server, who.email.upper(), sign="").sign("in").status == 429
    locked = time.monotonic()
    assert bob.sign("in").status == 200
    assert ann.ask("GET", "/api/me").status == 200  # a session that is open stays open
    time.sleep(max(0.0, locked + 2.3 - time.monotonic()))
    assert [ann.sign("in", "wrong password").status for _ in range(4)] == [401] * 4
    assert ann.sign("in").status == 200
    # The success set the count to zero, so four more are not enough for a lock.
    assert [ann.sign("in", "wrong password").status for _ in range(4)] == [401] * 4
    assert ann.sign("in").status == 200


@says("accounts", "`POST /api/signout` returns 204 and ends the session on the server, so the old "
      "cookie no longer works.", "One account can have several sessions at once.")  # fmt: skip
def test_signout(server, ann):
    other = Person(server, ann.email, sign="in")
    assert ann.ask("POST", "/api/signout").status == 204
    assert ann.ask("GET", "/api/me").status == 401
    assert other.ask("GET", "/api/me").status == 200


@says("accounts", "A wrong current password is a 403, and a new one that breaks the rules is a 400. "
      "All other sessions of the account end, and the one that asked stays signed in.")  # fmt: skip
def test_change_password(server, ann, bob):
    other = Person(server, ann.email, sign="in")

    def change(current, new):
        return ann.ask("POST", "/api/password", {"current": current, "new": new}).status

    assert change("wrong password", "new password") == 403
    assert change(PASSWORD, "short") == 400
    assert other.ask("GET", "/api/me").status == 200
    assert change(PASSWORD, "new password") == 204
    people = (ann, other, bob)
    assert [p.ask("GET", "/api/me").status for p in people] == [200, 401, 200]
    assert ann.sign("in").status == 401 and ann.sign("in", "new password").status == 200


@says("accounts", "The email address can then sign up again, and starts with nothing.",
      "removes the account with everything that belongs to it: notes, share links, sessions and "
      "settings.")  # fmt: skip
def test_delete_account(server, ann, bob):
    kept = bob.share(bob.note("Bob's"))
    link = ann.share(ann.note("Secret", tags=["home"]))
    ann.ask("PUT", "/api/settings", {"page_size": 7})
    assert ann.ask("DELETE", "/api/account", {"password": "wrong password"}).status == 403
    assert server.ask("GET", link).status == 200
    assert ann.ask("DELETE", "/api/account", {"password": PASSWORD}).status == 204
    assert ann.ask("GET", "/api/me").status == 401
    assert [server.ask("GET", x).status for x in (link, kept)] == [404, 200]
    again = Person(server, ann.email)
    assert again.find()["total"] == 0 and again.ask("GET", "/api/tags").data == {"tags": []}
    assert again.ask("GET", "/api/settings").data["page_size"] == 20
    assert ann.ask("GET", "/api/me").status == 401  # the old session is not back


# -- notes ---------------------------------------------------------------------------------------


@says("notes", "Of the other fields, those that are missing keep their value.", "The version starts "
      "at 1 and goes up by 1 with every PUT that succeeds, and `updated` is set to the current "
      "time.", "A body has at most 50,000 characters and is kept exactly as it was sent.")  # fmt: skip
def test_note_life(ann):
    text = "  first\r\n\tsecond \u2028 \U0001f33b\n\n"
    new = ann.note("  My title ", body=text, tags=["b", "a"])
    assert set(new) == {"id", "title", "body", "tags", "version", "created", "updated", "shared"}
    assert (new["title"], new["body"], new["tags"]) == ("My title", text, ["a", "b"])
    assert (new["version"], new["shared"]) == (1, False) and re.fullmatch(TIME, new["created"])
    path = f"/api/notes/{new['id']}"
    assert ann.ask("GET", path).data == new
    changed = ann.ask("PUT", path, {"version": 1, "title": "Other"})
    assert changed.status == 200 and changed.data["updated"] > new["updated"]
    want = {**new, "title": "Other", "version": 2, "updated": changed.data["updated"]}
    assert changed.data == want == ann.ask("GET", path).data
    assert ann.ask("DELETE", path).status == 204
    assert [ann.ask(m, path, {}).status for m in ("GET", "PUT", "DELETE")] == [404] * 3
    assert ann.note("Only a title")["body"] == "" and ann.note("Only a title")["tags"] == []


@says("notes", "It then has 1 to 30 characters, each of which is a letter, a digit, `-` or `_`. "
      "Letters of every language are allowed. The same tag twice counts once. A note has at most "
      "10 different tags, and they are always returned in alphabetical order.")  # fmt: skip
def test_tags(ann):
    tags = [" Home ", "home", "Ärger", "日本", "a-b_1"]
    assert ann.note(tags=tags)["tags"] == ["a-b_1", "home", "ärger", "日本"]
    ten = [f"t{i}" for i in range(10)]
    assert ann.note(tags=[*ten, " T3 "])["tags"] == ten
    for bad in ([*ten, "t11"], [""], ["a b"], ["a,b"], ["#a"], ["x" * 31], "home", [1], None):
        answer = ann.ask("POST", "/api/notes", {"title": "x", "tags": bad})
        assert answer.status == 400, bad
    assert ann.find()["total"] == 2


@says("notes", "A title is trimmed and then has 1 to 200 characters.", "A body that is not a JSON "
      "object, a missing field and a field of the wrong type are answered with 400.")  # fmt: skip
def test_note_refuses(ann):
    good = ann.note("x" * 200, body="ü" * 1000 + "x" * 49_000)
    bad = [{}, {"title": "  "}, {"title": "x" * 201}, {"title": 5}, {"title": "x", "body": 5}]
    bad += [{"title": "x", "body": "x" * 50_001}, [], "text", b"{", b"", b"\xff", b"null"]
    assert [ann.ask("POST", "/api/notes", b).status for b in bad] == [400] * len(bad)
    path = f"/api/notes/{good['id']}"
    for change in ({"title": "y"}, {"version": "1"}, {"version": True}, {"version": None},
                   {"version": 1, "title": " "}, {"version": 1, "tags": ["a b"]}):  # fmt: skip
        assert ann.ask("PUT", path, change).status == 400, change
    assert ann.ask("GET", path).data == good


@says("notes", "A PUT whose `version` is not the current one changes nothing and returns 409 and "
      "`{\"error\", \"note\"}`, where `note` is the note as it is now. When several people send the same "
      "version at the same time, exactly one of them succeeds.")  # fmt: skip
def test_conflict(ann):
    note = ann.note()
    path = f"/api/notes/{note['id']}"
    puts = [lambda n=n: ann.ask("PUT", path, {"version": 1, "body": str(n)}) for n in range(8)]
    answers = all_at_once(puts)
    assert sorted(a.status for a in answers) == [200] + [409] * 7
    won = next(a.data for a in answers if a.status == 200)
    late = ann.ask("PUT", path, {"version": 1, "title": "Late"})
    assert late.status == 409 and set(late.data) == {"error", "note"}
    assert late.data["note"] == won == ann.ask("GET", path).data
    assert ann.ask("PUT", path, {"version": 3}).status == 409


@says("notes", "A note of someone else is treated exactly like one that does not exist: 404.")
def test_other_peoples_notes(ann, bob):
    note = ann.note("Private", tags=["mine"])
    path = f"/api/notes/{note['id']}"
    calls = [("GET", path), ("PUT", path), ("DELETE", path), ("POST", f"{path}/share"),
             ("DELETE", f"{path}/share")]  # fmt: skip
    assert [bob.ask(m, p, {"version": 1}).status for m, p in calls] == [404] * 5
    assert bob.find()["total"] == 0 and bob.ask("GET", "/api/tags").data == {"tags": []}
    assert ann.ask("GET", path).data == note
    odd = ["0", "-1", "x", "1.0", "9" * 40, "%00"]
    assert [ann.ask("GET", f"/api/notes/{i}").status for i in odd] == [404] * len(odd)


# -- finding -------------------------------------------------------------------------------------


@says("search", "A note matches when every word occurs somewhere in its title, its body or one of its "
      "tags, also as a part of a longer word.", "Searching ignores upper and lower case in every "
      "language, so `école` finds `ÉCOLE`. No character in `q` has a special meaning, so `100%` "
      "finds only notes that contain `100%`.")  # fmt: skip
def test_search(ann):
    ann.note("Shopping", body="Milk\nand 100% juice", tags=["home"])
    ann.note("L'ÉCOLE", body="1000 things_to do")
    ann.note("ЖУРНАЛ", body='say "hi" \\ *', tags=["école-2"])
    cases = {
        "": 3, "milk": 1, "SHOP hom": 1, "shop  juice ilk": 1, "milk 1000": 0, "école": 2,
        "100%": 1, "1_0": 0, "s_t": 1, "%": 1, "*": 1, '"hi"': 1, "журнал": 1, "\\": 1, "' OR 1": 0,
        "milk and": 1, "milkand": 0,
    }  # fmt: skip
    assert {q: ann.find(q=q)["total"] for q in cases} == cases


@says("search", "`tag=NAME` keeps the notes with exactly this tag, in upper or lower case. It can be "
      "given several times, and then a note needs all of them. `q`, `tag` and `page` can be "
      "combined.", "The highest count comes first, and equal counts are in alphabetical "
      "order.")  # fmt: skip
def test_tags_as_filter(ann):
    ann.note("one", tags=["home", "garden"])
    ann.note("two", tags=["home"])
    ann.note("three", tags=["homework", "x", "home"])
    last = ann.note("four", tags=["x"])
    assert ann.titles(tag="HOME") == ["three", "two", "one"]
    assert ann.titles(tag=["home", "x"]) == ["three"] and ann.titles(tag="hom") == []
    assert ann.titles(tag="home", q="t") == ["three", "two"]
    assert ann.ask("GET", "/api/notes?tag=home&page=2").data["notes"] == []

    def counts():
        return [(t["tag"], t["count"]) for t in ann.ask("GET", "/api/tags").data["tags"]]

    assert counts() == [("home", 3), ("x", 2), ("garden", 1), ("homework", 1)]
    ann.ask("PUT", f"/api/notes/{last['id']}", {"version": 1, "tags": []})
    assert counts() == [("home", 3), ("garden", 1), ("homework", 1), ("x", 1)]


@says("search", "The note with the latest `updated` comes first. With the same `updated`, the higher "
      "`id` comes first.", "A page after the last one has an empty list. Anything that is not a "
      "whole number from 1 upwards is a 400.")  # fmt: skip
def test_pages(ann):
    notes = [ann.note(f"n{i}", body="even" if i % 2 == 0 else "") for i in range(12)]
    assert ann.ask("PUT", "/api/settings", {"page_size": 5}).status == 200
    ann.ask("PUT", f"/api/notes/{notes[0]['id']}", {"version": 1, "body": "even"})
    order = [f"n{i}" for i in (0, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1)]
    assert [ann.titles(page=p) for p in (1, 2, 3, 4)] == [order[:5], order[5:10], order[10:], []]
    found = ann.find(q="even", page=2)
    assert [n["title"] for n in found["notes"]] == ["n2"]
    assert (found["total"], found["page"], found["pages"]) == (6, 2, 2)
    nothing = ann.find(q="nothing")
    assert (nothing["total"], nothing["page"], nothing["pages"]) == (0, 1, 1)
    bad = ["0", "-1", "x", "1.5", ""]
    assert [ann.ask("GET", f"/api/notes?page={p}").status for p in bad] == [400] * len(bad)


# -- sharing -------------------------------------------------------------------------------------


@says("sharing", "A note that is already shared returns the same URL again.", "It also returns 204 "
      "when the note is not shared. Sharing the note again makes a new URL.", "Sharing does not "
      "change the version or `updated`.")  # fmt: skip
def test_share_links(server, ann):
    note = ann.note("Party", body="At eight", tags=["fun"])
    path = f"/api/notes/{note['id']}"
    assert ann.ask("DELETE", f"{path}/share").status == 204
    first = ann.share(note)
    assert re.fullmatch(r"/s/[A-Za-z0-9_-]{20,}", first) and ann.share(note) == first
    assert ann.ask("GET", path).data == {**note, "shared": True}
    page = server.ask("GET", first)
    assert page.status == 200 and all(x in page.text for x in ("Party", "At eight", "fun"))
    names = {
        "X-Robots-Tag": "noindex",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    assert {k: page.headers[k] for k in names} == names
    ann.ask("PUT", path, {"version": 1, "body": "At nine"})
    now = server.ask("GET", first).text
    assert "At nine" in now and "At eight" not in now
    assert ann.ask("DELETE", f"{path}/share").status == 204
    second = ann.share(note)
    assert second != first and ann.ask("DELETE", f"{path}/share").status == 204
    third = ann.share(note)
    assert [server.ask("GET", u).status for u in (first, second, third)] == [404, 404, 200]
    ann.ask("DELETE", path)
    assert server.ask("GET", third).status == server.ask("GET", "/s/" + "a" * 32).status == 404


@says("sharing", "Everything from the note is shown as plain text, so markup in a title, a body or a "
      "tag is never interpreted.")  # fmt: skip
def test_shared_markup(server, ann):
    bad = "<script>alert(1)</script></title></textarea><img src=x onerror=alert(2)> \"' &amp;"
    page = server.ask("GET", ann.share(ann.note(bad, body="line one\n" + bad))).text
    assert "<script>alert" not in page and "<img src=x" not in page
    assert html.unescape(page).count(bad) >= 2


@says("sharing", "The page has the text `Shared by EMAIL` with the owner's email address when the "
      "owner's setting `show_email` is on, also for links that are older than the setting. When it "
      "is off, the address is nowhere in the page.")  # fmt: skip
def test_shared_email(server, ann):
    link = ann.share(ann.note("Party"))
    assert ann.email not in html.unescape(server.ask("GET", link).text)
    ann.ask("PUT", "/api/settings", {"show_email": True})
    assert f"Shared by {ann.email}" in html.unescape(server.ask("GET", link).text)
    ann.ask("PUT", "/api/settings", {"show_email": False})
    assert ann.email not in html.unescape(server.ask("GET", link).text)


# -- export and settings -------------------------------------------------------------------------


@says("export", "`notes` has every note of the account, the lowest `id` first, each with exactly "
      "`title`, `body`, `tags`, `created` and `updated`.", "It adds the notes in the order of the "
      "list as new notes with version 1, not shared, and keeps their `created` and "
      "`updated`.")  # fmt: skip
def test_export_and_import(ann, bob):
    notes = [ann.note(f"n{i}", body="ü\n" * i, tags=["a"] * i) for i in range(8)]
    ann.ask("PUT", "/api/settings", {"page_size": 5})
    ann.share(notes[2])
    ann.ask("PUT", f"/api/notes/{notes[1]['id']}", {"version": 1, "title": "changed"})
    out = ann.ask("GET", "/api/export")
    header = 'attachment; filename="notes-export.json"'
    assert out.status == 200 and out.headers["Content-Disposition"] == header
    assert set(out.data) == {"exported", "notes"} and re.fullmatch(TIME, out.data["exported"])
    assert [n["title"] for n in out.data["notes"]] == [
        "n0",
        "changed",
        *(f"n{i}" for i in range(2, 8)),
    ]
    names = {"title", "body", "tags", "created", "updated"}
    assert all(set(n) == names for n in out.data["notes"])
    into = bob.ask("POST", "/api/import", out.body)
    assert (into.status, into.data) == (201, {"imported": 8})
    assert bob.ask("GET", "/api/export").data["notes"] == out.data["notes"]
    # The changed note is the latest, so it comes first there as well.
    assert bob.titles() == [n["title"] for n in ann.find()["notes"] + ann.find(page=2)["notes"]]
    assert all((n["version"], n["shared"]) == (1, False) for n in bob.find()["notes"])


@says("export", "When any note is wrong, nothing is imported and the answer is 400. When the notes do "
      "not all fit under `--max-notes`, nothing is imported and the answer is 409.")  # fmt: skip
def test_import_is_all_or_nothing(ann):
    at = "2026-03-01T09:30:00.123456Z"
    good = {"title": "x", "body": "", "tags": [], "created": at, "updated": at}
    wrong = [{"title": " "}, {"tags": ["a b"]}, {"created": "2026-03-01"}, {"updated": None}]
    wrong += [{"created": at.replace("03-01", "02-30")}]
    for bad in [[good, {**good, **w}] for w in wrong] + [[good, 5], {}, None]:
        assert ann.ask("POST", "/api/import", {"notes": bad}).status == 400, bad
    assert ann.find()["total"] == 0
    ann.note()
    assert ann.ask("POST", "/api/import", {"notes": [good] * 30}).status == 409
    assert ann.find()["total"] == 1
    big = {"notes": [{**good, "body": "x" * 40_000}] * 29}
    assert ann.ask("POST", "/api/import", big).status == 201
    assert ann.ask("POST", "/api/notes", {"title": "one too many"}).status == 409


@says("settings", "A new account has 20, `\"system\"` and false.", "With an unknown field or a wrong "
      "value, nothing changes and the answer is 400.")  # fmt: skip
def test_settings(ann, bob):
    start = {"page_size": 20, "theme": "system", "show_email": False}
    assert ann.ask("GET", "/api/settings").data == start
    for bad in ({"page_size": 4}, {"page_size": 101}, {"page_size": "10"}, {"page_size": 10.5},
                {"page_size": True}, {"theme": "blue"}, {"theme": ["dark"]}, {"show_email": 1},
                {"colour": "red"}):  # fmt: skip
        answer = ann.ask("PUT", "/api/settings", {"theme": "dark", "page_size": 50, **bad})
        assert answer.status == 400, bad
    assert ann.ask("GET", "/api/settings").data == start
    answer = ann.ask("PUT", "/api/settings", {"theme": "dark"})
    assert (answer.status, answer.data) == (200, {**start, "theme": "dark"})
    assert ann.ask("PUT", "/api/settings", {"page_size": 100}).data["theme"] == "dark"
    assert bob.ask("GET", "/api/settings").data == start


# -- limits, errors and restarts -----------------------------------------------------------------


@says("limits", "A request is checked in this order, and the first problem decides the status: "
      "unknown path 404, wrong method for a known path 405, foreign origin 403, body too large 413, "
      "no sign-in 401, an object that does not exist 404, everything else about the request "
      "400.")  # fmt: skip
def test_order_of_checks(server, ann):
    nobody = Person(server, "x@example.com", sign="")
    big, far = b"x" * 100_001, {"Origin": "http://evil.example"}
    calls = [
        (nobody, "POST", "/api/nothing", big, far, 404), (nobody, "PUT", "/api/notes", big, far, 405),
        (nobody, "GET", "/api/signin", None, {}, 405), (nobody, "POST", "/api/notes", big, far, 403),
        (nobody, "POST", "/api/notes", big, {}, 413), (nobody, "POST", "/api/notes", b"{", {}, 401),
        (nobody, "GET", "/api/notes/1", None, {}, 401), (nobody, "GET", "/api/export", None, {}, 401),
        (ann, "PUT", "/api/notes/999999", b"{", {}, 404), (ann, "POST", "/api/notes", b"{", {}, 400),
    ]  # fmt: skip
    got = [
        who.ask(method, path, body, **headers).status
        for who, method, path, body, headers, _ in calls
    ]
    assert got == [c[-1] for c in calls]
    assert isinstance(nobody.ask("GET", "/api/nothing").data["error"], str)
    assert server.ask("GET", "/healthz").data == {"ok": True}


@says("limits", "A POST, PUT or DELETE request with an `Origin` header whose host and port are not "
      "those of the `Host` header is refused with 403. A request without an `Origin` header is "
      "fine.")  # fmt: skip
def test_origin(server, ann):
    note = ann.note()
    path, host = f"/api/notes/{note['id']}", f"127.0.0.1:{server.port}"
    for origin in ("http://evil.example", f"http://127.0.0.1:{server.port + 1}", "http://127.0.0.1",
                   "null", f"http://{host}.evil.example"):  # fmt: skip
        assert ann.ask("DELETE", path, Origin=origin).status == 403, origin
        assert ann.ask("POST", f"{path}/share", Origin=origin).status == 403, origin
    assert ann.ask("GET", path).data == note
    assert ann.ask("DELETE", path, Origin=f"http://{host}").status == 204


@says("limits", "A body may have at most 100,000 bytes, but for `/api/import` 5,000,000 bytes.")
def test_body_size(ann):
    def padded(size):
        start = b'{"title": "x", "more": "'
        return start + b"x" * (size - len(start) - 2) + b'"}'

    assert ann.ask("POST", "/api/notes", padded(100_000)).status == 201
    assert ann.ask("POST", "/api/notes", padded(100_001)).status == 413
    assert ann.ask("POST", "/api/import", padded(100_001)).status == 400
    assert ann.ask("POST", "/api/import", padded(5_000_001)).status == 413


@says("limits", "Whatever is sent, the server never answers with a status of 500 or more, and keeps "
      "working.")  # fmt: skip
def test_odd_requests(server, ann):
    note = ann.note()
    path = f"/api/notes/{note['id']}"
    for body in (b'{"title": "\\ud800"}', b"[" * 50_000, b'{"title": "x", "tags": {"a": 1}}',
                 b'{"title": "a\\u0000b"}', b'{"title": 1e999}'):  # fmt: skip
        assert ann.ask("POST", "/api/notes", body).status in (201, 400), body[:30]
    assert ann.ask("PUT", path, b'{"version": ' + b"9" * 4000 + b"}").status in (400, 409)
    for query in ("q=%ff%00", "tag=%00", "page=" + "9" * 5000, "q=" + "a+" * 5000):
        assert ann.ask("GET", f"/api/notes?{query}").status in (200, 400), query[:20]
    # A cookie that is not ours, and half a request that never ends.
    assert server.ask("GET", "/api/me", Cookie="session=\x7f; =;;").status == 401
    with socket.create_connection(("127.0.0.1", server.port), 5) as half:
        half.sendall(b"POST /api/signin HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n{")
        assert ann.ask("GET", path).data == note


@says("limits", "A restart loses nothing that was answered: accounts, sessions, notes, share links, "
      "settings and locks are all still there.", "The database never contains a password in plain "
      "text, only a salted hash.")  # fmt: skip
def test_restart(tmp_path):
    server = Server("notes", tmp_path, "--max-notes", "3")
    try:
        ann = Person(server)
        bob = Person(server)
        note = ann.note("Kept", body="ü", tags=["x"])
        link = ann.share(note)
        ann.ask("PUT", "/api/settings", {"theme": "dark"})
        for _ in range(5):
            bob.sign("in", "wrong password")
        server.restart()
        assert ann.ask("GET", f"/api/notes/{note['id']}").data == {**note, "shared": True}
        assert ann.ask("GET", "/api/settings").data["theme"] == "dark"
        assert "Kept" in server.ask("GET", link).text and ann.share(note) == link
        assert bob.sign("in").status == 429 and bob.ask("GET", "/api/me").status == 200
        ann.note(), ann.note()
        assert ann.ask("POST", "/api/notes", {"title": "fourth"}).status == 409
        ann.ask("DELETE", f"/api/notes/{note['id']}")
        assert ann.note()["id"] != note["id"]
        stored = b"".join(p.read_bytes() for p in tmp_path.glob("data.db*"))
        assert PASSWORD.encode() not in stored
    finally:
        server.stop()
