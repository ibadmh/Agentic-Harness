# agentic-harness

A small harness for software engineering agents. Give it a design, for a whole system or for one feature. It splits the work into tasks, builds them in containers, several at a time if you like, and lets ordinary code decide what passes. You get back a branch and a report.

**What has been tried.** Version 0.1 finished one real project: 85 tasks in 48 hours, for about $102 at API prices, with three interruptions and some repairs to the harness along the way. That is one project on one PC. What is new in 0.2 (parallel tasks, the dashboard, open internet, browser tests, alerts, adopt) is mostly tested with simulated models. With real ones it has built one small tool so far, one task at a time: 9 tasks in 16 minutes, for about $3. It has not yet built a large project, or several tasks at once with real models. On that tool plain Claude Code did equally well in a third of the time and for a third of the cost, so do not use the harness for something that one session can finish. Whether it pays off on larger work is not measured yet; [evals/](evals/README.md) is there to find out.

## How a run works

```
your design, with test cases -> plan (Opus) -> you approve
                                  |
   .------------------------------'
   v
 tests -> build (both Sonnet) -> check (plain code) -> commit -> next task
                     ^                  |
                     '------ fails -----'   3 retries, then one try by Opus,
                                            then the task is left for you

 every 12 tasks, and at the end: review (Opus) -> blocking findings become tasks
 all done -> branch + report
```

With `workers = 3`, up to three tasks that do not depend on each other are built at the same time. Each is a child run: the harness calling itself, with its own copy of the repo and its own containers. Finished work joins the main line one task at a time and is checked again there. A conflict goes back to the child once.

A local model in [Ollama](https://ollama.com) acts as a scout: it answers search questions that Claude asks with a `scout` command while it works, and shortens long logs. That way the paid models read less. It never edits code, and runs work without it.

## The ideas behind it

- **One task, one fresh session.** Long conversations drift. Every session starts empty and gets the same short packet: project rules, goal, task, recent progress, and the last failure.
- **State lives in files and git.** If the machine restarts, a run continues from the last commit.
- **Code has the last word.** A task's tests are written before its code and must fail first. They are put back before every check, and so are the project's older tests and `conftest.py`, unless the plan you approved lets the task change them. A builder can still write code that only satisfies the tests, so good test cases matter.
- **Models work in a box.** The container sees a copy of the files, without the git history. It never holds your Claude sign-in: a small gateway outside it adds that to each request. Its only other way out is a proxy that logs every host and refuses your home network. Checks run with no network at all.
- **Nothing is merged or pushed.** The result is a new branch in your local repo.

## Set up

You need Linux or WSL2, Docker 28 or newer, [uv](https://docs.astral.sh/uv/) and a Claude sign-in. Ollama is optional.

```bash
uv tool install git+https://github.com/ibadmh/Agentic-Harness
agentic-harness build-image
agentic-harness sign-in    # opens a link to sign in with a Claude plan
agentic-harness set-webhook    # optional: alerts in a Discord channel
agentic-harness doctor
```

An API key works too: put `ANTHROPIC_API_KEY=...` in `~/.agentic-harness/credentials` and run `chmod 600` on it. A plan's token uses that plan's limits; a key is billed per token. If both are there, the plan's token is used, and the harness says so when it uses a key. When a plan's limit is reached, the run waits and continues by itself after the reset. If it notices paid usage credits being used, it pauses, but the session that started using them has then already finished. To rule that out, turn usage credits off in your Claude settings.

## Use it

```bash
agentic-harness init ~/code/my-app          # writes harness.toml and design.md; edit both
agentic-harness plan ~/code/my-app --design ~/code/my-app/design.md
agentic-harness approve                     # after reading the plan
agentic-harness work                        # runs until everything is done
agentic-harness status                      # tasks, cost per role, failures, findings
agentic-harness dashboard                   # the same live, at http://127.0.0.1:8765
agentic-harness scout                       # how much the local model was used
```

**Test cases.** A design needs a table of test cases: what you do, what should happen, and whether a unit test, an API call or a browser shows it. `init` writes an example. `plan` stops without one before it costs anything, unless you add `--no-cases`. Every case must belong to a task, and its id must appear in that task's tests.

**When a run pauses**, `status` says why, and `approve` followed by `work` continues it. A run that reached its spending cap needs a higher one: `agentic-harness approve <run> --budget 200`. The number is the total for the run, not an addition.

**When a task is given up** (after 5 failed tries), the other tasks carry on. You get one alert with a diagnosis, if you set up a webhook. The alert contains details of your project, and Discord receives them. Then either:

- run `approve` again, which gives the task a fresh set of tries, or
- fix it yourself and hand it in: `agentic-harness adopt <run> <task> <commit or branch>`. It takes over everything on your branch that the run does not have, and only if the checks pass. The task's own tests were removed when it was given up, so your commit should bring tests. `agentic-harness deliver <run>` first gives you the run's code to branch from. Stop the background service while you do this.

**To survive a reboot**, run `agentic-harness work --forever` as a service; there is an example in [`examples/agentic-harness.service`](examples/agentic-harness.service).

## Settings

Your project's `harness.toml` overrides [`default.toml`](src/agentic_harness/default.toml). Settings about your machine, such as the standby file, go in `~/.agentic-harness/config.toml`. To try another model for a role, change one line:

```toml
[roles.builder]
model = "claude-haiku-5-5"
```

Spending caps use Claude Code's own estimate at API prices, and a session can go slightly past its cap. A session that was cut off is counted with an estimate.

| Setting | What it does |
|---|---|
| `limits.workers` | Tasks built at the same time. Each needs memory for its own container, 2 GB by default. |
| `gate.parallel_checks` | Checks that run at the same time. |
| `paths` of a check | Skips that check when a task changed no such file. |
| `[app]` | How to start your app and its address, so that cases can be tested in a real browser (Chromium). |
| `sandbox.internet` | `"open"` (default) or `"allowlist"`. |

**Open internet has a risk.** With `"open"`, sessions can read any public website. Every host is logged in the run's `logs/network.jsonl`, and private addresses are refused. But a malicious page could talk a model into sending your code somewhere, and the public address of your own router cannot be recognised. Set `"allowlist"` for private projects: then only the hosts in `sandbox.allow_hosts` can be reached. Installing packages always uses that list, so a private package mirror on a home network does not work.

**Browser tests** use the Playwright 1.66.1 that is in the image. If your project has its own copy, it must be that version, or set `executablePath` to `/opt/browsers/chromium`.

## Limits of this version

- One run at a time. Three workers use a plan's 5-hour window about three times as fast, so that window can become the limit.
- Tasks must be provable by commands that need no network and no GPU.
- Do not point the harness at code you do not trust. Containers and the proxy limit the damage that a model can do, but they are not made for hostile repos, and a project's `harness.toml` can change the sandbox settings.
- The dashboard only shows; it changes nothing. It answers this machine only.
- A local model can only be the scout. It searches; it does not write code.

## Read the code

Start with [`engine.py`](src/agentic_harness/engine.py), the state machine, and [`attempts.py`](src/agentic_harness/attempts.py), one task from start to finish. Then [`context.py`](src/agentic_harness/context.py) (what a session is told), [`gate.py`](src/agentic_harness/gate.py) (what counts as passing), [`sandbox.py`](src/agentic_harness/sandbox.py) (the box), and [`state.py`](src/agentic_harness/state.py) (what is saved).
