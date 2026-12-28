"""Running the project's own app, so that it can be used in a real browser.

A task's browser cases are Playwright tests. The gate runs them with the app started beside them,
in one container without a network, and wants a screenshot of each case as proof that it ran.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shlex
import shutil
import stat
from pathlib import Path

from .config import Config
from .state import Task

NOT_READY = 99  # the exit code when the app never answered, so no test ran
SHOTS = (".harness", "shots")  # inside the project; never committed
PNG = b"\x89PNG\r\n\x1a\n"
SHOT_BYTES = 5_000_000

# The app gets a session of its own (setsid), so that all its children can be stopped with it.
WRAP = """\
log=$(mktemp)
ask() { curl -ksS -m 10 --noproxy '*' -o /dev/null -w '%{http_code}' URL 2>&1; }
oom() { grep -s '^oom_kill ' /sys/fs/cgroup/memory.events; }
fail() {
  printf 'THE APP DID NOT START, so nothing was tested: %s\\nIts log ends with:\\n' "$1"
  tail -n 60 "$log"
  exit NOT_READY
}
ask >"$log"
case $? in
  6|7) ;;  # nothing is listening there yet
  *) fail "URL is already in use" ;;
esac
setsid bash -c START >"$log" 2>&1 </dev/null &
app=$!
stop() {
  kill -- -$app
  for _ in $(seq 20); do kill -0 -- -$app || break; sleep 0.2; done
  kill -9 -- -$app
} 2>/dev/null
trap stop EXIT
trap 'exit 143' TERM INT
until answer=$(ask) && [ "$answer" -lt 500 ]; do
  kill -0 $app 2>/dev/null || { wait $app; fail "START ended with exit code $?"; }
  [ $SECONDS -lt LIMIT ] || fail "no good answer from URL in LIMIT seconds (last: $answer)"
  sleep 0.3
done
before=$(oom)
bash -c COMMAND
code=$?
if [ $code != 0 ]; then
  if [ "$(oom)" != "$before" ]; then
    echo 'OUT OF MEMORY: the container reached its memory limit and a process was killed.'
    code=137
  fi
  kill -0 $app 2>/dev/null || echo 'THE APP STOPPED while the command ran.'
  printf 'The end of the log of the app:\\n'
  tail -n 30 "$log"
fi
exit $code
"""


def wrap(cfg: Config, command: str) -> str:
    """The shell script that starts the app, waits for it, runs the command and stops the app."""
    values = {
        "START": shlex.quote(cfg.app_start),
        "URL": shlex.quote(cfg.app_url),
        "LIMIT": str(math.ceil(cfg.app_ready_seconds)),
        "NOT_READY": str(NOT_READY),
        "COMMAND": shlex.quote(command),
    }
    return re.sub(r"\b(START|URL|LIMIT|NOT_READY|COMMAND)\b", lambda m: values[m[1]], WRAP)


def browser_cases(task: Task) -> list[str]:
    return [c.id for c in task.cases if c.how == "browser"]


def for_task(cfg: Config, task: Task, command: str) -> str:
    """The command as the gate should run it: beside the app when the task has a browser case."""
    return wrap(cfg, command) if cfg.app_start and browser_cases(task) else command


def notes(cfg: Config, task: Task) -> str:
    """What a session is told about the app and the browser. Empty when there is no app."""
    raise NotImplementedError


def clear_shots(work: Path) -> None:
    raise NotImplementedError


def collect_shots(work: Path, run_dir: Path, task: Task) -> list[str]:
    raise NotImplementedError
