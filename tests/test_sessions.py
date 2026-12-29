"""What sessions cost, what is recorded about them, and stopping at the plan's usage limits."""

import json
import subprocess
import sys
import time
from functools import partial
from pathlib import Path

import pytest
from conftest import CONFIG, task, write

from agentic_harness import sessions
from agentic_harness.claude import (
    Answer,
    ClaudeCode,
    NeedsPerson,
    Outage,
    Session,
    UsageLimit,
    measure,
)
from agentic_harness.config import ConfigError, parse
from agentic_harness.context import FAILURE_CHARS, task_packet
from agentic_harness.sandbox import Output
from agentic_harness.sessions import Paused, ask, describe_failure

SONNET = "claude-sonnet-5-6"
HOUR = 3600


def said(ident, model=SONNET, parent=None, **usage):
    message = {"id": ident, "model": model, "usage": usage, "content": []}
    return json.dumps({"type": "assistant", "message": message, "parent_tool_use_id": parent})


def limits(share, resets_at=0.0, **info):
    window = {"utilization": share, **({"resetsAt": resets_at} if resets_at else {})}
    info = {"unifiedWindows": {"five_hour": window, "seven_day": {"utilization": 0.3}}, **info}
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": info})


def ended(cost, turns=3, **extra):
    used = {"inputTokens": 10, "outputTokens": 500, "cacheReadInputTokens": 1000,
            "cacheCreationInputTokens": 200, "contextWindow": 1_000_000}  # fmt: skip
    return json.dumps(
        {"type": "result", "subtype": "success", "total_cost_usd": cost, "num_turns": turns,
         "modelUsage": {SONNET: used}, "structured_output": {"summary": "s"}, **extra}
    )  # fmt: skip


def streams(engine, *tries):
    """Real ClaudeCode on a fake container. Each try: the stream's text, then an exit or error."""
    left = list(tries)

    class Container:
        def agent(self, args, prompt, log, *, writable, minutes):
            text, end = left.pop(0)
            log.write_text(text)
            if isinstance(end, BaseException):
                raise end
            return end if isinstance(end, Output) else Output(end, text)

    engine.agent = ClaudeCode(Container())
    return left


def events(engine, kind):
    lines = (engine.run.dir / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e["event"] == kind]


class Clock:
    """Sleeping moves the time, so that hours pass at once."""

    def __init__(self, engine, monkeypatch):
        self.now, self.naps = time.time(), []
        monkeypatch.setattr(sessions.time, "time", lambda: self.now)
        engine.sleep = self.sleep

    def sleep(self, seconds):
        self.naps.append(seconds)
        self.now += seconds


# -- cost ------------------------------------------------------------------------------------


def test_a_killed_session_is_estimated_from_its_stream():
    lines = [
        said("m1", input_tokens=1000, output_tokens=100, cache_creation_input_tokens=3000,
             cache_creation={"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000}),
        said("m2", input_tokens=10, cache_read_input_tokens=100_000, output_tokens=2),
        said("m2", input_tokens=10, cache_read_input_tokens=100_000, output_tokens=2),  # parallel
        '{"type":"assistant","message":{"id":"m3","usa',  # the kill came here
    ]  # fmt: skip
    spent = measure(lines)
    millionths = 1000 * 2 + 1000 * 2.5 + 2000 * 4 + 100 * 10 + 10 * 2 + 100_000 * 0.1 + 2 * 10
    assert spent.cost_usd == pytest.approx(millionths / 1e6) and spent.estimated
    assert (spent.input_tokens, spent.cache_tokens, spent.output_tokens) == (1010, 103_000, 102)
    assert spent.context_tokens == 100_010 and spent.turns == 2 and spent.context_window == 0


def test_an_unknown_model_is_priced_like_the_dearest():
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    costs = {m: measure([said("m", m, **usage)]).cost_usd for m in
             ("claude-new-9", "claude-fable-5-2", "claude-opus-5-6", SONNET)}  # fmt: skip
    assert costs["claude-new-9"] == max(costs.values()) and costs["claude-opus-5-6"] == 24
    assert measure([said("m", "claude-haiku-5-5", input_tokens=100_000)]).cost_usd == 0.01
    assert measure([said("m", "claude-haiku-5-5", input_tokens=200_000)]).cost_usd == 0.1


def test_the_result_line_wins_and_work_after_it_is_added():
    """A finished background command wakes a session again, so it can have several results."""
    lines = [
        said("m1", input_tokens=5000), said("sub", parent="tool", input_tokens=9000),
        ended(0.25), ended(0.5, turns=2),
    ]  # fmt: skip
    spent = measure(lines)
    assert spent.cost_usd == 0.5 and not spent.estimated and spent.turns == 5
    assert (spent.input_tokens, spent.cache_tokens, spent.output_tokens) == (10, 1200, 500)
    assert spent.context_tokens == 5000 and spent.context_window == 1_000_000
    unpriced = json.dumps({"type": "result", "subtype": "success"})
    assert measure([said("m", input_tokens=1_000_000), unpriced]).cost_usd == 2.0
    more = measure([*lines, said("m2", input_tokens=1_000_000)])
    assert more.cost_usd == 2.5 and more.estimated and more.turns == 6


def test_nonsense_in_the_stream_is_not_counted():
    lines = [
        said("a", input_tokens=float("nan"), output_tokens="7", cache_read_input_tokens=-5),
        '{"type":"assistant","message":[]}', '{"type":"assistant"}', '["x"]',
        '{"type":"assistant","message":{"id":"b","usage":7}}',
        '{"type":"rate_limit_event","rate_limit_info":7}',
        '{"type":"result","total_cost_usd":NaN,"modelUsage":{"x":3}}',
        said("c", input_tokens=10**400), '{"type":"result","n":' + "9" * 5000 + "}",
    ]  # fmt: skip
    spent = measure(lines)
    assert spent.cost_usd == 0 and spent.plan_used == {}


def test_timed_out_and_broken_sessions_are_booked(make):
    engine, _ = make()
    million = said("m", input_tokens=1_000_000) + "\n"
    streams(
        engine,
        (million + ended(2.5), Output(137, "", timed_out=True)),
        (million, Output(137, "")),
        (million, 1),  # broke off, waited out, and then it works
        (million + ended(1.0), 0),
        (ended(0.5, subtype="error_max_turns"), 1),
        (ended(0.5, structured_output=None), 0),
    )
    for n in range(5):
        ask(engine, "builder", "p", {}, f"a-{n}-builder")
    seen = [(s["outcome"], s["cost_usd"], s["estimated"]) for s in events(engine, "session")]
    assert seen == [
        ("timed_out", 2.5, False), ("out_of_memory", 2.0, True), ("outage", 2.0, True),
        ("ok", 1.0, False), ("stopped_early", 0.5, False), ("no_answer", 0.5, False),
    ]  # fmt: skip
    assert engine.run.state.spend_usd == 8.5


def test_an_interrupted_session_is_booked(make):
    engine, _ = make()
    streams(engine, (said("m", input_tokens=1_000_000), KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        ask(engine, "builder", "p", {}, "a-1-builder")
    assert engine.run.state.spend_usd == 2.0
    assert events(engine, "session")[0]["outcome"] == "stopped_early"


def test_outages_count_towards_the_budget(make):
    engine, _ = make(config="[limits]\nrun_budget_usd = 3.0\n" + CONFIG)
    streams(engine, *[(said("m", input_tokens=1_000_000), 1)] * 9)
    with pytest.raises(Paused, match="spend"):
        ask(engine, "builder", "p", {}, "a-1-builder")
    assert engine.run.state.spend_usd == 4.0


# -- the record ------------------------------------------------------------------------------


def test_every_session_leaves_an_event(make):
    engine, _ = make(task("a"), task("a-1"))
    stream = said("m1", input_tokens=2, cache_read_input_tokens=5000) + "\n" + ended(0.4)
    streams(engine, (stream, 0), (stream, 0))
    answer = ask(engine, "builder", "p", {}, "a-1-1-builder")
    ask(engine, "planner", "p", {}, "plan-1")
    first, second = events(engine, "session")
    del first["at"]
    assert first == {
        "event": "session", "role": "builder", "label": "a-1-1-builder", "task": "a-1",
        "model": SONNET, "cost_usd": 0.4, "estimated": False, "seconds": 0, "outcome": "ok",
        "input_tokens": 10, "cache_tokens": 1200, "output_tokens": 500, "turns": 3,
        "context_tokens": 5002, "context_window": 1_000_000,
    }  # fmt: skip
    assert "task" not in second and answer.label == "a-1-1-builder" and answer.seconds >= 0


def test_the_running_task_settles_which_task_a_label_means(make):
    engine, agent = make(task("a"), task("a-1"))
    engine.run.state.tasks[0].status = "running"
    agent.then("builder", lambda w: None)
    ask(engine, "builder", "p", {}, "a-1-builder")
    assert events(engine, "session")[0]["task"] == "a"


def test_a_second_run_of_a_label_keeps_the_first_transcript(make):
    engine, _ = make()
    streams(engine, (ended(1), 0), (ended(2), 0), (ended(3), 0))
    labels = [ask(engine, "builder", f"p{n}", {}, "a-1-builder").label for n in range(3)]
    assert labels == ["a-1-builder", "a-1-builder.2", "a-1-builder.3"]
    logs, packets = engine.run.dir / "logs", engine.run.dir / "packets"
    assert '"total_cost_usd": 1,' in (logs / "a-1-builder.json").read_text()
    assert (packets / "a-1-builder.md").read_text() == "p0"
    assert (packets / "a-1-builder.3.md").read_text() == "p2"


def test_a_retry_keeps_the_transcript_of_a_try_that_did_something(make):
    engine, _ = make()
    limit = ended(0, is_error=True, result="You've hit your session limit", modelUsage={})
    work = said("m", input_tokens=5)
    streams(engine, (limit, 1), (limit, 1), (work, 1), (ended(1), 0))
    assert ask(engine, "builder", "p", {}, "x").label == "x.2"  # being refused leaves nothing
    assert (engine.run.dir / "logs" / "x.json").read_text() == work
    assert [s["outcome"] for s in events(engine, "session")][:2] == ["usage_limit"] * 2


def test_a_line_separator_inside_an_answer_does_not_break_it(tmp_path):
    line = ended(1, structured_output={"summary": "a\u2028b"}).replace("\\u2028", "\u2028")

    class Container:
        def agent(self, args, prompt, log, **_):
            log.write_text(line, encoding="utf-8")
            return Output(0, line)

    role = parse("").roles["planner"]
    answer = ClaudeCode(Container()).ask(role, "", {}, tmp_path / "log", writable=False)
    assert answer.data == {"summary": "a\u2028b"}


# -- the plan's 5-hour window ----------------------------------------------------------------


def test_the_run_waits_for_the_window_to_reset(make, monkeypatch):
    engine, _ = make()
    clock = Clock(engine, monkeypatch)
    resets = clock.now + 2 * HOUR
    left = streams(engine, (limits(0.96, resets) + "\n" + ended(1), 0), (ended(1), 0))
    ask(engine, "builder", "p", {}, "one")
    assert engine.run.state.plan_used == {"five_hour": 0.96, "seven_day": 0.3}
    ask(engine, "builder", "p", {}, "two")
    assert not left and clock.now == pytest.approx(resets, abs=1) and max(clock.naps) <= 600
    assert [e["used"] for e in events(engine, "usage_pause")] == ["96%"]


@pytest.mark.parametrize(
    ("line", "config"),
    [
        (limits(0.96, time.time() - 60), ""),  # it has been reset since
        (limits(0.94, time.time() + HOUR), ""),
        (limits(0.96, time.time() + HOUR), "[limits]\npause_at_usage = 1.0\n"),
        (limits(0.1).replace("0.3", "0.99"), ""),  # only the weekly one is nearly used up
    ],
)
def test_no_wait(make, monkeypatch, line, config):
    engine, _ = make(config=config + CONFIG)
    clock = Clock(engine, monkeypatch)
    streams(engine, (line + "\n" + ended(1), 0), (ended(1), 0))
    ask(engine, "builder", "p", {}, "one")
    ask(engine, "builder", "p", {}, "two")
    assert not clock.naps and not events(engine, "usage_pause")


def test_an_api_key_has_no_window(make, monkeypatch):
    engine, _ = make()
    clock = Clock(engine, monkeypatch)
    streams(engine, (limits(0.96, clock.now + HOUR) + "\n" + ended(1), 0), (ended(1), 0))
    engine.agent.plan = False
    ask(engine, "builder", "p", {}, "one")
    ask(engine, "builder", "p", {}, "two")
    assert not clock.naps


def test_with_no_reset_time_one_session_finds_out(make, monkeypatch):
    engine, _ = make()
    clock = Clock(engine, monkeypatch)
    streams(engine, (limits(0.97) + "\n" + ended(1), 0), (limits(0.2) + "\n" + ended(1), 0))
    ask(engine, "builder", "p", {}, "one")
    assert sessions.window_left(engine) == pytest.approx(1800)
    clock.now += 1801
    assert sessions.window_left(engine) == 0  # this one may start
    assert sessions.window_left(engine) == pytest.approx(1800)  # the others wait for its news
    ask(engine, "builder", "p", {}, "two")
    assert sum(clock.naps) == pytest.approx(1800, abs=1) and sessions.window_left(engine) == 0


def test_old_news_does_not_lower_the_window(make):
    engine, _ = make()
    now = time.time()
    for used, resets in ((0.96, now + HOUR), (0.5, now + HOUR), (0.1, now - HOUR)):
        news = Answer(None, plan_used={"five_hour": used}, resets_at=resets)
        sessions.share_usage(engine, news)
        assert sessions.window_left(engine) > 3000
    news = Answer(None, plan_used={"five_hour": 0.02}, resets_at=now + 6 * HOUR)
    sessions.share_usage(engine, news)
    assert sessions.window_left(engine) == 0


def child_of(engine, name):
    """The parent's engine, looking at a child's folder."""
    folder = engine.run.dir / "children" / name
    for sub in ("logs", "packets"):
        (folder / sub).mkdir(parents=True)
    engine.run.dir, engine.run.state.parent, engine.paid_credits = folder, "run", False


def test_a_child_waits_for_what_its_parent_saw(make):
    engine, _ = make()
    now = time.time()
    news = Answer(None, plan_used={"five_hour": 0.96}, resets_at=now + HOUR)
    sessions.share_usage(engine, news)
    child_of(engine, "a")
    assert sessions.window_left(engine) > 3000


REPORT = """
import sys
from pathlib import Path
from types import SimpleNamespace
from agentic_harness.claude import Answer
from agentic_harness.sessions import share_usage

e = SimpleNamespace(run=SimpleNamespace(dir=Path(sys.argv[1])))
for n in range(50):
    used = {"five_hour": n / 100}
    share_usage(e, Answer(None, plan_used=used, resets_at=9e9, paid_credits=n == 7))
"""


def test_two_processes_share_the_file_without_losing_news(make):
    engine, _ = make()
    runs = engine.run.dir.parent
    both = [subprocess.Popen([sys.executable, "-c", REPORT, str(runs / n)]) for n in ("x", "y")]
    assert [p.wait(30) for p in both] == [0, 0]
    saved = json.loads((engine.run.dir.parent / "usage-window.json").read_text())
    assert saved["used"] == 0.49 and sorted(saved["paid_credits"]) == ["x", "y"]


@pytest.mark.parametrize(
    "text",
    ["", "{", "[]", '{"used": "all", "resets_at": 9e99}', '{"used": 1, "seen_at": 9e12}',
     '{"used": 1, "resets_at": NaN, "paid_credits": 5}', '{"used": 1' + "0" * 400 + "}", "\udcff"],
)  # fmt: skip
def test_a_corrupt_window_file_is_ignored(make, text):
    engine, agent = make()
    path = engine.run.dir.parent / "usage-window.json"
    path.write_bytes(text.encode("utf-8", "surrogateescape"))
    agent.then("builder", lambda w: None)
    assert ask(engine, "builder", "p", {}, "one").data


# -- paid credits ----------------------------------------------------------------------------


def test_paid_credits_stop_every_child_until_the_run_is_approved_again(make):
    engine, agent = make(task("a"))
    top = engine.run.dir
    streams(engine, (limits(0.5, isUsingOverage=True) + "\n" + ended(1), 0))
    ask(engine, "builder", "p", {}, "one")
    child_of(engine, "a")
    with pytest.raises(Paused, match="paid usage credits"):
        ask(engine, "builder", "p", {}, "two")

    engine.run.dir, engine.run.state.parent, engine.agent = top, "", agent
    agent.then("tester", write(test_a="def test_a():\n    import a\n"))
    agent.then("builder", write(a="")).then("reviewer", lambda w: None)
    engine.execute()
    assert engine.run.state.status == "finished"


# -- all of it together ----------------------------------------------------------------------


def test_a_whole_run_counts_every_session_and_waits_for_its_window(make, monkeypatch):
    engine, _ = make(task("a"))
    clock = Clock(engine, monkeypatch)
    resets, work = clock.now + HOUR, engine.repo.work
    ok = {"summary": "ok", "test_problem": "", "findings": []}
    done = ended(1, structured_output=ok)
    steps = [  # files the session leaves, its stream, whether it ran out of time
        ({"test_a.py": "def test_a():\n    from a import F\n"}, done, False),
        ({"a.py": "G = 1\n"}, said("m", input_tokens=1_000_000), True),
        ({"a.py": "F = 1\n"}, limits(0.97, resets) + "\n" + done, False),
        ({}, done, False),
    ]  # fmt: skip

    class Container:
        def agent(self, args, prompt, log, **_):
            files, text, late = steps.pop(0)
            for name, body in files.items():
                (work / name).write_text(body)
            log.write_text(text)
            return Output(0, text, timed_out=late)

    engine.agent = ClaudeCode(Container())
    engine.execute()
    state = engine.run.state
    assert state.status == "finished" and state.tasks[0].attempts == 2 and state.spend_usd == 5
    seen = [(s["role"], s["outcome"]) for s in events(engine, "session")]
    assert seen == [("tester", "ok"), ("builder", "timed_out"), ("builder", "ok"),
                    ("reviewer", "ok")]  # fmt: skip
    assert len(events(engine, "usage_pause")) == 1 and clock.now >= resets


# -- tools -----------------------------------------------------------------------------------


def test_each_role_gets_only_its_tools(tmp_path):
    seen = {}

    class Container:
        def agent(self, args, prompt, log, **_):
            log.write_text(ended(1))
            seen[role] = args[args.index("--tools") + 1]
            assert seen[role] == args[args.index("--allowedTools") + 1]
            return Output(0, "")

    roles = parse("").roles
    for role in ("builder", "tester", "escalation", "planner", "reviewer", "diagnoser"):
        writable = role in {"builder", "tester", "escalation"}
        for internet in (False, True):
            agent = ClaudeCode(Container(), internet=internet)
            agent.ask(roles[role], "", {}, tmp_path / "log", writable=writable)
            has_web = "WebSearch" in seen[role] and "WebFetch" in seen[role]
            assert has_web == (internet and role not in {"reviewer", "diagnoser"})
    assert seen["reviewer"] == "Read,Grep,Glob,Bash" and seen["diagnoser"] == "Read,Grep,Glob"
    assert "Edit" in seen["builder"] and "Bash" not in seen["planner"]


def test_only_the_builder_leads_writers(tmp_path):
    seen = {}

    class Container:
        def agent(self, args, prompt, log, **_):
            log.write_text(ended(1))
            seen[role] = args
            return Output(0, "")

    cfg = parse('[roles.writer]\nprovider = "claude"\nmodel = "small"\nmax_turns = 7')
    agent = ClaudeCode(Container(), writer=cfg.roles["writer"])
    for role in ("builder", "escalation", "tester", "planner", "reviewer"):
        agent.ask(cfg.roles[role], "", {}, tmp_path / "log", writable=role != "reviewer")
        assert ("--agents" in seen[role]) == (role in {"builder", "escalation"})
        assert ("Agent" in seen[role][seen[role].index("--tools") + 1]) == (
            "--agents" in seen[role]
        )
        # A lead that could leave its writers in the background would answer before they are done.
        waits = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in seen[role][: seen[role].index("claude")]
        assert waits == ("--agents" in seen[role])
    (writer,) = json.loads(seen["builder"][seen["builder"].index("--agents") + 1]).values()
    assert (writer["model"], writer["maxTurns"]) == ("small", 7) and "Agent" not in writer["tools"]
    # It is off unless a project turns it on, and then the builder is told how to lead.
    role = "builder"
    ClaudeCode(Container(), writer=parse("").roles["writer"]).ask(
        cfg.roles[role], "", {}, tmp_path / "log", writable=True
    )
    assert "--agents" not in seen[role]


@pytest.mark.parametrize("provider", ["claude", "none"])
def test_the_builder_is_told_to_lead_only_when_it_has_writers(provider, make):
    engine, _ = make(task("a"))
    cfg = parse(f'[roles.writer]\nprovider = "{provider}"')
    for kind in ("build", "tests"):
        text = task_packet(kind, cfg, engine.run, engine.repo, engine.run.state.tasks[0])
        assert ("`writer` agents" in text) == (provider == "claude" and kind == "build")


def test_a_writer_cannot_be_local():
    with pytest.raises(ConfigError, match=r"roles\.writer"):
        parse('[roles.writer]\nprovider = "ollama"')


# -- failure reports -------------------------------------------------------------------------


def test_a_report_that_was_already_shortened_is_not_cut_again(make):
    engine, _ = make()
    parts = [f"$ check{n}\n" + f"{n}" * (FAILURE_CHARS // 3 + 60) for n in range(3)]
    assert describe_failure(engine, "\n\n".join(parts)) == "\n\n".join(parts)
    assert "characters cut" in describe_failure(engine, "x" * FAILURE_CHARS * 2)


def test_failed_sign_in_and_limits_still_reach_the_caller(make):
    engine, agent = make()

    def fails(error):
        def act(work: Path):
            raise error

        return act

    agent.then("builder", fails(Outage("x"))).then("builder", fails(UsageLimit("y")))
    agent.then("builder", fails(NeedsPerson("log in")))
    with pytest.raises(Paused, match="log in"):
        ask(engine, "builder", "p", {}, "one")
    outcomes = [s["outcome"] for s in events(engine, "session")]
    assert outcomes == ["outage", "usage_limit", "no_answer"]


# -- going on with the same session ----------------------------------------------------------------


KEEP = CONFIG + "[limits]\nresume_below = 1000\n"


def answered(context, **data):
    whole = {"summary": "ok", "test_problem": "", "blocked": "", **data}
    return Answer(whole, "", 1.0, context_tokens=context)


def failing_then(make, context, config=KEEP):
    """A task whose first build is wrong and whose second is right. Returns the fake agent."""
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a="from a import x\n\n\ndef test_a():\n    assert x == 1\n"))
    agent.then("builder", lambda w: (write(a="x = 2\n")(w), answered(context))[1])
    agent.then("builder", write(a="x = 1\n")).then("reviewer", lambda _: None)
    engine.execute()
    assert engine.run.state.tasks[0].status == "done"
    return agent


def test_a_retry_goes_on_with_the_builders_session(make):
    agent = failing_then(make, 900)
    tester, first, second, reviewer = agent.sessions
    assert tester is None and reviewer is None
    assert not first.prompt and (second.id, second.folder) == (first.id, first.folder)
    assert (first.used, second.used) == ((0.0, 0, 0, 0), (1.0, 0, 0, 0))
    prompt = agent.prompts[2][1]
    assert prompt == second.prompt and "test_a.py" in prompt and "assert 2 == 1" in prompt
    assert "Build a thing" not in prompt and "<task>" not in prompt


@pytest.mark.parametrize("context", [0, 1000])  # not known, or too full
def test_a_full_context_starts_afresh(make, context):
    agent = failing_then(make, context)
    _, first, second, _ = agent.sessions
    assert first.id != second.id and not second.prompt
    assert "<task>" in agent.prompts[2][1]


def test_sessions_are_not_kept_unless_asked(make):
    assert failing_then(make, 900, CONFIG).sessions == [None] * 4


def test_a_lost_transcript_starts_afresh(make):
    engine, agent = make(task("a"), config=KEEP)
    agent.then("tester", write(test_a="from a import x\n\n\ndef test_a():\n    assert x == 1\n"))

    def lose(work):
        write(a="x = 2\n")(work)
        for path in engine.run.dir.glob("sessions/a/*/*.jsonl"):
            path.unlink()
        return answered(900)

    agent.then("builder", lose)
    agent.then("builder", write(a="x = 1\n")).then("reviewer", lambda _: None)
    engine.execute()
    assert not agent.sessions[2].prompt and "<task>" in agent.prompts[2][1]


def test_the_strongest_model_judges_afresh(make):
    engine, agent = make(task("a"), config=KEEP + "retries = 0\n")
    agent.then("tester", write(test_a="from a import x\n\n\ndef test_a():\n    assert x == 1\n"))
    agent.then("builder", lambda w: (write(a="x = 2\n")(w), answered(900))[1])
    agent.then("escalation", write(a="x = 1\n")).then("reviewer", lambda _: None)
    engine.execute()
    assert agent.sessions[2] is None and "<task>" in agent.prompts[2][1]


def test_a_continued_session_that_breaks_off_starts_afresh(make, tmp_path):
    """Its transcript may end anywhere, and an id cannot be used for a second new session."""
    engine, _ = make(task("a"))
    seen = []

    class Broken:
        plan = True

        def ask(self, role, prompt, schema, log, *, writable, session=None):
            seen.append((prompt, session))
            log.write_text("")
            if len(seen) < 3:
                raise Outage("the network is down")
            return answered(5)

    engine.agent = Broken()
    start = Session("one", tmp_path, "only the failure")
    answer = sessions.ask(engine, "builder", "everything", {}, "a-2-builder", start)
    assert [p for p, _ in seen] == ["only the failure", "everything", "everything"]
    ids = [s.id for _, s in seen]
    assert ids[0] == "one" and len(set(ids)) == 3 and answer.session == ids[2]
    assert (engine.run.dir / "packets" / "a-2-builder.2.md").read_text() == "everything"


def test_what_claude_code_is_told_about_a_session(tmp_path):
    told = []

    class Container:
        def agent(self, args, prompt, log, *, writable, minutes, keep=None):
            told.append((args, keep))
            log.write_text(ended(0.1))
            return Output(0, "")

    role = parse("").roles["builder"]
    ask = partial(ClaudeCode(Container()).ask, role, "p", {}, tmp_path / "log", writable=True)
    ask()
    ask(session=Session("id-1", tmp_path))
    ask(session=Session("id-1", tmp_path, "go on"))
    none, new, on = [args for args, _ in told]
    assert "--no-session-persistence" in none and "--resume" not in none
    assert new[new.index("--session-id") + 1] == "id-1" and "--resume" not in new
    assert on[on.index("--resume") + 1] == "id-1" and "--session-id" not in on
    assert "--no-session-persistence" not in new + on
    assert [keep for _, keep in told] == [None, tmp_path, tmp_path]


def test_what_a_session_used_before_is_not_counted_again(tmp_path):
    """Seen with Claude Code 2.1.358: a resumed session reports its cost since it first started."""
    told = []

    class Container:
        def agent(self, args, prompt, log, *, writable, minutes, keep=None):
            told.append(args)
            log.write_text(said("m", input_tokens=7) + "\n" + ended(0.75))
            return Output(0, "")

    role = parse("").roles["builder"]
    session = Session("id-1", tmp_path, "go on", (0.5, 4, 1000, 450))
    ask = ClaudeCode(Container()).ask
    answer = ask(role, "p", {}, tmp_path / "log", writable=True, session=session)
    assert answer.cost_usd == 0.25 and not answer.estimated
    assert (answer.input_tokens, answer.cache_tokens, answer.output_tokens) == (6, 200, 50)
    budget = float(told[0][told[0].index("--max-budget-usd") + 1])
    assert budget == role.max_budget_usd + 0.5  # Claude Code compares it with the same total
    killed = measure([said("m", input_tokens=1000)], session.used)
    assert killed.cost_usd == pytest.approx(0.002)  # no total, so there is nothing to take off
