"""Running the project's own app, so that it can be used in a real browser.

A task's browser cases are Playwright tests. The gate runs them with the app started beside them,
in one container without a network, and wants a screenshot of each case as proof that it ran.
"""

from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import stat
from pathlib import Path

from .config import Config
from .state import Task

VERSION = "1.66.1"  # of Playwright, as in docker/Dockerfile
NOT_READY = 99  # the exit code when the app never answered, so no test ran
SHOTS = (".harness", "shots")  # inside the project; never committed
PNG = b"\x89PNG\r\n\x1a\n"
SHOT_BYTES = 5_000_000

# The app gets a session of its own (setsid), so that all its children can be stopped with it.
WRAP = """\
url=@URL@ start=@START@ limit=@LIMIT@
log=$(mktemp)
ask() { curl -ksS -m 10 --noproxy '*' -o /dev/null -w '%{http_code}' "$url" 2>&1; }
oom() { grep -s '^oom_kill ' /sys/fs/cgroup/memory.events.local; }
fail() {
  printf 'THE APP DID NOT START, so nothing was tested: %s\\nIts log ends with:\\n' "$1"
  tail -n 60 "$log"
  exit @NOT_READY@
}
ask >"$log"
case $? in
  6|7) ;;  # nothing is listening there yet
  *) fail "$url is already in use" ;;
esac
setsid bash -c "$start" >"$log" 2>&1 </dev/null &
app=$!
stop() {
  kill -- -$app
  for _ in $(seq 20); do kill -0 -- -$app || break; sleep 0.2; done
  kill -9 -- -$app
} 2>/dev/null
trap stop EXIT
trap 'exit 143' TERM INT
until answer=$(ask) && [ "$answer" -lt 500 ]; do
  kill -0 $app 2>/dev/null || { wait $app; fail "\\`$start\\` ended with exit code $?"; }
  [ $SECONDS -lt $limit ] || fail "no good answer from $url in $limit seconds (last: $answer)"
  sleep 0.3
done
before=$(oom)
bash -c @COMMAND@
code=$?
if [ $code != 0 ]; then
  if [ "$(oom)" != "$before" ]; then
    echo 'OUT OF MEMORY: the container reached its memory limit and a process was killed.'
    code=137
  fi
  kill -0 $app 2>/dev/null || echo 'THE APP STOPPED while the command ran.'
  echo 'The end of the log of the app:'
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
    return re.sub(r"@([A-Z_]+)@", lambda m: values[m[1]], WRAP)


def browser_cases(task: Task) -> list[str]:
    return [c.id for c in task.cases if c.how == "browser"]


def for_task(cfg: Config, task: Task, command: str) -> str:
    """The command as the gate should run it: beside the app when the task has a browser case."""
    return wrap(cfg, command) if cfg.app_start and browser_cases(task) else command


def notes(cfg: Config, task: Task) -> str:
    """What a session is told about the app and the browser. Empty when there is no app."""
    ids = browser_cases(task)
    if not cfg.app_start or not ids:
        return ""
    folder = f"/work/{'/'.join(SHOTS)}"
    return f"""\
Cases to prove in a real browser: {", ".join(ids)}. The app is served at {cfg.app_url}
- Start it with `({cfg.app_start}) >/tmp/app.log 2>&1 &`, and stop it when you are done.
- Each of these cases is a Playwright test with the case's id in its title. As its last step it \
saves a screenshot: {", ".join(f"{folder}/{i}.png" for i in ids)}.
- The test uses the address above and does not start the app: the harness does that. It fails on \
a `pageerror`, and uses a viewport of 390x844 where the case is about phones.
- Playwright {VERSION} and its Chromium are installed (`playwright test`); a project's own copy \
must be that version.
- Before you finish building, try each case by hand: `playwright-cli open {cfg.app_url}`, \
`snapshot` (gives refs such as e3), `click e3`, `fill e5 "text"`, `press Enter`, `resize 390 844`, \
`console`, `screenshot --filename=/tmp/a.png`, `close`, each after `playwright-cli`.
- Delete `test-results/` and `.playwright-cli/` afterwards."""


def clear_shots(work: Path, run_dir: Path, task: Task) -> None:
    """Remove screenshots from before, so that they cannot stand in for a test that did not run."""
    shutil.rmtree(run_dir / "shots" / task.id, ignore_errors=True)
    path = work
    for name in SHOTS:
        path = path / name
        if path.is_symlink():
            path.unlink()
            return
    shutil.rmtree(path, ignore_errors=True)


def collect_shots(work: Path, run_dir: Path, task: Task) -> list[str]:
    """Copy the screenshots of the browser cases to the run. Returns the cases without one here.

    When a task's tests run in several folders, a case is missing if it is missing in all of them.
    """
    saved = run_dir / "shots" / task.id
    missing = []
    for ident in browser_cases(task):
        shot = _read_shot(work, ident)
        if shot is None:
            missing.append(ident)
            continue
        saved.mkdir(parents=True, exist_ok=True)
        new = saved / f"{ident}.png.new"  # swapped in, since the dashboard may be reading
        new.write_bytes(shot)
        new.replace(saved / f"{ident}.png")
    return missing


def _read_shot(work: Path, ident: str) -> bytes | None:
    """A container made these files, so no step of the way may be a link."""
    if not re.fullmatch(r"[\w-][\w.-]*", ident):
        return None
    folder = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in SHOTS:
            inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner
        fd = os.open(f"{ident}.png", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = f.read(SHOT_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(folder)
    return data if data.startswith(PNG) and len(data) <= SHOT_BYTES else None
