"""One configuration for Paseo authors, Harbor trials and data quality."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

DEFAULT_MODEL = "deepseek-v4.1-flash-1017"
DEFAULT_UNPARSED_TOOL_CALL_PATTERNS = (r"^\s*<tool_call>", r"^\s*<\|tool_call",
                                     r'^\s*\{\s*"name"\s*:\s*"[^"]+"\s*,\s*"arguments"')
# Harbor lint rules that replace TrajEvo's own isolation checks; they cannot be ignored.
ISOLATION_LINT_RULES = frozenset({
    "invalid-task-config", "invalid-task-files", "shared-verifier", "compose-privileged",
    "compose-additional-capabilities", "compose-writable-bind-mount", "compose-external-bind-mount",
    "compose-symlink-bind-mount"})


class ConfigError(ValueError):
    pass


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Endpoint(Settings):
    upstream: str
    api_key: SecretStr | None = None
    auth_header: Literal["both", "bearer", "x-api-key"] = "both"


# The desk agent talks to the operator; the rest produce and evaluate tasks inside runs.
ROLES = ("desk", "analysis", "author", "solver", "user", "judge")


class Role(Settings):
    harness: Literal["claude-code", "codex", "terminus-2"] = "claude-code"
    model: str | None = None
    endpoint: str = "main"
    options: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_env(self) -> Role:
        env = self.options.get("env", {})
        if not isinstance(env, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)) or
                not isinstance(v, str) or "\n" in v or "\r" in v for k, v in env.items()):
            raise ValueError("options.env requires environment names and single-line string values")
        return self


class PaseoSettings(Settings):
    command: list[str] = Field(default_factory=lambda: ["paseo"], min_length=1)
    home: str | None = None
    image: str = "trajevo-author:0.15.0"
    listen_host: str = "127.0.0.1"
    port: int = Field(default=0, ge=0, le=65535)
    mode: str | None = None
    timeout_s: float | None = Field(default=None, gt=0)
    poll_s: float = Field(default=1, gt=0)
    max_authors: int = Field(default=4, ge=1)  # author containers running at once; other scenes wait
    max_runs: int = Field(default=1, ge=1)  # runs producing at once: the limits above are per run, the machine is shared


class HarborSettings(Settings):
    command: list[str] = Field(default_factory=lambda: ["harbor"], min_length=1)
    version: str = "0.25.0"
    gateway_host: str = "host.docker.internal"
    environment: dict[str, Any] = Field(default_factory=lambda: {"type": "docker"})
    concurrency: int = Field(default=2, ge=1)  # evaluations, and so Harbor environments, per author at once
    attempts: int = Field(default=1, ge=1)
    retries: int = Field(default=1, ge=0)
    timeout_s: float | None = Field(default=None, gt=0)
    approved_images: list[str] = Field(default_factory=lambda: ["trajevo-runtime:24.04"])
    lint_ignore: list[str] = Field(default_factory=list)
    review: bool = True
    review_rubric: str | None = None
    review_ignore: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def keep_isolation_rules(self) -> HarborSettings:
        if protected := sorted(set(self.lint_ignore) & ISOLATION_LINT_RULES):
            raise ValueError(f"harbor.lint_ignore cannot skip task isolation rules: {protected}")
        return self


class DeskSettings(Settings):
    """Where the desk lives: a Paseo project of its own, outside any git repository, whose every
    conversation is a TrajEvo desk agent."""
    home: str = "~/.trajevo/desk"
    title: str = "trajevo-desk"

    def path(self) -> Path:
        return Path(self.home).expanduser().resolve()


class Budget(Settings):
    seconds: float | None = Field(default=None, gt=0)
    submissions: int | None = Field(default=None, ge=1)  # optional cap on checked revisions over the whole run
    revisions_per_task: int = Field(default=5, ge=0)  # times one task may be revised after its first check
    author_nudges: int = Field(default=2, ge=0)
    analysis_retries: int = Field(default=2, ge=0)


class LeakageConfig(Settings):
    source_labels: list[str] = Field(default_factory=list)
    ngram: int = Field(default=8, ge=2)
    max_containment: float = Field(default=0.3, ge=0, le=1)
    min_shared_file_bytes: int = Field(default=256, ge=1)
    max_text_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    allow_unchecked_binaries: bool = False
    secret_containment: float = Field(default=0.5, ge=0, le=1)
    secret_ngram: int = Field(default=6, ge=2)
    secret_min_field_tokens: int = Field(default=4, ge=1)


class ExportSettings(Settings):
    max_tokens: int = Field(default=131072, ge=1)  # solver context in tokens; Claude Code compacts at it (100000 at least)
    tokenizer: str | None = None
    pairs: bool = False
    compaction_markers: list[str] = Field(default_factory=lambda: [
        "Your task is to create a detailed summary of the conversation so far",
    ])


class Config(Settings):
    model: str = DEFAULT_MODEL
    endpoints: dict[str, Endpoint] = Field(min_length=1)
    roles: dict[str, Role] = Field(default_factory=dict)
    paseo: PaseoSettings = Field(default_factory=PaseoSettings)
    desk: DeskSettings = Field(default_factory=DeskSettings)
    harbor: HarborSettings = Field(default_factory=HarborSettings)
    budget: Budget = Field(default_factory=Budget)
    leakage: LeakageConfig = Field(default_factory=LeakageConfig)
    export: ExportSettings = Field(default_factory=ExportSettings)

    @model_validator(mode="after")
    def check_roles(self) -> Config:
        if set(self.roles) - set(ROLES):
            raise ValueError("unknown role name")
        for name in ROLES:
            role = self.role(name)
            if role.endpoint not in self.endpoints:
                raise ValueError(f"{name}: unknown endpoint {role.endpoint!r}")
            if name in ("analysis", "author", "solver") and role.harness == "terminus-2":
                raise ValueError("Terminus is used for the host-side simulated user; choose Claude Code or Codex for authors/solvers")
        if self.role("desk").harness != "claude-code":
            raise ValueError("desk: only Claude Code is supported, because its permission rules confine the desk to its tools")
        return self

    def role(self, name: str) -> Role:
        role = self.roles.get(name, Role(harness="terminus-2") if name == "user" else Role())
        return role.model_copy(update={"model": role.model or self.model})

    def public(self) -> dict:
        data = self.model_dump(mode="json")
        for endpoint in data["endpoints"].values():
            endpoint.pop("api_key", None)
        def redact(value):
            if isinstance(value, dict):
                return {k: "[redacted]" if isinstance(v, str) and (k.lower().replace("_", "").endswith(
                    ("apikey", "password", "secret", "authorization", "accesstoken", "authtoken")) or k.lower() == "token")
                    else redact(v) for k, v in value.items()}
            return [redact(v) for v in value] if isinstance(value, list) else value
        return redact(data)

    def fingerprint(self) -> str:
        """Identity of the configuration a run executes with; the desk agent's own role is not part of it."""
        data = self.public()
        data["roles"] = {name: role for name, role in data["roles"].items() if name != "desk"}
        data.pop("desk", None)
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def load_config(path: str | Path) -> Config:
    """Paths in all user commands resolve against the invocation cwd."""
    try:
        return Config.model_validate(yaml.safe_load(Path(path).resolve().read_text(encoding="utf-8-sig")))
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse YAML configuration: {path}") from exc
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError(f"cannot load {path}: {exc}") from exc
