"""One configuration for the desk, producer sessions, evaluation and data quality."""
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


# The desk talks to the operator and plans; producers write tasks; the rest evaluate them. The
# student, the model the data is for, is optional: only a run that configures it measures it.
ROLES = ("desk", "producer", "solver", "user", "judge", "student")


class Role(Settings):
    harness: Literal["claude-code", "codex"] = "claude-code"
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
    """The host Paseo the desk lives in; producer sessions do not use it."""
    command: list[str] = Field(default_factory=lambda: ["paseo"], min_length=1)
    home: str | None = None
    mode: str | None = None
    max_runs: int = Field(default=1, ge=1)  # runs producing at once


class SessionSettings(Settings):
    """Producer sessions: Claude Code or Codex run as plain CLI processes, one per turn."""
    claude: list[str] = Field(default_factory=lambda: ["claude"], min_length=1)
    codex: list[str] = Field(default_factory=lambda: ["codex"], min_length=1)
    max_running: int = Field(default=8, ge=1)  # sessions at once at first; the desk changes it with `trajevo load`
    poll_s: float = Field(default=3, gt=0)


class HarborSettings(Settings):
    command: list[str] = Field(default_factory=lambda: ["harbor"], min_length=1)
    version: str = "0.25.0"
    gateway_host: str = "host.docker.internal"
    environment: dict[str, Any] = Field(default_factory=lambda: {"type": "docker"})
    concurrency: int = Field(default=2, ge=1)  # Harbor jobs at once in a run, at first; see `trajevo load`
    attempts: int = Field(default=1, ge=1)  # solver attempts per task
    retries: int = Field(default=1, ge=0)
    timeout_s: float | None = Field(default=None, gt=0)
    approved_images: list[str] = Field(default_factory=lambda: ["trajevo-runtime:24.04"])
    lint_ignore: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def keep_isolation_rules(self) -> HarborSettings:
        if protected := sorted(set(self.lint_ignore) & ISOLATION_LINT_RULES):
            raise ValueError(f"harbor.lint_ignore cannot skip task isolation rules: {protected}")
        return self


class HarnessSettings(Settings):
    """The self-built tool-calling harness. A task may lower these limits, never raise them."""
    protocol: Literal["anthropic", "openai"] = "openai"
    max_tool_calls: int = Field(default=50, ge=1)
    max_user_turns: int = Field(default=30, ge=1)
    max_tool_result_chars: int = Field(default=20000, ge=1000)
    max_output_tokens: int = Field(default=8192, ge=1)
    concurrency: int = Field(default=8, ge=1)  # trials at once in the run's evaluation container, at first
    attempts: int = Field(default=1, ge=1)  # solver attempts per task
    timeout_s: float | None = Field(default=3600, gt=0)  # one trial; a stuck trial must not hold production
    # Fields added to a model request when a task turns reasoning on or off; provider specific.
    reasoning_on: dict[str, Any] = Field(default_factory=dict)
    reasoning_off: dict[str, Any] = Field(default_factory=dict)


class StudentSettings(Settings):
    """The model the data is made for (`roles.student`), when the run has one. On a task the solver
    passed, it tries `attempts` times; a task it passes more often than `max_pass_rate` teaches it
    little. `easy` says what such a task does: `uncounted` (it stays a parent but does not count
    towards the target and is not exported, and its producer is asked for a harder one) or
    `counted` (it counts and is exported, marked with its pass rate)."""
    attempts: int = Field(default=4, ge=1)
    max_pass_rate: float = Field(default=0.5, ge=0, le=1)
    easy: Literal["uncounted", "counted"] = "uncounted"
    # RL data (`mode: rl`): the pass rates a task must fall within to count, both ends included.
    rl_pass_rates: tuple[float, float] = (0.25, 0.75)

    @model_validator(mode="after")
    def check_band(self) -> StudentSettings:
        low, high = self.rl_pass_rates
        if not 0 <= low <= high <= 1:
            raise ValueError("student.rl_pass_rates is [low, high] with 0 <= low <= high <= 1")
        return self


class ReviewSettings(Settings):
    """The judge's review of every submitted task, before anything is bought."""
    enabled: bool = True
    # Criteria that reject a task; the others are reported as feedback only.
    required: list[str] = Field(default_factory=lambda: ["behavior_in_task_description", "behavior_in_tests", "not_a_variant"])
    # Derived tasks never saw the originals; whether they vary one is feedback only.
    required_derived: list[str] = Field(default_factory=lambda: ["behavior_in_task_description", "behavior_in_tests"])
    max_tokens: int = Field(default=32000, ge=1000)
    nearest_originals: int = Field(default=3, ge=0)  # shown to the judge to tell a variant of an original


class AssignmentSettings(Settings):
    """How the supervisor hands out work: every producer session takes one assignment, one task.
    A build assignment builds or extends its direction's environment and makes a parent task; a
    derive assignment works offline on a copy of an accepted task (its parent)."""
    max_revisions: int = Field(default=3, ge=1)  # evaluated revisions an assignment may hand in; unscored ones are free
    # When they are used up the desk decides (`trajevo tell` goes on with one more, `trajevo end`
    # ends it); it may grant this many more in all. Without a word from the desk within
    # `decide_minutes`, a near miss gets one more and anything else ends.
    extra_revisions: int = Field(default=2, ge=0)
    decide_minutes: float = Field(default=20, gt=0)
    remind_minutes: float = Field(default=60, gt=0)  # with nothing handed in by then, it is told to submit what it has
    backstop_minutes: float = Field(default=180, gt=0)  # a hard stop for a session that never ends, not a pace
    grace_minutes: float = Field(default=10, ge=0)  # after the backstop warning, to hand in what it has
    max_depth: int = Field(default=3, ge=1)  # derivations between a task and its parent task
    # Derive assignments of a direction ending in a row without an accepted task, since its newest
    # parent: the direction is saturated, derives wait and a build assignment makes a new parent.
    saturation: int = Field(default=3, ge=1)
    # How far a direction may go past its share while others fall short (its `cap`, if the desk sets none).
    over_share: float = Field(default=2.0, ge=1)


class DeskSettings(Settings):
    """Where the desk lives: a Paseo project of its own, outside any git repository, whose every
    conversation is a TrajEvo desk agent."""
    home: str = "~/.trajevo/desk"
    title: str = "trajevo-desk"
    review_minutes: float = Field(default=30, gt=0)  # between the run reports a producing run sends the desk

    def path(self) -> Path:
        return Path(self.home).expanduser().resolve()


class Budget(Settings):
    seconds: float | None = Field(default=None, gt=0)
    evaluations: int | None = Field(default=None, ge=1)  # optional cap on evaluated submissions over a run
    author_nudges: int = Field(default=2, ge=0)  # check-ins on an idle producer whose assignment is not done
    unfinished_assignments: int = Field(default=2, ge=1)  # build assignments in a row in one direction before it is paused for the desk
    # Times a failing service call is retried within one submission before it is reported unscored.
    infrastructure_retries: int = Field(default=3, ge=0)


class LeakageConfig(Settings):
    source_labels: list[str] = Field(default_factory=list)
    ngram: int = Field(default=8, ge=2)
    max_containment: float = Field(default=0.3, ge=0, le=1)
    max_sibling_containment: float = Field(default=0.6, ge=0, le=1)  # of another accepted task's request, in this run or an earlier one
    min_shared_file_bytes: int = Field(default=256, ge=1)
    max_text_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    allow_unchecked_binaries: bool = False
    secret_containment: float = Field(default=0.5, ge=0, le=1)
    secret_ngram: int = Field(default=6, ge=2)
    secret_min_field_tokens: int = Field(default=4, ge=1)


class SshTarget(Settings):
    """One machine the broker reaches over OpenSSH, holding one device. Leases on it are directories
    there, not containers: the accelerator belongs to that host and its toolchain is installed on it.

    A host with several devices is listed once per device, each entry naming its own `device`, so a
    place in the pool is always one device whichever backend serves it."""
    host: str  # user@host as ssh takes it
    key: str | None = None  # private key file (PEM); ssh refuses one others can read
    device: int = 0  # which device on that host this entry stands for
    workdir: str = "/tmp/trajevo-leases"  # one directory per lease, removed when it is released
    options: list[str] = Field(default_factory=list)  # extra ssh arguments, e.g. ["-p", "2222"]

    def argv(self) -> list[str]:
        """What `ssh` needs to reach it without ever asking a human anything, and without talking
        over the command it carries: ssh's own notices share the command's error stream, and a
        client reads that stream to tell a failed build from a working one.

        ssh takes the first value given for a setting, so `BatchMode` cannot be overridden (a
        password prompt would hang a job until its deadline) while `LogLevel` can."""
        key = ["-i", str(Path(self.key).expanduser())] if self.key else []
        return ["-o", "BatchMode=yes", *key, *self.options, "-o", "LogLevel=ERROR", self.host]


class DeviceKind(Settings):
    """One kind of accelerator the broker hands out. Nothing here names a vendor: what a device is,
    how it reaches a lease and which variable pins a process to it are all configuration, so another
    accelerator needs new settings, not new code.

    A kind is served one of two ways, and names exactly one of them: `devices` with an `image` makes
    container leases on the broker's own machine, one per device index; `hosts` makes ssh leases, one
    per entry."""
    devices: list[int] = Field(default_factory=list)  # container leases: the device indices this machine has
    hosts: list[SshTarget] = Field(default_factory=list)  # ssh leases: one machine and device each
    visible_env: str = ""  # the variable a lease sets to its index (ASCEND_RT_VISIBLE_DEVICES, CUDA_VISIBLE_DEVICES, ...)
    env: dict[str, str] = Field(default_factory=dict)  # added to every lease of this kind
    # A script run in a new lease that says where this machine's toolchain is, as `NAME=value` lines
    # which become the lease's environment. A bare name is one TrajEvo ships
    # (`resources/devices/probes/<name>.sh`, e.g. `ascend`); a path is read from disk. What it finds
    # is a default: `env` above, being what the operator asked for, wins over it.
    probe: str = ""
    workdir: str = "/work"
    image: str = ""  # container leases: the image they run
    # `{index}` in any of these becomes the leased device's index.
    device_paths: list[str] = Field(default_factory=list)  # container leases: --device arguments
    mounts: list[str] = Field(default_factory=list)  # container leases: -v arguments, e.g. a read-only driver tree
    docker_args: list[str] = Field(default_factory=list)  # container leases: anything else, e.g. --gpus device={index}

    @model_validator(mode="after")
    def check_backend(self) -> DeviceKind:
        if bool(self.hosts) == bool(self.devices):
            raise ValueError("a device kind offers either `devices` (with an `image`, leased as containers "
                             "on this machine) or `hosts` (leased over ssh, one device each), not both and not neither")
        if self.devices and not self.image:
            raise ValueError("container leases need the `image` they run")
        if len(set(self.devices)) != len(self.devices):
            raise ValueError("device indices are distinct")
        if len({(target.host, target.device) for target in self.hosts}) != len(self.hosts):
            raise ValueError("each host entry stands for one device: name a distinct `device` per entry of a host")
        return self


class GpudSettings(Settings):
    """The device broker (`trajevo gpud`): it owns the accelerators and hands out leases, so no task
    container is ever given a device of its own. Clients acquire, use and release (`gpuctl`)."""
    host: str = "127.0.0.1"
    port: int = Field(default=8790, ge=1, le=65535)
    token: SecretStr | None = None  # required to acquire a lease; each lease then gets a token of its own
    kinds: dict[str, DeviceKind] = Field(default_factory=dict)
    lease_ttl_s: float = Field(default=3600, gt=0)  # a lease whose holder stops calling is reclaimed after this
    exec_timeout_s: float = Field(default=3600, gt=0)  # the longest one command may run; a lease cannot hold a device forever
    acquire_timeout_s: float = Field(default=1800, gt=0)  # how long a client waits for a free device


class SandboxProviderSettings(Settings):
    """The service that runs environments on the machines holding the accelerators. It starts them
    from a Docker image and is asked over HTTP, so TrajEvo's own machine needs no Docker and no
    device; files move over SSH to the address it hands back.

    Its API is a placeholder (`devices/provider.py`): the shape is settled, the endpoints are not."""
    url: str = ""  # the provider's base URL; empty means no leased environments are configured
    token: SecretStr | None = None
    image: str = ""  # the image environments are started from, when a task names none
    workdir: str = "~/workspace"  # emptied and filled again for every environment
    key: str | None = None  # private key (PEM) for reaching them over ssh
    ssh_options: list[str] = Field(default_factory=list)
    timeout_s: float = Field(default=120, gt=0)  # one API call
    ready_timeout_s: float = Field(default=600, gt=0)  # waiting for a started environment to answer
    create_fields: dict[str, Any] = Field(default_factory=dict)  # passed through to the create call
    # The agent is installed into every environment, because one left over from an earlier task is
    # not the version this run records against. Empty skips it (the image already holds it).
    install: list[str] = Field(default_factory=list)


class KernelSettings(Settings):
    """Operator problems imported from a benchmark (`trajevo import`). Their environments come from
    the sandbox provider, on the machines that hold the accelerators: the agent works inside one,
    so what its trajectory records is the build commands an operator developer actually types."""
    agent_timeout_s: float = Field(default=7200, gt=0)  # one solving attempt, builds and runs included
    verifier_timeout_s: float = Field(default=7200, gt=0)  # building the delivered kernel again and measuring it
    sandbox: SandboxProviderSettings = Field(default_factory=SandboxProviderSettings)


class ExportSettings(Settings):
    max_tokens: int = Field(default=131072, ge=1)  # solver context in tokens; Claude Code compacts at it (100000 at least)
    tokenizer: str | None = None
    compaction_markers: list[str] = Field(default_factory=lambda: [
        "Your task is to create a detailed summary of the conversation so far",
    ])


class Config(Settings):
    # What the run makes: `sft` trajectories (both tracks), or `rl` tasks, Harbor tasks only, kept
    # when the student's pass rate falls within `student.rl_pass_rates`.
    mode: Literal["sft", "rl"] = "sft"
    model: str = DEFAULT_MODEL
    endpoints: dict[str, Endpoint] = Field(min_length=1)
    roles: dict[str, Role] = Field(default_factory=dict)
    paseo: PaseoSettings = Field(default_factory=PaseoSettings)
    sessions: SessionSettings = Field(default_factory=SessionSettings)
    desk: DeskSettings = Field(default_factory=DeskSettings)
    harbor: HarborSettings = Field(default_factory=HarborSettings)
    harness: HarnessSettings = Field(default_factory=HarnessSettings)
    review: ReviewSettings = Field(default_factory=ReviewSettings)
    student: StudentSettings = Field(default_factory=StudentSettings)
    assignments: AssignmentSettings = Field(default_factory=AssignmentSettings)
    budget: Budget = Field(default_factory=Budget)
    leakage: LeakageConfig = Field(default_factory=LeakageConfig)
    gpud: GpudSettings = Field(default_factory=GpudSettings)
    kernel: KernelSettings = Field(default_factory=KernelSettings)
    export: ExportSettings = Field(default_factory=ExportSettings)

    @model_validator(mode="after")
    def check_roles(self) -> Config:
        if set(self.roles) - set(ROLES):
            raise ValueError("unknown role name")
        for name in ROLES:
            role = self.role(name)
            if role.endpoint not in self.endpoints:
                raise ValueError(f"{name}: unknown endpoint {role.endpoint!r}")
        if self.role("desk").harness != "claude-code":
            raise ValueError("desk: only Claude Code is supported")
        if self.mode == "rl" and not self.has_student():
            raise ValueError("mode rl measures each task on the model it trains: set roles.student")
        low, high = self.student.rl_pass_rates
        tries = self.student.attempts
        if self.mode == "rl" and not any(low <= passes / tries <= high for passes in range(tries + 1)):
            raise ValueError(f"student.rl_pass_rates {low}-{high} holds no pass rate of {tries} tries (k/{tries}): "
                             "no task could count; widen it or raise student.attempts")
        return self

    def has_student(self) -> bool:
        """Whether the run measures its tasks on the model the data is for."""
        return "student" in self.roles

    def role(self, name: str) -> Role:
        role = self.roles.get(name, Role())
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
        data = yaml.safe_load(Path(path).resolve().read_text(encoding="utf-8-sig"))
        return Config.model_validate(data)
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse YAML configuration: {path}") from exc
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigError(f"cannot load {path}: {exc}") from exc
