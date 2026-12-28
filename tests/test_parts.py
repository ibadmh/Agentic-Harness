import json
import os
import pty
import subprocess
import sys
import time

import pytest
from conftest import CONFIG, task

from agentic_harness.claude import (
    ClaudeCode,
    NeedsPerson,
    Outage,
    UsageLimit,
    plan_usage,
    read_answer,
)
from agentic_harness.config import ConfigError, parse
from agentic_harness.context import FAILURE_CHARS, shorten_log
from agentic_harness.gate import acceptance_commands
from agentic_harness.planning import PlanError, check_plan
from agentic_harness.sandbox import Output, tail
from agentic_harness.scout import OllamaScout, look_up
from agentic_harness.state import Run


def test_misspelled_setting_is_an_error():
    with pytest.raises(ConfigError, match="limits.retrys"):
        parse("[limits]\nretrys = 2\n")


def test_project_settings_win_over_the_machine():
    cfg = parse("[limits]\nretries = 1\n", '[limits]\nretries = 5\n[standby]\nfile = "/x"\n')
    assert cfg.retries == 1 and str(cfg.standby_file) == "/x"


def test_one_line_changes_a_role_model():
    cfg = parse('[roles.builder]\nmodel = "claude-haiku-5-5"\n')
    assert cfg.roles["builder"].model == "claude-haiku-5-5"
    assert cfg.roles["builder"].max_turns == parse("").roles["builder"].max_turns


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"files": ["../x.py"]}, "not a path inside"),
        ({"files": [".git/hooks/x"]}, "not a path inside"),
        ({"acceptance": ["notes.md"]}, "no test command"),
        ({"acceptance": []}, "no acceptance"),
        ({"depends_on": ["b"]}, "circle"),
    ],
)
def test_bad_plans_are_refused(change, message):
    a, b = task("a"), task("b", "a")
    for key, value in change.items():
        setattr(a, key, value)
    with pytest.raises(PlanError, match=message):
        check_plan([a, b], ["test_*.py"])


def result(**extra):
    return Output(0, "noise\n" + json.dumps({"type": "result", "subtype": "success", **extra}))


def test_answers_are_sorted_by_whose_fault_a_failure_is():
    ok = read_answer(result(structured_output={"summary": "s"}, total_cost_usd=0.5))
    assert ok.data == {"summary": "s"} and ok.cost_usd == 0.5
    assert read_answer(result(subtype="error_max_turns")).data is None
    with pytest.raises(UsageLimit):
        read_answer(result(is_error=True, result="You've hit your session limit"))
    with pytest.raises(NeedsPerson):
        read_answer(result(is_error=True, result="Invalid API key · Please run /login"))
    assert "memory" in read_answer(Output(137, "")).problem
    with pytest.raises(Outage):
        read_answer(Output(1, "connection reset"))


def test_an_answer_longer_than_the_end_of_the_log_is_read(tmp_path):
    """The first Axial plan was thrown away and made again, because its start was cut off."""
    windows = {"five_hour": {"utilization": 0.12, "resetsAt": 1798157400}}
    info = {"status": "allowed", "isUsingOverage": False, "unifiedWindows": windows}
    event = json.dumps({"type": "rate_limit_event", "rate_limit_info": info})
    line = json.dumps(
        {"type": "result", "subtype": "success", "structured_output": {"summary": "x" * 300_000}}
    )

    class LongAnswer:
        def agent(self, args, prompt, log, **_):
            log.write_text(event + "\n" + line + "\n")
            return Output(0, tail(log))

    role = parse("").roles["planner"]
    answer = ClaudeCode(LongAnswer()).ask(role, "", {}, tmp_path / "log", writable=False)
    assert answer.data and len(answer.data["summary"]) == 300_000
    assert answer.plan_used == {"five_hour": 0.12} and not answer.paid_credits


def test_plan_usage_is_read_from_the_stream():
    info = {"resetsAt": 1_700_000_000_000, "isUsingOverage": True, "utilization": 0.85}
    event = json.dumps({"type": "rate_limit_event", "rate_limit_info": info})
    usage = plan_usage(['{"type":"system"}\n', event + "\n", "not json\n"])
    assert usage["resetsAt"] == 1_700_000_000 and usage["isUsingOverage"] is True


def test_long_logs_keep_both_ends():
    text = shorten_log("FIRST " + "x" * 50_000 + " LAST")
    assert text.startswith("FIRST") and text.endswith("LAST")
    assert len(text) < FAILURE_CHARS + 100


def test_file_names_are_quoted_for_the_shell():
    t = task("a")
    t.acceptance = ["test_a b;rm.py"]
    assert acceptance_commands(parse(CONFIG), t)[0].endswith("'test_a b;rm.py'")


def test_scout_answers_with_what_it_found(monkeypatch):
    call = {"function": {"name": "search", "arguments": {"text": "LIMIT"}}}
    replies = [{"tool_calls": [call]}, {"content": " a.py:1 "}]
    seen = []

    def chat(self, messages, **_):
        seen.append(list(messages))
        return replies.pop(0)

    monkeypatch.setattr(OllamaScout, "_chat", chat)
    answer = OllamaScout(parse("")).answer("Where?", lambda command: "./a.py:1:LIMIT = 5")
    assert answer == "a.py:1" and "LIMIT = 5" in seen[-1][-1]["content"]


def test_scout_can_read_past_the_start_of_a_long_file():
    def look(command):
        return "\n".join(f"{n} x" for n in range(1, 401))

    first = look_up(look, "read_file", {"path": "a.py"})
    assert "start=151" in first and "\n151 x" not in first
    rest = look_up(look, "read_file", {"path": "a.py", "start": 301})
    assert rest.startswith("301 x") and rest.endswith("400 x")


def test_scout_that_repeats_itself_still_answers_the_question(monkeypatch):
    """The real model read one file eight times, until its question fell out of the context."""
    call = {"function": {"name": "read_file", "arguments": {"path": "a.py"}}}
    looks, last = [], []

    def chat(self, messages, **extra):
        last[:] = messages
        return {"tool_calls": [call]} if extra else {"content": "a.py:1"}

    monkeypatch.setattr(OllamaScout, "_chat", chat)
    assert OllamaScout(parse("")).answer("Where?", lambda c: looks.append(c) or "1 x") == "a.py:1"
    assert len(looks) == 1 and "Where?" in last[-1]["content"]


def test_state_survives_a_round_trip(make):
    engine, _ = make(task("a"), task("b", "a"))
    assert Run.load(engine.run.dir).state == engine.run.state


@pytest.mark.parametrize("keys", [[b"sk-abc\n"], [b"sk-a\r\n  bc", b"\n"], [b"sk-", b"abc", b"\n"]])
def test_pasted_token_survives_line_breaks(keys):
    code = "from agentic_harness.cli import read_hidden; print('<' + read_hidden('?') + '>')"
    main, side = pty.openpty()
    with subprocess.Popen([sys.executable, "-c", code], stdin=side, stdout=subprocess.PIPE) as p:
        assert p.stdout and p.stdout.read(1) == b"?"
        time.sleep(0.5)
        for part in keys:
            os.write(main, part)
            time.sleep(0.8)
        assert b"<sk-abc>" in p.stdout.read()
