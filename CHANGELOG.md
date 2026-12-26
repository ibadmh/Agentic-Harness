# Changelog

Each release is a new version of the harness and adds one capability.

## 0.2.0 (unreleased): fewer tokens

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
