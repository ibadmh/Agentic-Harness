"""Alerts about stuck tasks. Discord is a server on this machine; nothing real is ever called."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from conftest import task, write

from agentic_harness import alerts, runner
from agentic_harness.claude import Answer, Outage, UsageLimit
from agentic_harness.config import ConfigError
from agentic_harness.standby import Standby
from agentic_harness.state import DONE, NEEDS_HUMAN, QUEUED, Run, RunState

real_webhook, real_post = alerts.webhook, alerts.post  # conftest replaces both for every test
HOOK = "https://discord.com/api/webhooks/123/very-secret-part"
OPINION = {"cause": "The test wants 2.", "evidence": ["a.py:1"], "suggestion": "Fix the test.",
           "category": "test_wrong"}  # fmt: skip


class Discord:
    """Answers with the scripted (status, body) pairs, then with 200."""

    def __init__(self):
        self.answers, self.seen = [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fake.seen.append((self.path, dict(self.headers), json.loads(body)))
                status, answer = fake.answers.pop(0) if fake.answers else (200, {})
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.end_headers()
                self.wfile.write(json.dumps(answer).encode())

            def log_message(self, *_):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def texts(self):
        return [body["content"] for _, _, body in self.seen]


@pytest.fixture
def discord(monkeypatch):
    fake = Discord()
    monkeypatch.setattr(alerts, "webhook", lambda: HOOK)
    monkeypatch.setattr(
        alerts, "post", lambda hook, b: real_post(hook.replace("https://discord.com", fake.url), b)
    )
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def failed(n, checks=("all",), **more):
    return {"attempt": n, "role": "builder", "label": f"a-{n}-builder", "checks": list(checks),
            "timed_out": False, "disputed": False, "cost_usd": 0.5, "report": f"broken {n}",
            "problem": "", **more}  # fmt: skip


@pytest.fixture
def given_up(make):
    """A task as `give_up` leaves it, and the engine it belongs to."""

    def build(history=None, *others, **fields):
        t = task("a")
        t.status, t.note = NEEDS_HUMAN, "the note"
        t.history = [failed(n) for n in range(1, 6)] if history is None else history
        t.attempts = len(t.history)
        for name, value in fields.items():
            setattr(t, name, value)
        e, agent = make(t, *others)
        return e, agent, t

    return build


def saved(e, name="a-1"):
    return json.loads((e.run.dir / "alerts" / f"{name}.json").read_text())


def events(e, kind="alert"):
    lines = (e.run.dir / "events.jsonl").read_text().splitlines()
    return [x for x in map(json.loads, lines) if x["event"] == kind]


# The whole way


def test_five_failures_send_one_alert_with_a_diagnosis(make, discord):
    e, agent = make(task("a"), task("b", "a"), task("c", "b"))
    agent.then("tester", write(test_a="from a import f\n\n\ndef test_f():\n    assert f() == 1\n"))
    for role in ("builder",) * 4 + ("escalation",):
        agent.then(role, write(a="def f():\n    return 0\n"))
    agent.then("diagnoser", lambda w: OPINION)
    e.execute()
    (text,) = discord.texts
    for part in ("Stuck: a Add a", "5 failed attempts, about $5.00", "The test wants 2.", "opinion",
                 "Fix the test.", "(2): b, c", "assert 0 == 1"):  # fmt: skip
        assert part in text
    prompt = agent.prompts[-1][1]
    assert "The failed code and the task's tests are gone" in prompt
    assert "a-5-escalation:" in prompt and "assert 0 == 1" in prompt
    alert = saved(e)
    assert (alert["sent"], alert["reason"], alert["run"], alert["task"]) == (True, "", "r", "a")
    assert alert["diagnosis"] == OPINION
    assert alert["facts"]["pattern"] == "same" and alert["facts"]["waiting"] == ["b", "c"]
    assert Run.load(e.run.dir).state.tasks[0].alerted
    assert [(x["id"], x["sent"]) for x in events(e)] == [("a", True)]


def test_the_request_pings_nobody_and_names_no_owner(given_up, discord):
    e, _, t = given_up()
    alerts.stuck(e, t)
    path, headers, body = discord.seen[0]
    assert path == "/api/v10/webhooks/123/very-secret-part?wait=true"
    assert body["allowed_mentions"] == {"parse": []}
    assert headers["User-Agent"] == "alerts/1.0"


def test_no_usable_tests_is_told_as_such(make, discord):
    e, agent = make(task("a"))
    agent.then("tester", lambda w: None).then("tester", lambda w: None)
    e.execute()
    assert "before anything was built" in discord.texts[0]
    assert "no usable acceptance tests" in discord.texts[0]


# Facts


def test_facts_from_a_mixed_history(given_up):
    e, _, t = given_up([
        failed(1, ["lint", "tests"], timed_out=True),
        failed(2, ["tests"], problem="the session ran out of time"),
        failed(3, ["types"], disputed=True, complaint="9 is wrong"),
        {"role": "merge", "report": "CONFLICT in a.py"},
    ], blocked="needs a GPU")  # fmt: skip
    f = alerts.facts(e, t)
    assert (f["failures"], f["failed_merges"], f["pattern"]) == (3, 1, "changing")
    assert (f["timeouts"], f["sessions_cut_off"], f["disputes"]) == (1, 1, 1)
    assert (f["cost_usd"], f["blocked"], f["last_failure"]) == (
        1.5,
        "needs a GPU",
        "CONFLICT in a.py",
    )


def test_history_that_is_empty_or_lacks_fields(given_up, discord):
    e, _, t = given_up([], attempts=5)
    f = alerts.facts(e, t)
    assert (f["failures"], f["pattern"], f["last_failure"]) == (5, "unknown", "the note")
    t.history = [{}, {"checks": None, "cost_usd": None, "report": None}, {"role": "builder"}]
    alerts.stuck(e, t)
    assert "3 failed attempts" in discord.texts[0] and "the note" in discord.texts[0]


def test_only_queued_tasks_wait_and_a_circle_ends(given_up):
    done, far = task("d", "a"), task("c", "b")
    done.status = DONE
    e, _, t = given_up(None, task("b", "a", "c"), far, done, task("x"))
    assert alerts.waiting(e.run, t) == ["b", "c"]


def test_a_child_saves_with_its_parent_and_asks_it_who_waits(given_up, discord, tmp_path):
    e, _, t = given_up()
    parent = tmp_path / "parent"
    state = RunState(id="p", source="", base="", branch="", tasks=[task("a"), task("b", "a")])
    Run.create(parent, state, "", "")
    (parent / "children").mkdir()
    e.run.dir = e.run.dir.rename(parent / "children" / "a")
    e.run.state.parent = "p"
    alerts.stuck(e, t)
    alert = json.loads((parent / "alerts" / "a-1.json").read_text())
    assert (alert["run"], alert["sent"], alert["facts"]["waiting"]) == ("p", True, ["b"])


# The diagnosis


def error(err):
    def act(_work):
        raise err

    return act


@pytest.mark.parametrize(
    ("act", "problem"),
    [
        (error(Outage("no network")), "not available"),
        (error(UsageLimit("limit", 9e9)), "not available"),
        (error(RuntimeError("boom")), "boom"),
        (lambda w: Answer(None, "ran out of turns"), "ran out of turns"),
        (lambda w: {"cause": " "}, "no cause"),
    ],
)
def test_a_failed_diagnosis_sends_the_facts_without_waiting(given_up, discord, act, problem):
    e, agent, t = given_up()
    e.sleep = lambda s: pytest.fail(f"waited {s} seconds")
    agent.then("diagnoser", act)
    alerts.stuck(e, t)
    assert problem in saved(e)["diagnosis"]["problem"]
    assert "No diagnosis" in discord.texts[0] and "broken 5" in discord.texts[0]


def test_no_diagnosis_over_budget_or_on_standby(given_up, discord, tmp_path):
    e, agent, t = given_up()
    e.run.state.spend_usd = 1000
    alerts.stuck(e, t)
    t.alerted, e.run.state.spend_usd = False, 0
    (tmp_path / "game").touch()
    e.standby = Standby(tmp_path / "game", lambda s: pytest.fail("waited"))
    alerts.stuck(e, t)
    assert not agent.prompts
    assert "spend" in discord.texts[0] and "standby" in discord.texts[1]


def test_the_session_is_short_and_paid_credits_are_noticed(given_up, discord):
    e, agent, t = given_up()
    minutes = []

    def ask(role, *_, **__):
        minutes.append(role.timeout_minutes)
        return Answer(dict(OPINION), "", 0.5, paid_credits=True)

    agent.ask = ask
    alerts.stuck(e, t)
    assert minutes == [5]
    assert e.paid_credits and e.run.state.spend_usd == 0.5
    assert e.cfg.roles["diagnoser"].timeout_minutes == 10


# Text


def test_secrets_mentions_and_code_blocks_in_a_log(given_up, discord):
    key = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"
    secrets = ["sk-ant-oat01-abc_DEF", "ghp_" + "a" * 36, "AKIA" + "B" * 16, "abc\n", HOOK,
               "eyJhbGciOi.xyz", "hunter2", "pa55"]  # fmt: skip
    log = (f"@everyone ``` {secrets[0]} {secrets[1]} {secrets[2]}\n{key}\n{HOOK}\n"
           f"Authorization: Bearer {secrets[5]}\npassword={secrets[6]}\n"
           f"postgres://me:{secrets[7]}@db/x\nassert token == 5")  # fmt: skip
    e, agent, t = given_up([failed(1, report=log)], title=f"Add {secrets[0]}")
    agent.then("diagnoser", lambda w: {**OPINION, "cause": f"``` {secrets[1]}"})
    alerts.stuck(e, t)
    (text,) = discord.texts
    everywhere = text + (e.run.dir / "alerts" / "a-1.json").read_text() + agent.prompts[0][1]
    for secret in secrets:
        assert secret not in everywhere
    assert text.count("```") == 2 and text.endswith("\n```")
    assert "@everyone" in text and "assert token == 5" in text


def test_a_long_text_is_cut_and_keeps_the_end_of_the_log(given_up, discord):
    log = "\n".join(f"line {i} " + "x" * 50 for i in range(500)) + "\nFAILED here"
    others = [task(f"task-{i}", "a") for i in range(200)]
    e, agent, t = given_up([failed(1, report=log)], *others, title="t " * 900, blocked="b " * 900)
    agent.then("diagnoser", lambda w: {**OPINION, "cause": "c" * 5000, "suggestion": "s " * 5000})
    alerts.stuck(e, t)
    (text,) = discord.texts
    assert 1700 < len(text) <= 2000
    assert text.endswith("FAILED here\n```") and "(200): task-0, task-1" in text
    assert "\n```\nline " in text  # starts at a whole line


# Sending


def test_discord_down_leaves_it_for_the_next_start(given_up, discord):
    e, _, t = given_up()
    discord.answers = [(500, {})] * 3
    alerts.stuck(e, t)
    assert len(discord.seen) == 3
    assert (saved(e)["sent"], saved(e)["reason"]) == (False, "Discord answered 500")
    alerts.send_waiting(e)
    alerts.send_waiting(e)
    assert len(discord.seen) == 4 and saved(e)["sent"]
    assert [x["sent"] for x in events(e)] == [False, True]


def test_no_connection_is_tried_three_times(given_up, discord, monkeypatch):
    e, _, t = given_up()
    tries = []

    def down(hook, _body):
        tries.append(1)
        raise ConnectionRefusedError(f"no route to {hook}")

    monkeypatch.setattr(alerts, "post", down)
    alerts.stuck(e, t)
    assert len(tries) == 3 and t.alerted
    assert "could not be reached" in saved(e)["reason"] and HOOK not in saved(e)["reason"]


def test_the_next_alert_takes_a_waiting_one_along(given_up, discord):
    other = task("b")
    other.status = NEEDS_HUMAN
    e, _, t = given_up(None, other)
    discord.answers = [(503, {})] * 3
    alerts.stuck(e, t)
    alerts.stuck(e, other)
    assert ["Stuck: b" in x for x in discord.texts[3:]] == [True, False]
    assert saved(e)["sent"] and saved(e, "b-1")["sent"]


@pytest.mark.parametrize(
    ("wait", "slept", "sent"), [(1.5, [1.5], True), (31, [], False), ("soon", [5.0], True)]
)
def test_a_rate_limit_is_honoured_up_to_30_seconds(given_up, discord, wait, slept, sent):
    e, _, t = given_up()
    pauses = []
    e.sleep = pauses.append
    discord.answers = [(429, {"retry_after": wait})]
    alerts.stuck(e, t)
    assert (pauses, saved(e)["sent"]) == (slept, sent)


def test_a_deleted_webhook_is_said_and_not_tried_again(given_up, discord, monkeypatch):
    e, _, t = given_up()
    discord.answers = [(404, {})]
    alerts.stuck(e, t)
    alerts.send_waiting(e)
    assert len(discord.seen) == 1
    assert "deleted" in events(e)[0]["reason"] and "very-secret" not in json.dumps(saved(e))
    monkeypatch.setattr(alerts, "webhook", lambda: HOOK.replace("123", "456"))
    alerts.send_waiting(e)  # a new webhook gets it
    assert saved(e)["sent"]


def test_a_redirect_is_not_followed(given_up, discord):
    e, _, t = given_up()
    discord.answers = [(302, {})]
    alerts.stuck(e, t)
    assert len(discord.seen) == 1 and not saved(e)["sent"]


@pytest.mark.parametrize(
    "hook",
    ["http://discord.com/api/webhooks/1/a", "https://discord.com.evil.example/api/webhooks/1/a",
     "https://discord.com@evil.example/a", "file:///etc/passwd", "https://[bad"],
)  # fmt: skip
def test_only_discord_is_ever_called(given_up, discord, monkeypatch, hook):
    e, _, t = given_up()
    monkeypatch.setattr(alerts, "webhook", lambda: hook)
    alerts.stuck(e, t)
    assert not discord.seen and "not an https address" in saved(e)["reason"]


def test_without_a_webhook_the_alert_is_still_saved(given_up, discord, monkeypatch):
    e, _, t = given_up()

    def unreadable():
        raise ConfigError("credentials is readable by others")

    monkeypatch.setattr(runner, "webhook", unreadable)
    monkeypatch.setattr(alerts, "webhook", real_webhook)
    alerts.stuck(e, t)
    alerts.send_waiting(e)
    assert t.alerted and "no webhook" in saved(e)["reason"] and len(events(e)) == 1
    monkeypatch.setattr(runner, "webhook", lambda: HOOK)
    alerts.send_waiting(e)
    assert len(discord.seen) == 1


# Once, and never in the way


def test_a_restart_during_the_diagnosis_sends_the_facts_once(given_up, discord):
    e, agent, t = given_up()
    agent.then("diagnoser", error(SystemExit(143)))
    with pytest.raises(SystemExit):
        alerts.stuck(e, t)
    e.run = Run.load(e.run.dir)
    alerts.stuck(e, e.run.state.tasks[0])  # already alerted
    assert not discord.seen
    e.execute()
    assert len(discord.seen) == 1 and "stopped before there was an answer" in discord.texts[0]


def test_a_crash_before_alerted_is_saved_makes_no_second_alert(given_up, discord, monkeypatch):
    e, _, t = given_up()
    with monkeypatch.context() as m:
        m.setattr(e.run, "save", error_now)
        with pytest.raises(SystemExit):
            alerts.stuck(e, t)
    e.run = Run.load(e.run.dir)
    alerts.stuck(e, e.run.state.tasks[0])
    assert len(discord.seen) == 1 and len(list((e.run.dir / "alerts").glob("*.json"))) == 1


def error_now():
    raise SystemExit(143)


def test_a_task_that_fails_after_a_second_approval_alerts_again(given_up, discord):
    e, _, t = given_up([], attempts=0)
    alerts.stuck(e, t)
    alerts.stuck(e, t)
    assert len(discord.seen) == 1
    t.alerted = False  # what `approve` resets; everything else is the same as before
    alerts.stuck(e, t)
    assert len(discord.seen) == 2 and saved(e, "a-2")["sent"]


def test_an_alert_for_a_task_that_got_done_is_not_sent_late(given_up, discord):
    e, _, t = given_up()
    discord.answers = [(500, {})] * 3
    alerts.stuck(e, t)
    t.status = DONE
    alerts.send_waiting(e)
    assert len(discord.seen) == 3


def test_nothing_that_goes_wrong_is_raised(given_up, monkeypatch):
    e, _, t = given_up(status=QUEUED)
    (e.run.dir / "alerts").write_text("in the way")
    alerts.stuck(e, t)
    assert events(e, "alert_failed") and not t.alerted
    monkeypatch.setattr(e.run, "event", lambda *_, **__: 1 / 0)
    alerts.stuck(e, t)
    alerts.send_waiting(e)


def test_every_part_at_its_longest_still_fits(given_up):
    history = [failed(n, ["c " * 200], timed_out=True, disputed=True, problem="p" * 300,
                      report="r\n" * 3000) for n in range(1, 6)]  # fmt: skip
    history.append({"role": "merge", "report": "r\n" * 3000})
    others = [task("w" * 28 + str(i), "a") for i in range(100, 200)]
    e, _, t = given_up(history, *others, title="t " * 900, blocked="b " * 900)
    e.run.state.id = "r" * 200
    opinion = {**OPINION, "cause": "c " * 900, "suggestion": "s " * 900,
               "category": "missing_dependency"}  # fmt: skip
    text = alerts.message({"time": "2026-12-28T01:02:03+0000", "run": e.run.state.id,
                           "task": "x" * 32, "title": t.title, "facts": alerts.facts(e, t),
                           "diagnosis": opinion})  # fmt: skip
    assert len(text) <= 2000 and text.endswith("r\n```")


def test_an_alert_that_another_process_sent_meanwhile_is_not_sent_again(
    given_up, discord, monkeypatch
):
    e, _, t = given_up()

    def slow(*_):
        alerts.send_waiting(e)  # as the parent might, while this one asks for a diagnosis
        return {"problem": "late"}

    monkeypatch.setattr(alerts, "diagnose", slow)
    alerts.stuck(e, t)
    assert len(discord.seen) == 1 and saved(e)["sent"]
    assert not events(e, "alert_failed")
