"""The local model's log: what is measured, what is written, and what the totals say."""

import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import task

from agentic_harness import scout as scout_module
from agentic_harness import usage
from agentic_harness.config import parse
from agentic_harness.scout import NO_ANSWER, NoScout, OllamaScout

LOOK_UP = {"tool_calls": [{"function": {"name": "search", "arguments": {"text": "LIMIT"}}}]}
COUNTS = {"prompt_eval_count": 1000, "eval_count": 50, "load_duration": 2_000_000_000}


@pytest.fixture
def ollama():
    """A real HTTP server that answers with `reply(body)`: a dict, or seconds to be silent."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = server.reply(body)
            if isinstance(reply, float):
                time.sleep(reply)
                return
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def scout_at():
    def build(server, minutes=1.0):
        url = f"http://127.0.0.1:{server.server_address[1]}"
        cfg = parse(f'[ollama]\nurl = "{url}"\n[roles.scout]\ntimeout_minutes = {minutes}\n')
        return OllamaScout(cfg)

    return build


def look(command):
    return "./a.py:1:LIMIT = 5"


def log_of(run):
    return [json.loads(x) for x in (run.dir / "logs" / "scout.jsonl").read_text().splitlines()]


def use(**fields):
    return {**usage.BLANK, "role": "builder", "task": "a", "question": "Where?", **fields}


# -- measuring -------------------------------------------------------------------------------


def test_a_question_adds_up_all_its_calls(make, ollama, scout_at, capsys):
    replies = [{"message": LOOK_UP, **COUNTS}, {"message": {"content": "a.py:1"}, **COUNTS}]
    ollama.reply = lambda body: replies.pop(0)
    engine, _ = make(task("T07"), task("T07-1"))
    engine.scout = scout_at(ollama)
    assert engine.scout.answer("Where is LIMIT?", look) == "a.py:1"
    usage.note(engine, "builder", "T07-1-1-builder")
    (line,) = log_of(engine.run)
    assert line["at"] and line.pop("at") and line.pop("seconds") >= 0
    assert line == {
        "model": "qwen3.5:9b", "role": "builder", "task": "T07-1", "purpose": "question",
        "question": "Where is LIMIT?", "log_chars": 0, "answer": "a.py:1", "load_seconds": 4.0,
        "tokens_in": 2000, "tokens_out": 100, "calls": 2, "tools": {"search": 1},
        "outcome": "ok", "error": "", "waited": 0.0,
    }  # fmt: skip
    shown = capsys.readouterr().out
    assert "local model  builder T07-1  question  0s  2,000 in / 100 out  1 look-up  ok" in shown
    assert '"Where is LIMIT?"' in shown
    usage.note(engine, "builder", "T07-1-1-builder")  # nothing new, so nothing is written twice
    assert len(log_of(engine.run)) == 1


def test_a_log_summary_is_logged_too(make, ollama, scout_at, capsys):
    asked = []
    ollama.reply = lambda body: asked.append(body) or {"message": {"content": "a.py:3 failed"}}
    engine, _ = make(task("a"))
    engine.scout = scout_at(ollama)
    assert engine.scout.shorten("x" * 52_000) == "a.py:3 failed"
    assert asked[0]["think"] is False
    usage.note(engine, "builder", "a-1-builder")
    (line,) = log_of(engine.run)
    assert (line["purpose"], line["log_chars"], line["question"]) == ("summary", 52_000, "")
    assert line["answer"] == "a.py:3 failed" and line["task"] == "a"
    assert "log of 52,000 chars" in capsys.readouterr().out


def test_a_reply_without_token_counts(make, ollama, scout_at, capsys):
    ollama.reply = lambda body: {"message": {"content": "a.py:1"}, "eval_count": None}
    engine, _ = make(task("a"))
    engine.scout = scout_at(ollama)
    engine.scout.answer("Where?", look)
    usage.note(engine, "builder", "a-1-builder")
    (line,) = log_of(engine.run)
    assert line["tokens_in"] is None and line["tokens_out"] is None and line["outcome"] == "ok"
    assert "no token counts" in capsys.readouterr().out
    assert usage.totals(engine.run.dir)["all"]["uncounted"] == 1


def test_an_empty_answer_is_not_a_good_one(ollama, scout_at):
    ollama.reply = lambda body: {"message": {"content": " "}}
    scout = scout_at(ollama)
    assert scout.answer("Where?", look) == NO_ANSWER
    assert scout.take()["outcome"] == "empty"


def test_ollama_is_stopped_and_comes_back(ollama, scout_at):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{s.getsockname()[1]}/api/chat"
    scout = scout_at(ollama)
    url, scout.url = scout.url, closed
    with pytest.raises(OSError):
        scout.shorten("log")
    scout.url = url
    ollama.reply = lambda body: {"message": {"content": "a.py:3"}, **COUNTS}
    scout.shorten("log")
    use = scout.take()  # one summary, although it took two tries
    assert (use["outcome"], use["error"], use["calls"]) == ("ok", "", 1)

    scout.url = closed
    with pytest.raises(OSError):
        scout.answer("Where?", look)
    use = scout.take()
    assert use["outcome"] == "failed" and "refused" in use["error"] and use["question"] == "Where?"


def test_a_connection_that_hangs_means_that_ollama_is_stopped(ollama, scout_at, monkeypatch):
    """Under WSL a closed port on Windows hangs, which cost the whole 5 minutes of an answer."""
    limits = []

    def hang(address, timeout=None, *_, **__):
        limits.append(timeout)
        raise TimeoutError("timed out")

    scout = scout_at(ollama)
    monkeypatch.setattr(socket, "create_connection", hang)
    with pytest.raises(ConnectionError, match="not reachable"):
        scout.answer("Where?", look)
    assert limits == [5] and scout.take()["outcome"] == "failed"


def test_a_timeout_keeps_what_was_counted_before_it(ollama, scout_at):
    replies = [{"message": LOOK_UP, **COUNTS}, 1.0]
    ollama.reply = lambda body: replies.pop(0)
    scout = scout_at(ollama, minutes=0.005)
    with pytest.raises(TimeoutError):
        scout.answer("Where?", look)
    use = scout.take()
    assert use["outcome"] == "timed_out" and use["tokens_in"] == 1000 and use["seconds"] >= 0.3


def test_two_sessions_ask_at_the_same_time(make, ollama, scout_at):
    now, most = [], []

    def reply(body):
        now.append(1)
        most.append(len(now))
        time.sleep(0.3)
        now.pop()
        n = 1 if "alpha" in body["messages"][0]["content"] else 2
        return {"message": {"content": f"answer {n}"}, "prompt_eval_count": n, "eval_count": n}

    ollama.reply = reply
    engine, _ = make(task("T1"), task("T2"))
    engine.scout = scout_at(ollama)

    def session(question, name):
        engine.scout.answer(question, look)
        usage.note(engine, "builder", name)

    threads = [
        threading.Thread(target=session, args=a)
        for a in (("alpha?", "T1-1-builder"), ("beta?", "T2-1-builder"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    found = {(x["task"], x["question"], x["answer"], x["tokens_in"]) for x in log_of(engine.run)}
    assert found == {("T1", "alpha?", "answer 1", 1), ("T2", "beta?", "answer 2", 2)}
    assert max(most) == 1 and max(x["waited"] for x in log_of(engine.run)) >= 0.2


def test_a_question_does_not_wait_for_another_process_for_ever(ollama, scout_at, monkeypatch):
    monkeypatch.setitem(scout_module.PATIENCE, "question", 0.3)
    ollama.reply = lambda body: {"message": {"content": "a.py:1"}}
    scout = scout_at(ollama)
    hold = (
        "import fcntl,sys; f=open(sys.argv[1],'w'); fcntl.flock(f,2); print(1,flush=True); input()"
    )
    command = [sys.executable, "-c", hold, str(scout_module.LOCK)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
        assert other.stdout.readline() == b"1\n"
        with pytest.raises(TimeoutError, match="busy"):
            scout.answer("Where?", look)
        use = scout.take()
        assert (use["outcome"], use["calls"], use["seconds"]) == ("timed_out", 0, 0.0)
        assert use["waited"] >= 0.3
        other.kill()  # a killed process does not keep the model to itself
    assert scout.answer("Where?", look) == "a.py:1"


def test_no_local_model_leaves_no_line(make):
    engine, _ = make(task("a"))
    assert isinstance(engine.scout, NoScout)
    usage.note(engine, "builder", "a-1-builder")
    assert not (engine.run.dir / "logs" / "scout.jsonl").exists()


def test_the_name_of_a_session_gives_its_task(make):
    engine, _ = make(task("T07"), task("T07-1"))
    engine.scout = type("Scout", (), {"take": lambda self: use()})()
    for name in ("T07-1-builder", "T07-tests-2", "T07-1-1-builder", "T07-1-tests-1", "review-1"):
        usage.note(engine, "builder", name)
    assert [x["task"] for x in log_of(engine.run)] == ["T07", "T07", "T07-1", "T07-1", ""]


# -- writing ---------------------------------------------------------------------------------


def test_what_a_session_writes_cannot_control_the_terminal(make, capsys):
    engine, _ = make(task("a"))
    question = "Where\x1b]0;owned\x07 is\r\n[00:00:00] finished \u202e\x9b2J?" + "x" * 5000
    usage.record(engine.run, use(question=question, error="\x1b[2J", outcome="failed"))
    usage.show(engine.run.dir)
    shown = capsys.readouterr().out
    assert not [c for c in shown if not c.isprintable() and c != "\n"]
    live = shown.splitlines()[0]
    assert "Where ]0;owned is [00:00:00] finished" in live and len(live) < 250
    assert log_of(engine.run)[0]["question"] == question  # the log keeps all of it


def test_a_half_written_line_costs_only_itself(make):
    engine, _ = make(task("a"))
    log = engine.run.dir / "logs" / "scout.jsonl"
    usage.record(engine.run, use())
    with log.open("a") as f:
        f.write('{"question": "cut o')
    assert usage.totals(engine.run.dir)["uses"] == 1
    usage.record(engine.run, use())
    assert usage.totals(engine.run.dir)["uses"] == 2


def test_two_processes_write_whole_lines(make):
    engine, _ = make(task("a"))
    code = """
import sys; from pathlib import Path; from types import SimpleNamespace; from agentic_harness import usage
for n in range(40): usage.record(SimpleNamespace(dir=Path(sys.argv[1])), {"question": sys.argv[2] * 30_000})
"""  # noqa: E501
    some = [
        subprocess.Popen([sys.executable, "-c", code, str(engine.run.dir), x], stdout=-3)
        for x in "ab"
    ]
    assert [p.wait() for p in some] == [0, 0]
    questions = [x["question"] for x in log_of(engine.run)]
    assert sorted(questions) == ["a" * 30_000] * 40 + ["b" * 30_000] * 40


# -- totals ----------------------------------------------------------------------------------


def test_lines_of_version_0_1_still_count(make, capsys):
    engine, _ = make(task("a"))
    old = [("Where is A?", "a.py:1", 30), ("where is a", "a.py:1", 50), ("B?", NO_ANSWER, 40)]
    (engine.run.dir / "logs" / "scout.jsonl").write_text(
        "".join(json.dumps({"question": q, "answer": a, "s": s}) + "\n" for q, a, s in old)
    )
    t = usage.totals(engine.run.dir)
    assert t["all"] == {
        "count": 3, "failures": 0, "empty": 1, "tokens_in": 0, "tokens_out": 0, "uncounted": 3,
        "seconds": 120, "median": 40, "longest": 50,
    }  # fmt: skip
    assert t["busy_seconds"] == 120 and t["asked_again"] == 1
    assert t["repeated"] == [{"question": "Where is A?", "times": 2}]
    assert usage.show(engine.run.dir) == 0
    shown = capsys.readouterr().out
    assert "not recorded" in shown and "3 of these have no token counts" in shown


def test_totals_include_children_and_leave_out_the_time_a_person_took(make, capsys):
    engine, _ = make(task("a"), task("b"))
    folder = engine.run.dir

    def at(minute):
        return f"2026-12-27T12:{minute:02d}:00+0000"

    events = [(0, "ask"), (10, "paused"), (40, "recovered"), (45, "ask")]
    (folder / "events.jsonl").write_text(
        "".join(json.dumps({"at": at(m), "event": kind}) + "\n" for m, kind in events)
    )
    lines = {
        folder: [
            use(at=at(5), seconds=60, tokens_in=100, tokens_out=10),
            use(at=at(9), seconds=20, purpose="summary", question="", outcome="timed_out"),
        ],
        # Two children were asking at the same moment, while the parent logged nothing.
        folder / "children" / "a": [use(at=at(50), seconds=120, role="tester", tokens_in=5)],
        folder / "children" / "b": [use(at=at(49), seconds=120, task="b", tokens_in=7)],
    }
    for where, some in lines.items():
        (where / "logs").mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(x) + "\n" for x in some)
        (where / "logs" / "scout.jsonl").write_text(text)
    t = usage.totals(folder)
    assert t["uses"] == 4 and list(t["roles"]) == ["builder", "tester"]
    assert t["roles"]["builder"]["count"] == 3 and t["roles"]["builder"]["tokens_in"] == 107
    assert t["purposes"]["summary"]["failures"] == 1 and t["tasks"]["b"]["longest"] == 120
    assert t["all"]["seconds"] == 320 and t["busy_seconds"] == 60 + 20 + 180
    assert t["run_seconds"] == 20 * 60 and t["busy_share"] == pytest.approx(260 / 1200)
    assert [u["seconds"] for u in t["slowest"]] == [120, 120, 60]
    usage.show(folder)
    assert "4m 20s, 21.7% of the 20m 00s the run worked" in capsys.readouterr().out


def test_a_run_that_never_used_it_says_so(make, capsys):
    engine, _ = make(task("a"))
    t = usage.totals(engine.run.dir)
    assert t["uses"] == 0 and t["busy_share"] is None and t["slowest"] == []
    assert usage.show(engine.run.dir) == 0
    assert capsys.readouterr().out == "The local model was not used in this run.\n"
