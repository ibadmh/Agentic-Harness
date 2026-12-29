"""Hidden tests for the pages of `notes`, in a real browser. Without one they are "not run"."""

import contextlib
import os
import re

import pytest
from people import PASSWORD, Person

from checks import Server, says

SHIPPED = os.environ.get("PLAYWRIGHT_MCP_EXECUTABLE_PATH", "")


@pytest.fixture(scope="module")
def browser():
    api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")
    with api.sync_playwright() as p:
        found = None
        for options in ({}, {"executable_path": SHIPPED}, {"channel": "chrome"}):
            if found is None and options.get("executable_path", "x"):
                with contextlib.suppress(api.Error):
                    found = p.chromium.launch(**options)
        if found is None:
            pytest.skip("there is no browser that Playwright can start")
        yield found
        found.close()


@pytest.fixture(scope="module")
def server(browser, tmp_path_factory):
    s = Server("notes", tmp_path_factory.mktemp("web"), "--lock-seconds", "60")
    yield s
    s.stop()


@pytest.fixture
def ann(server):
    return Person(server)


@pytest.fixture
def visit(browser, server):
    """Open a page, signed in as someone. Errors and foreign requests are collected."""
    contexts = []

    def go(path="/", person=None, **options):
        context = browser.new_context(base_url=server.url, **options)
        contexts.append(context)
        context.set_default_timeout(5000)
        if person:
            cookie = {"name": "session", "value": person.cookie, "url": server.url}
            context.add_cookies([cookie])
        page = context.new_page()
        page.trouble = []
        page.on("pageerror", lambda e: page.trouble.append(str(e)))
        page.on("console", lambda m: page.trouble.append(m.text) if m.type == "error" else None)
        page.on("request", lambda r: None if r.url.startswith((server.url, "data:", "blob:"))
                else page.trouble.append(r.url))  # fmt: skip
        page.goto(path)
        return page

    yield go
    for context in contexts:
        context.close()


def expect(thing):
    from playwright.sync_api import expect as check

    return check(thing)


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def field(page, name):
    return page.get_by_label(name, exact=True)


def choose(page, theme):
    # A label around a select also holds the text of its options, so look for the name instead.
    page.get_by_role("combobox", name="Theme", exact=True).select_option(label=theme)


def saved(page):
    expect(page.get_by_role("status").filter(has_text="Saved")).to_be_visible()


def alert(page, text):
    expect(page.get_by_role("alert").filter(has_text=text)).to_be_visible()


@says("pages", "After success it opens `/`. A problem is shown as an alert, and what was typed stays.",
      "`/` and `/settings` send someone without a sign-in to `/signin`, with status 303.",
      "a button `Sign out`, which ends the session and opens `/signin`.")  # fmt: skip
def test_sign_up_out_and_in(visit, server):
    for path in ("/", "/settings"):
        answer = server.ask("GET", path)
        assert answer.status == 303 and answer.headers["Location"].endswith("/signin")
    page = visit("/")
    expect(page).to_have_url(server.url + "/signin")
    page.get_by_role("link", name="Create account", exact=True).click()
    expect(page).to_have_url(server.url + "/signup")
    field(page, "Email").fill("Web@Example.com")
    field(page, "Password").fill("short")
    button(page, "Create account").click()
    alert(page, re.compile("."))
    expect(field(page, "Email")).to_have_value(re.compile("web@example.com", re.IGNORECASE))
    field(page, "Password").fill(PASSWORD)
    button(page, "Create account").click()
    expect(page.get_by_role("heading", name="Notes", exact=True)).to_be_visible()
    expect(page).to_have_url(server.url + "/")
    expect(page.get_by_text("No notes found")).to_be_visible()
    button(page, "Sign out").click()
    expect(page).to_have_url(server.url + "/signin")
    page.goto("/")
    expect(page).to_have_url(server.url + "/signin")
    field(page, "Email").fill("web@example.com")
    field(page, "Password").fill(PASSWORD)
    button(page, "Sign in").click()
    expect(page.get_by_role("heading", name="Notes", exact=True)).to_be_visible()


@says("pages", "After a wrong password it shows the alert `Wrong email or password`. While the address "
      "is locked it shows the alert `Too many tries. Please wait.`")  # fmt: skip
def test_wrong_password(visit, ann, server):
    page = visit("/signin")
    field(page, "Email").fill(ann.email)
    field(page, "Password").fill("wrong password")
    button(page, "Sign in").click()
    alert(page, "Wrong email or password")
    expect(page).to_have_url(server.url + "/signin")
    for _ in range(4):
        ann.sign("in", "wrong password")
    field(page, "Password").fill(PASSWORD)
    button(page, "Sign in").click()
    alert(page, "Too many tries. Please wait.")


@says("pages", "`Save` stores the note, shows the status `Saved` and brings the list up to date, and "
      "the editor stays open.", "the fields `Title`, `Body` and `Tags`, where tags are separated by "
      "commas, and the button `Save`.", "No page writes an error to the browser's console in "
      "normal use.")  # fmt: skip
def test_write_change_and_delete(visit, ann):
    page = visit("/", ann)
    button(page, "New note").click()
    field(page, "Title").fill("Buy <b>bread</b>")
    field(page, "Body").fill("two\nlines")
    field(page, "Tags").fill("Shop, home")
    button(page, "Save").click()
    saved(page)
    expect(button(page, "Buy <b>bread</b>")).to_be_visible()
    expect(button(page, "#home")).to_be_visible()
    expect(field(page, "Title")).to_have_value("Buy <b>bread</b>")
    field(page, "Title").fill("Buy milk")
    button(page, "Save").click()
    expect(button(page, "Buy milk")).to_be_visible()
    expect(button(page, "Buy <b>bread</b>")).to_have_count(0)
    found = ann.find()
    assert found["total"] == 1, "saving twice must not make two notes"
    assert (found["notes"][0]["body"], found["notes"][0]["tags"]) == (
        "two\nlines",
        ["home", "shop"],
    )
    page.once("dialog", lambda d: d.dismiss())
    button(page, "Delete").click()
    page.wait_for_timeout(300)
    assert ann.find()["total"] == 1
    page.once("dialog", lambda d: d.accept())
    button(page, "Delete").click()
    expect(page.get_by_text("No notes found")).to_be_visible()
    expect(field(page, "Title")).to_be_hidden()
    assert ann.find()["total"] == 0 and page.trouble == []


@says("pages", "When the note was changed somewhere else since it was opened, `Save` changes nothing, "
      "shows the alert `This note was changed somewhere else`, and what was typed stays.")  # fmt: skip
def test_conflict_keeps_what_was_typed(visit, ann):
    note = ann.note("Shared list", body="old")
    page = visit("/", ann)
    button(page, "Shared list").click()
    expect(field(page, "Body")).to_have_value("old")
    ann.ask("PUT", f"/api/notes/{note['id']}", {"version": 1, "body": "from elsewhere"})
    field(page, "Body").fill("my long text")
    button(page, "Save").click()
    alert(page, "This note was changed somewhere else")
    expect(field(page, "Body")).to_have_value("my long text")
    assert ann.find()["notes"][0]["body"] == "from elsewhere"
    ann.note("Another")
    page.reload()
    button(page, "Another").click()
    field(page, "Title").fill(" ")
    button(page, "Save").click()
    alert(page, re.compile("."))
    assert sorted(ann.titles()) == ["Another", "Shared list"]


@says("pages", "Typing in `Search` shows the matching notes within one second, without a press of "
      "Enter.", "With a tag and a text in `Search`, both apply.")  # fmt: skip
def test_search_and_tags(visit, ann):
    for title, tags in (("Red apple", ["food"]), ("Red car", []), ("Green apple", ["food"])):
        ann.note(title, tags=tags)
    page = visit("/", ann)
    expect(button(page, "Red car")).to_be_visible()
    field(page, "Search").press_sequentially("red")
    expect(button(page, "Green apple")).to_have_count(0, timeout=2000)
    expect(button(page, "Red car")).to_be_visible()
    button(page, "#food").click()
    expect(button(page, "Red car")).to_have_count(0)
    expect(button(page, "Red apple")).to_be_visible()
    field(page, "Search").fill("")
    expect(button(page, "Green apple")).to_be_visible()
    expect(button(page, "Red car")).to_have_count(0)
    button(page, "Show all").click()
    expect(button(page, "Red car")).to_be_visible()
    field(page, "Search").fill("purple")
    expect(page.get_by_text("No notes found")).to_be_visible()
    assert page.trouble == []


@says("pages", "When there is more than one page, the page shows `Page 1 of 3` and the buttons "
      "`Previous` and `Next`, of which the one that leads nowhere is disabled. A new search starts "
      "at page 1.")  # fmt: skip
def test_pages_follow_the_setting(visit, ann):
    for i in range(11):
        ann.note(f"n{i:02}", body="odd" if i % 2 else "")
    page = visit("/settings", ann)
    expect(field(page, "Notes per page")).to_have_value("20")
    field(page, "Notes per page").fill("5")
    button(page, "Save settings").click()
    saved(page)
    page.get_by_role("link", name="Notes", exact=True).click()
    expect(page.get_by_text("Page 1 of 3")).to_be_visible()
    expect(button(page, "Previous")).to_be_disabled()
    button(page, "Next").click()
    expect(page.get_by_text("Page 2 of 3")).to_be_visible()
    button(page, "Next").click()
    expect(button(page, "n00")).to_be_visible()
    expect(button(page, "Next")).to_be_disabled()
    field(page, "Search").fill("n0")
    expect(page.get_by_text("Page 1 of 2")).to_be_visible()
    expect(button(page, "n09")).to_be_visible()


@says("pages", "`Share` shows a read-only field `Share link` with the full address, including "
      "`http://` and the host, and the button `Stop sharing` in place of `Share`.", "Opening a note "
      "that is shared shows both right away.", "The line breaks of the body stay visible.")  # fmt: skip
def test_share_in_the_browser(visit, ann, server):
    ann.note("Party", body="first\nsecond", tags=["fun"])
    page = visit("/", ann)
    button(page, "Party").click()
    button(page, "Share").click()
    expect(field(page, "Share link")).to_have_value(re.compile(re.escape(server.url) + "/s/."))
    link = field(page, "Share link").input_value()
    expect(button(page, "Share")).to_have_count(0)
    assert page.trouble == []
    guest = visit(link)
    expect(guest.get_by_text("Party").first).to_be_visible()
    assert "first\nsecond" in guest.locator("body").inner_text()
    page.reload()
    button(page, "Party").click()
    expect(field(page, "Share link")).to_have_value(link)
    button(page, "Stop sharing").click()
    expect(button(page, "Share")).to_be_visible()
    expect(field(page, "Share link")).to_be_hidden()
    assert guest.goto(link).status == 404


@says("pages", "as soon as the page is loaded, and after saving the settings without a reload.",
      "The dark theme has a dark background and light text.", "A problem, such as 4 for `Notes per "
      "page`, is shown as an alert of the page, and then nothing changes.")  # fmt: skip
def test_settings_page(visit, ann):
    page = visit("/settings", ann)
    root = page.locator("html")
    expect(root).to_have_attribute("data-theme", "system")
    choose(page, "Dark")
    field(page, "Show my email on shared notes").check()
    button(page, "Save settings").click()
    saved(page)
    expect(root).to_have_attribute("data-theme", "dark")
    page.get_by_role("link", name="Notes", exact=True).click()
    expect(page.get_by_role("heading", name="Notes", exact=True)).to_be_visible()
    expect(root).to_have_attribute("data-theme", "dark")
    paint = (
        "() => { const s = getComputedStyle(document.body); return [s.backgroundColor, s.color] }"
    )
    back, text = [sum(map(float, re.findall(r"[\d.]+", c)[:3])) for c in page.evaluate(paint)]
    assert back < 250 and text > 450, (back, text)
    page.goto("/settings")
    expect(field(page, "Show my email on shared notes")).to_be_checked()
    field(page, "Notes per page").fill("4")
    choose(page, "Light")
    button(page, "Save settings").click()
    alert(page, re.compile("."))
    want = {"page_size": 20, "theme": "dark", "show_email": True}
    assert ann.ask("GET", "/api/settings").data == want


@says("pages", "a link `Export notes` that downloads the export")
def test_export_link(visit, ann):
    ann.note("Mine")
    page = visit("/settings", ann)
    with page.expect_download() as download:
        page.get_by_role("link", name="Export notes", exact=True).click()
    assert download.value.suggested_filename == "notes-export.json"


@says("pages", "On a screen that is 375 pixels wide no page scrolls sideways, also with a title of 200 "
      "letters without a space.")  # fmt: skip
def test_phone(visit, ann):
    title = "W" * 200
    link = ann.share(ann.note(title, body="W" * 300, tags=["w" * 30, "x" * 30]))
    page = visit("/", ann, viewport={"width": 375, "height": 740})
    wide = "() => document.documentElement.scrollWidth"
    button(page, title).click()
    expect(field(page, "Share link")).to_be_visible()
    seen = {"/": page.evaluate(wide)}
    for path in ("/settings", link, "/signin", "/signup"):
        page.goto(path)
        seen[path] = page.evaluate(wide)
    assert max(seen.values()) <= 375, seen


@says("pages", "When a request is answered with 401, because the session was ended somewhere else, the "
      "page opens `/signin`.")  # fmt: skip
def test_session_ended_elsewhere(visit, ann, server):
    ann.note("Mine")
    page = visit("/", ann)
    expect(button(page, "Mine")).to_be_visible()
    button(page, "New note").click()
    field(page, "Title").fill("Too late")
    ann.ask("POST", "/api/signout")
    button(page, "Save").click()  # opening a note need not ask the server, but saving has to
    expect(page).to_have_url(server.url + "/signin")
