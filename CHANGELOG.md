# Changelog

Each release is a new version of the harness and adds one capability.

## 0.2.0 (unreleased): parallel, watchable, browser-tested

Tested with simulated models, and with real ones on one small tool, one task at a time. Not yet on a large project, and not yet with several real tasks at once.

New:

- Independent tasks can be built at the same time (`limits.workers`), each by a child run with its own copy of the repo. Finished work is merged one task at a time and checked again.
- `dashboard`: a live, view-only web page on this machine.
- Test cases: a design must list them, every case belongs to a task, and its id must appear in the tests.
- Browser tests in Chromium, for projects that fill in `[app]`.
- Sessions can read public websites (`sandbox.internet = "open"`, the new default). Every host is logged, and private addresses are refused. `"allowlist"` brings the old behaviour back.
- The Claude sign-in stays in a gateway outside the containers. Sessions see only a placeholder.
- One Discord alert, with a diagnosis, when a task is given up. `set-webhook` sets it up.
- `scout` shows how much the local model was used.
- `adopt` takes your own fix as the result of a given-up task, if the checks pass.
- `approve --budget` raises a run's spending cap.
- `evals/`: three small designs with hidden tests, to compare this version with 0.1 and with plain Claude Code.
- The report shows cost per role, failed checks, review findings, test cases and the hosts that were contacted.

Fixed:

- A container could make the harness delete files outside its folder through a link, or start the git filters of the person who runs it through a `.gitattributes` file. Both are in 0.1.
- A session cannot change the installed packages in `/deps` that check its work.
- A container could reach services of the host through the address of its Docker network.
- A stray `ANTHROPIC_API_KEY` in the shell no longer replaces a stored plan sign-in.
- `approve` says that the cap must be raised, instead of letting the run pause again at once. It no longer drops the review's findings.
- `sign-in` keeps the other lines of the credentials file.
- New tests must fail before the build, and the project's older tests and `conftest.py` are protected.
- Checks can run side by side, and one that failed at the start counts again once it passes.
- Sessions that were cut off are counted in the cost, and a run waits before it reaches the plan's 5-hour limit.
- The review runs every 12 tasks, and remembers earlier findings.

Fewer tokens:

- A disputed test is corrected after two failed tries instead of four.
- A task whose file list names an older test may change it, and silent edits to older tests count as a dispute.
- The builder leaves the full test suites to the harness.
- The correction can include an older task's test that forbids what the new task has to add.

## 0.1.0 (2026-12-24)

- Plan, test, build, check, commit and review, one task at a time.
- Runs are saved after every step and continue after a restart.
- Containers without git access, behind an allowlist proxy; checks run with no network.
- A local model in Ollama as a read-only scout, which Claude asks with a `scout` command.
- Standby file, spending cap, and waiting for usage limits to reset. A run pauses if it sees paid usage credits used.
- Runs as a background service.
