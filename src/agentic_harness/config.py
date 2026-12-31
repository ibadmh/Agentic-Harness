"""Settings, in three layers: the packaged defaults, then this machine, then the project.

The machine's file (~/.agentic-harness/config.toml) holds what has nothing to do with a
project, such as the standby file and the container label. The project's harness.toml has the last
word.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Role:
    model: str
    effort: str


@dataclass(frozen=True)
class Writer(Role):
    context: int
    max_turns: int


@dataclass(frozen=True)
class Check:
    name: str
    run: str


@dataclass(frozen=True)
class Config:
    lead: Role
    writer: Writer
    reviewer: Role
    budget_usd: float
    repairs: int
    reviews: int
    pause_at_usage: float
    stop_at_week: float
    quiet_minutes: float
    outage_hours: float
    image: str
    memory: str
    cpus: float
    pids: int
    label: str
    internet: str
    allow_hosts: tuple[str, ...]
    setup: tuple[str, ...]
    checks: tuple[Check, ...]
    timeout_minutes: float
    protect: tuple[str, ...]
    standby_file: Path | None


def _overlay(base: dict[str, Any], top: dict[str, Any], where: str = "") -> dict[str, Any]:
    out = dict(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            out[key] = _overlay(base[key], value, f"{where}{key}.")
        elif key not in base and f"{where}{key}" != "gate.checks":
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
    gate, sandbox, limits = data["gate"], dict(data["sandbox"]), data["limits"]
    standby = data["standby"]["file"]
    try:
        cfg = Config(
            lead=Role(**data["lead"]),
            writer=Writer(**data["writer"]),
            reviewer=Role(**data["reviewer"]),
            **limits,
            **{**sandbox, "allow_hosts": tuple(sandbox["allow_hosts"])},
            setup=tuple(gate["setup"]),
            checks=tuple(Check(**c) for c in gate.get("checks", [])),
            timeout_minutes=gate["timeout_minutes"],
            protect=tuple(gate["protect"]),
            standby_file=Path(standby).expanduser() if standby else None,
        )
    except TypeError as e:
        raise ConfigError(str(e)) from e
    names = [c.name for c in cfg.checks]
    if len(set(names)) < len(names):  # their logs would overwrite each other
        raise ConfigError("gate.checks: two checks have the same name")
    if any(not n or n in {".", "..", "setup"} or "/" in n for n in names):  # it names a log file
        raise ConfigError("gate.checks: a name cannot be empty, 'setup' or a path")
    if cfg.internet not in {"open", "allowlist"}:
        raise ConfigError("sandbox.internet: use 'open' or 'allowlist'")
    if cfg.writer.context < 100_000:  # Claude Code takes no less
        raise ConfigError("writer.context must be at least 100000")
    return cfg


def memory(cfg: Config) -> str:
    if cfg.memory:
        return cfg.memory
    return f"{os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') * 3 // 4 >> 20}m"
