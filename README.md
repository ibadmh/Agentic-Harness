# agentic-harness

Give it a brief and a repo, and come back to a branch that passes your own checks.

One strong model leads and many quick, cheap ones type. The harness is the small part around them that they cannot do for themselves: it keeps them in a box, brings them back after a cut-off, watches the money, and has the last word on when it is done.

## How a run works

```
your brief -> build (Opus leads, Haiku writers type) -> check (your commands) -> review (fresh Opus) -> branch + report
                ^                                          |                         |
                '------------ what failed -----------------+---- what it found ------'
```

- **One long session leads.** It plans, briefs the writers, runs the tests and repairs. It manages its own context, and does that well.
- **Your commands decide.** They run on a fresh copy with only the committed files, after a new install, with no network. What fails goes back to the same session.
- **A reviewer looks once with fresh eyes**, in a copy where it can run everything. Blocking findings go back to the lead.
- **Nothing is merged or pushed.** You get a new branch in your local repo, and a report.

## Do you need it?

If you sit beside it and answer questions, plain Claude Code with a Haiku subagent does the same work with less setup. The harness did not make the models better in our tests. It is for work that you want to leave alone:

| | Claude Code by hand | This harness |
|---|---|---|
| Permission prompts | you answer them, or trust it with your machine | none: it can only touch a copy, in a container |
| The plan's limit, a restart, a lost connection | you come back and type "go on" | it waits and goes on |
| "All tests pass" | the model says so | your commands said so, on a fresh copy |
| Money | you watch it | a cap, and it freezes before the 5-hour limit |
| What is left afterwards | a conversation | a branch, a report and a log |

## Set up

You need Linux or WSL2, Docker 28, [uv](https://docs.astral.sh/uv/) and a Claude sign-in.

```bash
uv tool install git+https://github.com/ibadmh/Agentic-Harness
agentic-harness build-image
agentic-harness sign-in      # opens a link to sign in with a Claude plan
agentic-harness doctor
agentic-harness set-webhook  # optional: tells a Discord channel when a run ends
```

An API key works too: put `ANTHROPIC_API_KEY=...` in `~/.agentic-harness/credentials` and run `chmod 600` on it. A plan's token uses that plan's limits; a key is billed separately.

## Use it

```bash
agentic-harness init ~/code/my-app                    # writes harness.toml; name your checks in it
agentic-harness build ~/code/my-app brief.md spec.md  # runs until it is done
agentic-harness status                                # the lead's own notes, the cost, the checks
```

Then try what it built, and say what you want changed. The same session goes on:

```bash
agentic-harness resume <run> --say "Search has to list the closest room first."
```

| When | What to do |
|---|---|
| It was stopped, by Ctrl+C or a reboot | `agentic-harness resume`. As a service: [`examples/agentic-harness.service`](examples/agentic-harness.service) |
| It paused | `status` says why. `agentic-harness resume <run>`, with `--budget 150` if it reached its cap |
| It ended with failing checks | The branch is there all the same. `agentic-harness resume <run>` tries again |

**A good brief** says what people can do with the result, what must never happen, and how you would test it. The checks in `harness.toml` matter as much: whatever they do not run, nobody has proven. If the project has a browser suite, name it there.

## Settings

Your project's `harness.toml` overrides [`default.toml`](src/agentic_harness/default.toml). Settings about your machine, such as the standby file, go in `~/.agentic-harness/config.toml`.

| Setting | What it does |
|---|---|
| `lead.model`, `writer.model`, `reviewer.model` | Who does what. `writer.model = ""` has the lead type everything |
| `writer.context` | Claude Code compacts a writer about 33,000 tokens before this. With 130,000 it stays under 100,000, where Haiku becomes five times as dear |
| `limits.budget_usd` | The run pauses here. An estimate at API prices, also on a plan |
| `limits.repairs`, `limits.reviews` | How often work goes back to the lead. `reviews = 0` skips the review |
| `limits.pause_at_usage`, `limits.stop_at_week` | Shares of the plan's 5-hour window and week |

## What keeps it safe

- The container sees a copy of the files, never your repo, your history or your home folder.
- It can reach public websites, all logged, and nothing on your machine or network. The checks reach nothing at all.
- Your sign-in stays outside. A gateway adds it to requests to Claude.
- What a container wrote is never run on the host, and never read through a link.

## Limits

- One run at a time, for one plan and one machine.
- The checks need commands that work without a network and without a graphics card.
- Tests that the lead wrote are its own view of the brief. The report names older tests that were changed; look at those, and try the app.
- The repairs after the last review are checked by your commands, but not reviewed again.

## Read the code

Start with [`engine.py`](src/agentic_harness/engine.py), the loop. Then [`gate.py`](src/agentic_harness/gate.py) (what counts as passing), [`claude.py`](src/agentic_harness/claude.py) (one session), [`meter.py`](src/agentic_harness/meter.py) (money and limits), [`sandbox.py`](src/agentic_harness/sandbox.py) and [`network.py`](src/agentic_harness/network.py) (the box). The prompts are in [`prompts/`](src/agentic_harness/prompts).

[`evals/`](evals/README.md) compares this version with older ones and with a single session, on designs with hidden tests.
