"""The parts on their own: settings, the session's arguments and answers, cost, git, waiting."""

import json
import subprocess
import time

import pytest
from conftest import say

from agentic_harness import claude
from agentic_harness.claude import Ask, CutOff, NeedsPerson, Outage, UsageLimit
from agentic_harness.config import Check, ConfigError, memory, parse
from agentic_harness.gate import Result, Verdict, shorten
from agentic_harness.meter import Meter, price, read_untrusted
from agentic_harness.repo import Repo, git, remove_tree
from agentic_harness.sandbox import Output, Watch, follow
from agentic_harness.standby import Standby

# -- settings ------------------------------------------------------------------------------------


def test_settings():
    cfg = parse('[lead]\neffort = "low"\n', '[sandbox]\nlabel = "mine"\n')
    assert (cfg.lead.effort, cfg.label, cfg.lead.model) == ("low", "mine", "claude-opus-5-6")
    assert memory(cfg).endswith("m") and memory(parse('[sandbox]\nmemory = "2g"\n')) == "2g"
    for text, why in (
        ("[limits]\nbudgt = 1\n", "unknown setting: limits.budgt"),
        ("[writer]\ncontext = 5\n", "at least 100000"),
        ('[sandbox]\ninternet = "yes"\n', "open"),
        ('[[gate.checks]]\nname = "../x"\nrun = "x"\n', "path"),
        ('[[gate.checks]]\nname = "x"\nrun = "x"\n' * 2, "same name"),
        ('[[gate.checks]]\nname = "x"\n', "run"),
        ("nonsense", "not valid TOML"),
    ):
        with pytest.raises(ConfigError, match=why):
            parse(text)


# -- one session ---------------------------------------------------------------------------------


def arguments(cfg, leads=True, resume=False):
    ask = Ask("p", {}, "id", resume, None)  # type: ignore[arg-type]
    args = claude.arguments(cfg.lead, ask, leads, cfg.writer, web=True)
    return dict(zip(args, args[1:], strict=False)), args


def test_writers_are_kept_below_the_dear_part_of_the_price_list():
    """On a build of 55,000 lines $13 of $16 went there, and 38 of 81 writers ran out of turns."""
    given, args = arguments(parse(""))
    writer = json.loads(given["--agents"])["writer"]
    assert (writer["autoCompactWindow"], writer["maxTurns"]) == (130_000, 150)
    assert writer["model"] == "claude-haiku-5-5" and "Agent" not in writer["tools"]
    assert "Agent" in given["--tools"] and given["--session-id"] == "id"
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in args


def test_a_reviewer_gets_no_tool_to_edit_and_a_lead_can_work_alone():
    given, _ = arguments(parse(""), leads=False)
    assert given["--tools"] == "Read,Grep,Glob,Bash" and "--agents" not in given
    given, _ = arguments(parse('[writer]\nmodel = ""\n'), resume=True)
    assert "Agent" not in given["--tools"] and "--agents" not in given
    assert given["--resume"] == "id" and "--session-id" not in given


def result(**more):
    return json.dumps({"type": "result", "subtype": "success", **more})


@pytest.mark.parametrize(
    "out, error",
    [
        (Output(0, "", ended="cap"), CutOff),
        (Output(137, ""), CutOff),
        (Output(1, "connection reset"), Outage),
        (Output(1, "error: unknown option"), NeedsPerson),
        (Output(1, result(is_error=True, result="You've hit your session limit")), UsageLimit),
        (Output(1, result(is_error=True, result="Please run /login")), NeedsPerson),
        (Output(1, result(is_error=True, result="overloaded")), Outage),
        (Output(0, result(result="done")), CutOff),
    ],
)
def test_kinds_of_trouble(out, error, tmp_path):
    with pytest.raises(error) as e:
        claude.read_answer(out, tmp_path / "log")
    assert type(e.value) is error


def test_reads_the_answer(tmp_path):
    text = "noise\n" + result(structured_output={"summary": "x\u2028y"}) + "\n"
    assert claude.read_answer(Output(0, text), tmp_path / "log") == {"summary": "x\u2028y"}
    (tmp_path / "log").write_text(text)  # an answer that is longer than the end that was kept
    assert claude.read_answer(Output(0, "of it"), tmp_path / "log")["summary"]


# -- what it used --------------------------------------------------------------------------------


def test_price():
    usage = {"input_tokens": 1000, "cache_creation_input_tokens": 10_000,
             "cache_read_input_tokens": 80_000, "output_tokens": 2000}  # fmt: skip
    assert price("claude-opus-5-6", usage) == pytest.approx(0.004 + 0.08 + 0.016 + 0.04)
    cheap = price("claude-haiku-5-5", usage)
    more = {**usage, "cache_read_input_tokens": 90_000}
    assert price("claude-haiku-5-5", more) == pytest.approx(5 * (cheap + 0.0001))


def test_spend_counts_every_transcript_once(tmp_path):
    meter = Meter(tmp_path)
    assert meter.spend() == {}
    say(tmp_path, "s", output_tokens=1_000_000)
    say(tmp_path, "sub", "claude-haiku-5-5", output_tokens=1_000_000)
    line = (tmp_path / "-work" / "s.jsonl").read_text()
    (tmp_path / "-work" / "s.jsonl").write_text(line * 3 + '{"type": "assistant", "mess')
    assert meter.spend() == {"claude-opus-5-6": 20.0, "claude-haiku-5-5": 0.5}
    say(tmp_path, "s2", "<synthetic>", output_tokens=1_000_000)
    say(tmp_path, "s3", output_tokens=1_000_000)
    assert meter.spend()["claude-opus-5-6"] == 40.0 and len(meter.spend()) == 2


def test_transcripts_are_not_trusted(tmp_path):
    (tmp_path / "a.jsonl").symlink_to("/etc/passwd")
    subprocess.run(["mkfifo", str(tmp_path / "b.jsonl")], check=True)
    (tmp_path / "c.jsonl").write_text('{"type": "assistant", "message": [1]}\n["assistant"]\n')
    assert Meter(tmp_path).spend() == {}
    with pytest.raises(OSError):
        read_untrusted(tmp_path / "b.jsonl", 10)


def window(used, ends, name="five_hour", **more):
    info = {"unifiedWindows": {name: {"utilization": used, "resetsAt": ends}}, **more}
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": info}) + "\n"


def test_hears_of_the_plans_limits_while_a_session_runs(tmp_path):
    now, log = 1000.0, tmp_path / "log"
    meter = Meter(tmp_path, clock=lambda: now)
    meter.listen(log)  # not there yet
    log.write_text(window(0.5, 2000) + window(0.4, 2000) + window(0.9, 9000, "seven_day")[:-9])
    meter.listen(log)
    assert (meter.used("five_hour"), meter.used("seven_day")) == (0.5, 0.0)
    log.write_text(log.read_text() + "\n" + window(0.81, 2000, isUsingOverage=True))
    meter.listen(log)
    assert meter.used("five_hour") == 0.81 and meter.paid_credits
    now = 2031.0  # the window has ended, and nobody has to say so
    assert meter.used("five_hour") == 0.0


# -- waiting -------------------------------------------------------------------------------------


def waited(tmp_path, command, act=lambda _: None, **watch):
    log = tmp_path / "log"
    with log.open("wb") as out, subprocess.Popen(["bash", "-c", command], stdout=out) as p:
        w = Watch(**watch)
        why = follow(p, w, [log], act, step=0.05)
        p.kill()
    return why, w


def test_follow(tmp_path):
    assert waited(tmp_path, "sleep 0.2")[0] == ""
    assert "more than 0.005 minutes" in waited(tmp_path, "sleep 9", minutes=0.005)[0]
    assert "said nothing" in waited(tmp_path, "echo a; sleep 9", quiet_minutes=0.005)[0]
    talks = "for i in 1 2 3 4 5 6; do echo $i; sleep 0.1; done"
    assert waited(tmp_path, talks, quiet_minutes=0.005)[0] == ""
    assert waited(tmp_path, "sleep 9", end=lambda: "money")[0] == "money"


def test_frozen_time_does_not_count(tmp_path):
    flag, calls = tmp_path / "STANDBY", []
    flag.touch()
    start = time.monotonic()

    def freeze():
        if time.monotonic() - start > 0.6:
            flag.unlink(missing_ok=True)
        return Standby(flag)()

    why, w = waited(tmp_path, "sleep 0.8", calls.append, freeze=freeze, minutes=0.007,
                    quiet_minutes=0.007)  # fmt: skip
    assert why == "" and calls == [True, False] and w.frozen > 0.4 > w.used - 0.1


# -- reports and git -----------------------------------------------------------------------------


def test_a_report_keeps_the_small_error_between_two_long_logs():
    logs = ["x\n" * 9000 + "end one", "TypeError: no", "y\n" * 9000 + "end two"]
    verdict = Verdict([Result(Check(str(i), "run"), Output(1, t)) for i, t in enumerate(logs)])
    text = verdict.report(3000)
    assert "TypeError: no" in text and "end one" in text and "end two" in text
    assert "/checks/1.log" in text and len(text) < 4000
    first = shorten("ok\n" * 900 + "ValueError: first\n" + "z\n" * 900 + "summary", 400)
    assert "ValueError: first" in first and first.endswith("summary") and len(first) <= 420


def test_nothing_in_work_runs_on_the_host(source, tmp_path, monkeypatch):
    """A model's .gitattributes could name a filter of the person who runs this."""
    config = tmp_path / "gitconfig"
    config.write_text(f'[filter "mine"]\n\tclean = "touch {tmp_path}/ran; cat"\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    base = git("rev-parse", "HEAD", cwd=source).strip()
    (tmp_path / "r").mkdir()
    repo = Repo.copy(source, tmp_path / "r", base, "b")
    (repo.work / ".gitattributes").write_text("* filter=mine\n")
    (repo.work / "x").write_text("x")
    nested = repo.work / "sub"
    nested.mkdir()
    git("init", "-q", cwd=nested)
    (nested / "y").write_text("y")
    (repo.work / ".git").mkdir()  # what the mount of the session's own git leaves behind
    repo.commit("one")
    repo.history(tmp_path / "own", base, "HEAD")
    repo.export("HEAD", tmp_path / "out")
    assert not (tmp_path / "ran").exists() and (tmp_path / "out" / "sub" / "y").is_file()
    assert not (nested / ".git").exists() and not (tmp_path / "out" / ".git").exists()


def test_remove_tree_does_not_follow_links(tmp_path):
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "file").touch()
    (tmp_path / "gone" / "locked").mkdir(parents=True)
    (tmp_path / "gone" / "link").symlink_to(keep)
    (tmp_path / "gone" / "locked" / "f").touch()
    (tmp_path / "gone" / "locked").chmod(0o500)
    (tmp_path / "link").symlink_to(keep)
    remove_tree(tmp_path / "gone")
    remove_tree(tmp_path / "link")
    assert (keep / "file").exists() and sorted(p.name for p in tmp_path.iterdir()) == ["keep"]
