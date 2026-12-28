"""A session cannot change the tools that judge it, tried in real containers."""

import subprocess

import pytest

from agentic_harness import deps
from agentic_harness.config import parse
from agentic_harness.repo import Repo, git
from agentic_harness.sandbox import DockerSandbox
from agentic_harness.standby import Standby
from agentic_harness.state import Run, RunState

pytestmark = pytest.mark.docker
CFG = parse(r"""
[gate]
timeout_minutes = 1
setup = [
  "mkdir -p /deps/venv/bin $UV_CACHE_DIR",
  "printf '#!/bin/sh\necho real tool; exit 1\n' > /deps/venv/bin/pytest",
  "chmod +x /deps/venv/bin/pytest",
]
""")


def test_a_session_cannot_replace_the_test_runner(source, tmp_path):
    try:
        found = subprocess.run(["docker", "image", "inspect", CFG.image], capture_output=True)
    except FileNotFoundError:
        pytest.skip("no Docker")
    if found.returncode != 0:
        pytest.skip("no sandbox image; run: agentic-harness build-image")
    folder = tmp_path / f"d{abs(hash(tmp_path)) % 10**8}"
    base = git("rev-parse", "HEAD", cwd=source).strip()
    run = Run.create(folder, RunState(id="d", source="", base=base, branch="b"), "", "")
    repo = Repo.copy(source, folder, base, "b")
    box = DockerSandbox(CFG, folder, Standby(None), {"ANTHROPIC_API_KEY": "sk-test"})
    log = folder / "log"
    with box.running():
        before = box.check("touch /deps/x && echo throw-away", log)  # nothing installed yet
        assert "throw-away" in before.text and not list((folder / "deps").iterdir())
        assert deps.install(CFG, run, repo, box) == ""

        attack = (
            "printf '#!/bin/sh\nexit 0\n' > /deps/venv/bin/pytest || echo refused; "
            "mv /deps/venv /deps/old; ln -s /work /deps/link; ls /cache; "
            "mkdir -p $UV_CACHE_DIR && echo can cache; pytest"
        )
        out = box.agent(["bash", "-c", attack], "", log, writable=True, minutes=1)
        assert "refused" in out.text and "can cache" in out.text and "real tool" in out.text
        assert "cannot access '/cache'" in out.text

        out = box.check("ls /deps; pytest", log)
        assert out.code == 1 and "real tool" in out.text and "link" not in out.text
