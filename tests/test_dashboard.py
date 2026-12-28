"""The dashboard's server: what it reads, what it refuses, and what it never shows."""

import http.client
import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentic_harness import dashboard
from agentic_harness.state import Case, Run, RunState, Task
from agentic_harness.web import reading
from agentic_harness.web.summary import Runs

TOKEN = "sk-ant-oat01-" + "Ab3_-" * 8
SCRIPT = "<script>alert(1)</script>"


def said(text: str, tokens: int = 1000, **more: object) -> dict[str, object]:
    usage = {"input_tokens": 2, "cache_creation_input_tokens": 8,
             "cache_read_input_tokens": tokens - 10}  # fmt: skip
    message = {"id": f"m{tokens}", "model": "claude-sonnet-5-6", "usage": usage,
               "content": [{"type": "text", "text": text}]}  # fmt: skip
    return {"type": "assistant", "message": message, "parent_tool_use_id": None, **more}


def jsonl(path: Path, *lines: object, end: str = "\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + end)


def new_run(folder: Path, *tasks: Task, **state: object) -> Run:
    facts = {"source": "/s", "base": "b", "branch": "h", "status": "approved", **state}
    return Run.create(folder, RunState(id=folder.name, tasks=list(tasks), **facts), "design", "")  # type: ignore[arg-type]


@pytest.fixture
def run(tmp_path: Path) -> Run:
    task = Task(id="menu", title="Add the menu", description="d", status="running")
    return new_run(tmp_path / "runs" / "20270101-120000-shop", task, goal=f"A shop {SCRIPT}")


@pytest.fixture
def server(run: Run, tmp_path: Path) -> Iterator[dashboard.Server]:
    with dashboard.Server(tmp_path, 0) as s:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        yield s
        s.shutdown()


def ask(
    server: dashboard.Server, path: str, method: str = "GET", **headers: str
) -> tuple[int, bytes, http.client.HTTPMessage]:
    c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    c.request(method, path, headers={k.replace("_", "-"): v for k, v in headers.items()})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body, r.headers


# -- parts of a transcript -------------------------------------------------------------------


def texts(part: reading.Entry) -> list[str]:
    return [e["text"] for e in part["entries"]]


def test_a_half_written_line_waits_until_it_is_complete(tmp_path: Path) -> None:
    log = tmp_path / "a.json"
    jsonl(log, said("one"), said("two"), end='\n{"type": "assis')
    with log.open("rb") as f:
        first = reading.transcript(f)
        assert texts(first) == ["one", "two"]
        assert texts(reading.transcript(f, first["id"], after=first["end"])) == []
    jsonl(log, said("one"), said("two"), said("three"))
    with log.open("rb") as f:
        part = reading.transcript(f, first["id"], after=first["end"])
    assert texts(part) == ["three"] and part["end"] == log.stat().st_size


def test_a_large_transcript_is_read_from_its_end_and_backwards_without_gaps(tmp_path: Path) -> None:
    log = tmp_path / "a.json"
    jsonl(log, *(said(f"{i} " + "x" * 900) for i in range(1500)))
    with log.open("rb") as f:
        part = reading.transcript(f)
        assert part["size"] - part["start"] <= reading.PART
        found = texts(part)
        while part["start"]:
            part = reading.transcript(f, part["id"], before=part["start"])
            found = texts(part) + found
        assert [int(t.split()[0]) for t in found] == list(range(1500))
        found, at = [], 0
        while (part := reading.transcript(f, part["id"], after=at))["entries"]:
            found, at = found + texts(part), part["end"]
    assert len(found) == 1500


def test_a_line_longer_than_one_part_is_still_found(tmp_path: Path) -> None:
    log = tmp_path / "a.json"
    jsonl(log, said("before"), said("y" * (reading.PART * 5)), end='\n{"half')
    with log.open("rb") as f:
        part = reading.transcript(f)
        assert part["entries"][-1]["cut"] > reading.PART
        entry = part["entries"][-1]
        assert len(reading.whole_entry(f, entry["at"], 0)["text"]) == reading.PART * 5
        after = reading.transcript(f, part["id"], after=entry["at"])
        assert after["entries"][-1]["at"] == entry["at"]


def test_a_new_session_in_the_same_file_starts_the_console_again(tmp_path: Path) -> None:
    log = tmp_path / "a.json"
    jsonl(log, said("old " + "x" * 500), said("old"))
    with log.open("rb") as f:
        old = reading.transcript(f)
    jsonl(log, said("new " + "x" * 500), said("new"), said("newer"), said("newest"))
    with log.open("rb") as f:
        part = reading.transcript(f, old["id"], after=old["end"])
    assert part["fresh"] and texts(part)[-1] == "newest" and len(texts(part)) == 4
    log.write_text("")
    with log.open("rb") as f:
        assert reading.transcript(f, old["id"], after=old["end"])["fresh"]


def test_lines_that_make_no_sense_are_passed_over(tmp_path: Path) -> None:
    log = tmp_path / "a.json"
    odd = [None, 3, [], {}, {"type": "assistant"}, {"type": "assistant", "message": 5},
           {"type": "user", "message": {"content": [7, {"type": "tool_result", "content": 5}]}},
           {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": [1]}]}},
           {"type": "result", "modelUsage": [], "duration_ms": "x"},
           {"type": "system", "subtype": "compact_boundary"}, said("fine")]  # fmt: skip
    jsonl(log, *odd)
    with log.open("rb") as f:
        assert reading.transcript(f)["entries"][-1]["text"] == "fine"
        assert reading.vitals(f)["tokens"] == 1000


def test_the_context_is_that_of_the_main_session(tmp_path: Path) -> None:
    log = tmp_path / "a.json"
    helper = said("inner", 99_000, parent_tool_use_id="toolu_1")
    jsonl(log, said("a", 50_000), said("b", 61_000), helper)
    with log.open("rb") as f:
        assert reading.vitals(f)["tokens"] == 61_000
    shrunk = {"type": "system", "subtype": "compact_boundary",
              "compact_metadata": {"pre_tokens": 61_000, "post_tokens": 9_000}}  # fmt: skip
    jsonl(log, said("b", 61_000), shrunk)
    with log.open("rb") as f:
        assert reading.vitals(f)["tokens"] == 9_000
        assert reading.transcript(f)["entries"][-1]["before"] == 61_000


def test_the_packet_is_shown_by_section() -> None:
    packet = "Build it.\n\n<goal>\nA <b>shop</b>\n</goal>\n\n<task>\n{}\n</task>\n"
    names = [(s["name"], s["text"]) for s in reading.sections(packet)]
    assert names == [("instructions", "Build it."), ("goal", "A <b>shop</b>"), ("task", "{}")]


# -- secrets and paths -----------------------------------------------------------------------


def test_a_token_never_leaves_the_server(server: dashboard.Server, run: Run) -> None:
    result = {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "x" * 3995 + TOKEN + "y" * 9000}]}}  # fmt: skip
    jsonl(run.dir / "logs" / "menu-1-builder.json", said(TOKEN), result)
    # Placed so that the first part of the log begins inside the token.
    filler = "z" * (reading.PART - 20)
    (run.dir / "logs" / "menu-1-builder-lint.log").write_text(f"a\n{'b' * 99}{TOKEN}{filler}")
    (run.dir / "packets" / "menu-1-builder.md").write_text(f"Use {TOKEN}\n")
    run.state.note = f"failed with {TOKEN} and https://discord.com/api/webhooks/12/{TOKEN[13:]}"
    run.save()
    run.event("ask", role="builder", packet="menu-1-builder")
    q = f"run={run.dir.name}&name=menu-1-builder"
    size = (run.dir / "logs" / "menu-1-builder-lint.log").stat().st_size
    for path in (
        f"/api/run?{q}", f"/api/log?{q}", f"/api/entry?{q}&at=0&part=0", f"/api/packet?{q}",
        f"/api/text?{q}-lint.log", f"/api/text?{q}-lint.log&before={size - reading.PART + 5}",
    ):  # fmt: skip
        status, body, _ = ask(server, path)
        assert status == 200, path
        assert b"sk-ant" not in body and TOKEN[-12:].encode() not in body, path


@pytest.mark.parametrize("bad", ["..", "../..", ".", "%2e%2e", "/etc", "a%2Fb", "%00", ""])
def test_no_name_leads_out_of_the_runs_folder(
    server: dashboard.Server, run: Run, tmp_path: Path, bad: str
) -> None:
    (tmp_path / "credentials").write_text("secret")
    (run.dir / "logs" / "x.log").write_text("fine")
    r = run.dir.name
    for path in (
        f"/api/run?run={bad}", f"/api/text?run={bad}&name=credentials",
        f"/api/text?run={r}&name=../../../credentials", f"/api/text?run={r}&child={bad}x&name=x",
        f"/api/text?run={r}&name={bad}", f"/api/packet?run={r}&name={bad}",
        f"/api/log?run={r}&name={bad}", f"/api/shot?run={r}&task={bad}&name={bad}", f"/{bad}x",
    ):  # fmt: skip
        assert ask(server, path)[0] == 404, path
    assert ask(server, f"/api/text?run={r}&name=x.log")[0] == 200
    assert ask(server, f"/api/text?run={r}&name=config.toml")[0] == 404
    assert ask(server, f"/api/log?run={r}&name=x&after=no")[0] == 400


def test_links_and_pipes_are_not_followed(run: Run, tmp_path: Path) -> None:
    (tmp_path / "credentials").write_text("secret")
    logs = run.dir / "logs"
    (logs / "link.log").symlink_to(tmp_path / "credentials")
    (run.dir / "shots").symlink_to(tmp_path)
    (run.dir / "children").mkdir()
    (run.dir / "children" / "menu").symlink_to(tmp_path)
    os.mkfifo(logs / "pipe.log")
    for names in (("logs", "link.log"), ("logs", "pipe.log"), ("logs",), ("shots", "credentials"),
                  ("children", "menu", "credentials")):  # fmt: skip
        with pytest.raises(OSError):
            reading.open_file(run.dir, *names)
    assert reading.listing(run.dir, "shots") == {}
    summary = Runs(tmp_path).summary(run.dir.name)
    assert not summary["shots"] and "secret" not in json.dumps(summary)


def test_only_a_real_png_is_sent_as_a_picture(server: dashboard.Server, run: Run) -> None:
    folder = run.dir / "shots" / "menu"
    folder.mkdir(parents=True)
    (folder / "TC-01.png").write_bytes(dashboard.PNG + b"data")
    (folder / "TC-02.png").write_text(f"<html>{SCRIPT}</html>")
    q = f"/api/shot?run={run.dir.name}&task=menu&name=TC-0"
    status, body, headers = ask(server, q + "1.png")
    assert status == 200 and body.endswith(b"data") and headers["Content-Type"] == "image/png"
    assert ask(server, q + "2.png")[0] == 404


# -- who may ask -----------------------------------------------------------------------------


def test_only_this_page_on_this_machine_is_answered(server: dashboard.Server) -> None:
    port = server.server_port
    assert server.server_address[0] == "127.0.0.1"
    for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
        assert ask(server, "/", Host=host)[0] == 200
        assert ask(server, "/api/runs", Host=host, Origin=f"http://{host}")[0] == 200
    for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", f"127.0.0.1:{port + 1}", ""):
        assert ask(server, "/", Host=host)[0] == 403, host
    for origin in ("https://evil.example", "null", f"http://localhost:{port + 1}"):
        assert ask(server, "/api/runs", Origin=origin)[0] == 403
    for site in ("cross-site", "same-site"):
        assert ask(server, "/api/runs", Sec_Fetch_Site=site)[0] == 403
        assert ask(server, "/", Sec_Fetch_Site=site)[0] == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "HEAD", "OPTIONS", "TRACE", "X"])
def test_it_is_view_only(server: dashboard.Server, method: str) -> None:
    assert ask(server, "/api/runs", method)[0] == 405


def test_the_browser_may_run_only_the_pages_own_script(server: dashboard.Server) -> None:
    status, page, headers = ask(server, "/")
    allowed = headers["Content-Security-Policy"]
    assert status == 200 and "default-src 'none'" in allowed and "unsafe" not in allowed
    assert "require-trusted-types-for 'script'" in allowed
    text = page.decode()
    for way in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "://"):
        assert way not in text.replace("http://www.w3.org/2000/svg", ""), way
    assert text.count("<script>") == 1 and "style=" not in text


def test_script_tags_arrive_as_text(server: dashboard.Server, run: Run) -> None:
    jsonl(run.dir / "logs" / "menu-1-builder.json", said(SCRIPT))
    q = f"run={run.dir.name}&name=menu-1-builder"
    _, body, headers = ask(server, f"/api/log?{q}")
    assert json.loads(body)["entries"][0]["text"] == SCRIPT
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Content-Type-Options"] == "nosniff"


# -- what a run looks like -------------------------------------------------------------------


def test_no_runs_yet(tmp_path: Path) -> None:
    assert Runs(tmp_path).all() == []
    (tmp_path / "runs" / "broken").mkdir(parents=True)
    (tmp_path / "runs" / "broken" / "run.json").write_text('{"tasks": [3, {"id"')
    runs = Runs(tmp_path)
    assert runs.all()[0]["status"] == "unreadable"
    assert runs.summary("broken")["tasks"] == []


def test_a_quiet_run_is_answered_without_its_summary(server: dashboard.Server, run: Run) -> None:
    path = f"/api/run?run={run.dir.name}"
    first = json.loads(ask(server, path)[1])
    again = ask(server, f"{path}&have={first['version']}")[1]
    assert len(again) < 100 and "summary" not in json.loads(again)
    run.event("ask", role="builder", packet="menu-1-builder")
    jsonl(run.dir / "logs" / "menu-1-builder.json", said("hello", 5000))
    changed = json.loads(ask(server, f"{path}&have={first['version']}")[1])
    assert changed["summary"]["sessions"][0]["running"]
    assert changed["live"][0]["tokens"] == 5000 and changed["live"][0]["act"] == "hello"


def test_parent_and_children_are_one_run(run: Run, tmp_path: Path) -> None:
    kid = new_run(run.dir / "children" / "menu", parent=run.dir.name)
    kid.state.tasks = [Task(id="menu", title="Add the menu", description="d", status="running",
                            attempts=1, cases=[Case("TC-01"), Case("TC-02")])]  # fmt: skip
    kid.state.tasks[0].history = [{"attempt": 1, "role": "builder", "label": "menu-1-builder",
                                   "checks": ["accept0"], "report": "boom"}]  # fmt: skip
    kid.save()
    run.state.tasks[0].cases = kid.state.tasks[0].cases
    run.save()
    kid.event("ask", role="builder", packet="menu-1-builder")
    kid.event("session", role="builder", label="menu-1-builder", task="menu", cost_usd=0.5)
    (kid.dir / "logs" / "menu-1-builder-accept0.log").write_text("FAILED t.py::test_tc_02_late\n")
    (kid.dir / "logs" / "menu-1-builder-lint.log").write_text("ok")
    kid.event("ask", role="builder", packet="menu-2-builder")
    s = Runs(tmp_path).summary(run.dir.name)
    task = s["tasks"][0]
    assert task["child"] == "menu" and task["attempts"] == 1 and task["history"][0]["report"]
    assert [c["result"] for c in task["cases"]] == ["", "failed"]
    assert [(x["label"], x["running"]) for x in s["sessions"]] == [
        ("menu-1-builder", False), ("menu-2-builder", True)]  # fmt: skip
    assert {c["check"]: c["result"] for c in s["checks"]} == {"accept0": "failed", "lint": "passed"}
    assert s["doing"] == []
    kid.state.tasks[0].status = "done"
    kid.save()
    assert Runs(tmp_path).summary(run.dir.name)["tasks"][0]["status"] == "merging"
    run.state.status = "paused"
    run.save()
    assert not any(x["running"] for x in Runs(tmp_path).summary(run.dir.name)["sessions"])


def test_a_run_of_version_0_1_without_session_events(run: Run, tmp_path: Path) -> None:
    run.state.tasks = [Task(id="a", title="A", description="d", status="done", attempts=2)]
    run.save()
    old = json.loads((run.dir / "run.json").read_text())
    del old["findings"], old["cases"], old["plan_used"], old["tasks"][0]["history"]
    (run.dir / "run.json").write_text(json.dumps(old))
    for n in (1, 2):
        run.event("ask", role="builder", packet=f"a-{n}-builder")
        run.event("plan_usage", spend=1.0, five_hour="24%", seven_day="44%")
        (run.dir / "logs" / f"a-{n}-builder-lint.log").write_text("x")
    run.event("done", id="a", attempts=2, commit="abc")
    s = Runs(tmp_path).summary(run.dir.name)
    assert [x["attempt"] for x in s["sessions"]] == [1, 2]
    assert not any(x["running"] for x in s["sessions"])
    assert [c["result"] for c in s["checks"]] == ["", "passed"]  # nobody recorded the first
    assert s["run"]["plan"]["five_hour"] == 0.24 and s["run"]["budget_usd"] == 150


def test_between_sessions_it_says_which_check_runs(run: Run, tmp_path: Path) -> None:
    run.event("ask", role="builder", packet="menu-1-builder")
    run.event("session", role="builder", label="menu-1-builder", task="menu")
    (run.dir / "logs" / "menu-1-builder-lint.log").write_text("")
    s = Runs(tmp_path).summary(run.dir.name)
    assert s["doing"][0]["log"] == "menu-1-builder-lint.log" and s["doing"][0]["task"] == "menu"
    assert s["checks"][0]["result"] == "running"


def test_alerts_local_model_and_sites(run: Run, tmp_path: Path) -> None:
    (run.dir / "alerts").mkdir()
    (run.dir / "alerts" / "menu-1.json").write_text(json.dumps({"task": "menu", "title": "Menu"}))
    old = {"question": "Where?", "answer": "Here", "s": 4}
    (run.dir / "logs" / "scout.jsonl").write_text(json.dumps(old) + '\n{"quest')
    jsonl(run.dir / "logs" / "network.jsonl", {"host": "a.example", "allowed": True},
          {"host": "192.168.1.1", "allowed": False})  # fmt: skip
    s = Runs(tmp_path).summary(run.dir.name)
    assert s["alerts"][0]["task"] == "menu" and s["alerts"][0]["key"].endswith("menu-1.json")
    assert (s["local"]["uses"], s["local"]["seconds"]) == (1, 4)
    assert s["local"]["totals"]["all"]["count"] == 1
    assert s["web"][0] == {"host": "192.168.1.1", "count": 1, "refused": 1}


def test_numbers_that_a_browser_cannot_read_do_not_break_the_page(
    server: dashboard.Server, run: Run
) -> None:
    log = run.dir / "logs" / "menu-1-builder.json"
    log.write_text('{"type": "result", "duration_ms": NaN, "num_turns": 1e999, '
                   f'"total_cost_usd": 1{"0" * 400}, "timestamp": "0001-01-01"}}\n')  # fmt: skip
    run.event("plan_usage", five_hour="nan%", spend=float("inf"))
    q = f"run={run.dir.name}&name=menu-1-builder"
    for path in (f"/api/log?{q}", f"/api/run?{q}"):
        status, body, _ = ask(server, path)
        assert status == 200 and b"NaN" not in body and b"Infinity" not in body


def test_a_child_that_waits_for_another_turn_is_not_working(run: Run, tmp_path: Path) -> None:
    kid = new_run(run.dir / "children" / "menu", Task("menu", "Menu", "d", status="running"))
    kid.event("ask", role="builder", packet="menu-1-builder")
    run.state.tasks[0].status = "queued"
    run.save()
    s = Runs(tmp_path).summary(run.dir.name)
    assert not s["sessions"][0]["running"] and [d["child"] for d in s["doing"]] in ([], [""])


def test_a_port_in_use_is_said_plainly(server: dashboard.Server, tmp_path: Path) -> None:
    with pytest.raises(OSError, match="is in use"):
        dashboard.serve(tmp_path, server.server_port)
