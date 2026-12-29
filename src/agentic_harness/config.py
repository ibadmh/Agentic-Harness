"""Settings, in three layers: the packaged defaults, then this machine, then the project.

The machine's file (~/.agentic-harness/config.toml) holds what has nothing to do with a
project, such as the standby file and the container label. The project's harness.toml has the last
word.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

ROLES = ("planner", "tester", "builder", "escalation", "reviewer", "diagnoser", "writer", "scout")
PROVIDERS = {"claude", "ollama", "none"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Role:
    name: str
    provider: str
    model: str
    max_turns: int
    timeout_minutes: float
    effort: str = ""
    max_budget_usd: float = 0.0


@dataclass(frozen=True)
class Check:
    name: str
    run: str
    paths: tuple[str, ...] = ()  # run only when a changed file matches one; empty means always
    browser: bool = False  # uses a browser, so only one of these runs at a time


@dataclass(frozen=True)
class Acceptance:
    pattern: str
    run: str


@dataclass(frozen=True)
class Config:
    roles: dict[str, Role]
    ollama_url: str
    ollama_num_ctx: int
    retries: int
    review_rounds: int
    run_budget_usd: float
    outage_hours: float
    workers: int
    task_lines: int
    resume_below: int
    review_every: int
    pause_at_usage: float
    app_start: str
    app_url: str
    app_ready_seconds: float
    internet: str
    parallel_checks: int
    protect: tuple[str, ...]
    image: str
    memory: str
    cpus: float
    pids: int
    label: str
    allow_hosts: tuple[str, ...]
    setup: tuple[str, ...]
    setup_inputs: tuple[str, ...]
    checks: tuple[Check, ...]
    acceptance: tuple[Acceptance, ...]
    gate_timeout_minutes: float
    standby_file: Path | None


def _overlay(base: dict[str, Any], top: dict[str, Any], where: str = "") -> dict[str, Any]:
    out = dict(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            out[key] = _overlay(base[key], value, f"{where}{key}.")
        elif key not in base and f"{where}{key}" not in {"gate.checks", "gate.acceptance"}:
            # A misspelled setting would otherwise be ignored in silence.
            raise ConfigError(f"unknown setting: {where}{key}")
        else:
            out[key] = value
    return out


def parse(project: str, machine: str = "") -> Config:
    data = tomllib.loads(resources.files(__package__).joinpath("default.toml").read_text())
    for name, text in (("the machine's config.toml", machine), ("harness.toml", project)):
        try:
            data = _overlay(data, tomllib.loads(text))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{name} is not valid TOML: {e}") from e
    try:
        roles = {name: Role(name=name, **data["roles"][name]) for name in ROLES}
        gate, sandbox, limits = data["gate"], data["sandbox"], data["limits"]
        checks = tuple(
            Check(**{**c, "paths": tuple(c.get("paths", ()))}) for c in gate.get("checks", [])
        )
        acceptance = tuple(Acceptance(**a) for a in gate.get("acceptance", []))
    except TypeError as e:
        raise ConfigError(str(e)) from e
    names = [c.name for c in checks]
    if twice := {n for n in names if names.count(n) > 1}:  # their logs would overwrite each other
        raise ConfigError(f"gate.checks: more than one check is named {', '.join(sorted(twice))}")
    for role in roles.values():
        if role.provider not in PROVIDERS:
            raise ConfigError(f"roles.{role.name}: unknown provider {role.provider!r}")
        if role.name == "writer" and role.provider == "ollama":
            raise ConfigError("roles.writer: use 'claude' or 'none'")
        if role.name == "tester" and role.provider == "ollama":
            raise ConfigError("roles.tester: use 'claude' or 'none'")
        if role.name not in {"scout", "writer", "tester"} and role.provider != "claude":
            raise ConfigError(f"roles.{role.name}: only provider 'claude' works here")
        if role.name == "scout" and role.provider == "claude":
            raise ConfigError("roles.scout: use 'ollama' or 'none'")
    for rule in acceptance:
        if "{files}" not in rule.run:
            raise ConfigError(f"gate.acceptance {rule.pattern!r}: run must contain {{files}}")
    if sandbox["internet"] not in {"open", "allowlist"}:
        raise ConfigError("sandbox.internet: use 'open' or 'allowlist'")
    if bool(data["app"]["start"]) != bool(data["app"]["url"]):
        raise ConfigError("app: `start` and `url` belong together")
    if limits["workers"] < 1 or gate["parallel_checks"] < 1:
        raise ConfigError("limits.workers and gate.parallel_checks must be at least 1")
    if min(limits["task_lines"], limits["resume_below"]) < 0:
        raise ConfigError("limits.task_lines and limits.resume_below cannot be negative")
    standby = data["standby"]["file"]
    return Config(
        roles=roles,
        ollama_url=data["ollama"]["url"].rstrip("/"),
        ollama_num_ctx=data["ollama"]["num_ctx"],
        retries=limits["retries"],
        review_rounds=limits["review_rounds"],
        run_budget_usd=limits["run_budget_usd"],
        outage_hours=limits["outage_hours"],
        workers=limits["workers"],
        task_lines=limits["task_lines"],
        resume_below=limits["resume_below"],
        review_every=limits["review_every"],
        pause_at_usage=limits["pause_at_usage"],
        app_start=data["app"]["start"],
        app_url=data["app"]["url"],
        app_ready_seconds=data["app"]["ready_seconds"],
        internet=sandbox["internet"],
        parallel_checks=gate["parallel_checks"],
        protect=tuple(gate["protect"]),
        image=sandbox["image"],
        memory=sandbox["memory"],
        cpus=sandbox["cpus"],
        pids=sandbox["pids"],
        label=sandbox["label"],
        allow_hosts=tuple(sandbox["allow_hosts"]),
        setup=tuple(gate["setup"]),
        setup_inputs=tuple(gate["setup_inputs"]),
        checks=checks,
        acceptance=acceptance,
        gate_timeout_minutes=gate["timeout_minutes"],
        standby_file=Path(standby).expanduser() if standby else None,
    )
