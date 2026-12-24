# agentic-harness

A small harness for software engineering agents. Give it a design, for a whole system or for one feature. It splits the work into tasks, builds them one at a time in a container, and lets ordinary code decide what passes. You get back a branch and a report.

Version 0.1 is an early release: the loop is tested against simulated models and real containers, and has not yet finished a large project.

## How a run works

```
your design -> plan (Opus) -> you approve
                                  |
   .------------------------------'
   v
 tests (Opus) -> build (Sonnet) -> check (plain code) -> commit -> next task
                     ^                  |
                     '------ fails -----'   3 retries, then one try by Opus,
                                            then the task is left for you

 all tasks done -> review (Opus) -> blocking findings become tasks, once -> branch + report
```

A local model in [Ollama](https://ollama.com) acts as a scout: it answers search questions that Claude asks with a `scout` command while it works, and shortens long logs. That way the paid models read less. It never edits code, and runs work without it.

## The ideas behind it

- **One task, one fresh session.** Long conversations drift. Every session starts empty and gets the same short packet: project rules, goal, task, relevant files, recent progress, and the last failure.
- **State lives in files and git.** If the machine restarts, a run continues from the last commit.
- **Code has the last word.** The tests are written before the feature and restored before every check, so a builder cannot pass by weakening them.
- **Models work in a box.** The container sees a copy of the files, without the git history. It reaches Claude and the package registries, and nothing else. Checks run with no network at all.
- **Nothing is merged or pushed.** The result is a new branch in your local repo.

## Set up

You need Linux or WSL2, Docker, [uv](https://docs.astral.sh/uv/) and a Claude sign-in. Ollama is optional.

```bash
uv tool install git+https://github.com/ibadmh/Agentic-Harness
agentic-harness build-image
agentic-harness sign-in    # opens a link to sign in with a Claude plan
agentic-harness doctor
```

An API key works too: put `ANTHROPIC_API_KEY=...` in `~/.agentic-harness/credentials` and run `chmod 600` on it. A plan's token uses that plan's limits; a key is billed separately. When a plan's limit is reached, the run waits and continues by itself after the reset. If it notices paid usage credits being used, it pauses, but the session that started using them has then already finished. To rule that out, turn usage credits off in your Claude settings.

## Use it

```bash
agentic-harness init ~/code/my-app          # writes harness.toml; edit it for your project
agentic-harness plan ~/code/my-app --design design.md
agentic-harness approve                     # after reading the plan
agentic-harness work                        # runs until everything is done
agentic-harness status
```

If a run pauses, for example because it reached its spending cap, `agentic-harness status` says why and `agentic-harness approve` followed by `work` continues it. To have runs survive a reboot, run `agentic-harness work --forever` as a service; there is an example in [`examples/agentic-harness.service`](examples/agentic-harness.service).

## Settings

Your project's `harness.toml` overrides [`default.toml`](src/agentic_harness/default.toml). Settings about your machine, such as the standby file, go in `~/.agentic-harness/config.toml`. To try another model for a role, change one line:

```toml
[roles.builder]
model = "claude-haiku-5-5"
```

Spending caps use Claude Code's own estimate at API prices, and a session can go slightly past its cap.

## Limits of this version

- One run and one container at a time.
- Tasks must be provable by commands that need no network and no GPU.
- The builder's sign-in token is inside its container. The proxy limits where it could be sent, but do not point the harness at code you do not trust.
- A local model can only be the scout. It searches; it does not write code.

## Read the code

Start with [`engine.py`](src/agentic_harness/engine.py), the state machine. Then [`context.py`](src/agentic_harness/context.py) (what a session is told), [`gate.py`](src/agentic_harness/gate.py) (what counts as passing), [`sandbox.py`](src/agentic_harness/sandbox.py) (the box), and [`state.py`](src/agentic_harness/state.py) (what is saved).
