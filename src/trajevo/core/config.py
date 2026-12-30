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
# solver is the run's model: its tries are the data, and how often they pass is how hard a task is.
ROLES = ("desk", "producer", "solver", "user", "judge")
# Claude Code limits for solver runs; configs may override individual keys via roles.solver.options.env.
SOLVER_CLAUDE_ENV_DEFAULTS = {
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "1000000",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "262144",
    "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT": "1",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "786432",
}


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
    # Optional producer context auto-compaction window (tokens), independent of `export.max_tokens`.
    # Passed to Claude Code via CLAUDE_CODE_AUTO_COMPACT_WINDOW so CLI upgrades cannot shift it.
    autocompact_tokens: int | None = Field(default=None, ge=100000)


class HarborSettings(Settings):
    command: list[str] = Field(default_factory=lambda: ["harbor"], min_length=1)
    version: str = "0.25.0"
    gateway_host: str = "host.docker.internal"
    # Fixed host port a host-process gateway binds (the reverse tunnel's target). The Docker form
    # publishes a dynamic port and never reads this.
    gateway_port: int = Field(default=8200, ge=1, le=65535)
    # Run the recording gateway as a host process instead of a Docker container, for hosts whose
    # Docker daemon cannot pull base images (a MITM egress proxy the daemon does not trust).
    gateway_process: bool = False
    environment: dict[str, Any] = Field(default_factory=lambda: {"type": "docker"})
    concurrency: int = Field(default=2, ge=1)  # Harbor jobs at once in a run, at first; see `trajevo load`
    attempts: int = Field(default=1, ge=1)  # the model's tries of a task; every one that passes is data
    retries: int = Field(default=1, ge=0)
    timeout_s: float | None = Field(default=None, gt=0)
    approved_images: list[str] = Field(default_factory=lambda: ["trajevo-runtime:24.04"])
    lint_ignore: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def keep_isolation_rules(self) -> HarborSettings:
        if protected := sorted(set(self.lint_ignore) & ISOLATION_LINT_RULES):
            raise ValueError(f"harbor.lint_ignore cannot skip task isolation rules: {protected}")
        return self


# The reasoning efforts a harness task may ask of the model when `harness.efforts` names none: sent
# as they are in the protocol's own field. Models differ; `harness.efforts` sets a run's own levels.
DEFAULT_EFFORTS = ("low", "high", "max")


class HarnessSettings(Settings):
    """The self-built tool-calling harness. A task may lower these limits, never raise them."""
    protocol: Literal["anthropic", "openai"] = "openai"
    max_tool_calls: int = Field(default=50, ge=1)
    max_user_turns: int = Field(default=30, ge=1)
    max_tool_result_chars: int = Field(default=20000, ge=1000)
    max_output_tokens: int = Field(default=8192, ge=1)
    concurrency: int = Field(default=8, ge=1)  # trials at once in the run's evaluation container, at first
    attempts: int = Field(default=1, ge=1)  # the model's tries of a task; every one that passes is data
    timeout_s: float | None = Field(default=3600, gt=0)  # one trial; a stuck trial must not hold production
    # Fields added to a model request when a task turns reasoning on or off; provider specific.
    reasoning_on: dict[str, Any] = Field(default_factory=dict)
    reasoning_off: dict[str, Any] = Field(default_factory=dict)
    # The reasoning efforts a task's `reasoning_effort` may ask of the model, each with the fields it
    # adds to the model's requests (provider specific; `{}` sends the level as it is in the protocol's
    # own field: `reasoning_effort` (OpenAI) or `output_config.effort` (Anthropic)). Empty: the
    # levels of DEFAULT_EFFORTS, sent as they are.
    efforts: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_efforts(self) -> HarnessSettings:
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", level) for level in self.efforts):
            raise ValueError("harness.efforts: levels are short names of letters, digits, '_' or '-'")
        return self

    def effort_levels(self) -> list[str]:
        return list(self.efforts) or list(DEFAULT_EFFORTS)

    def effort_fields(self, level: str | None) -> dict[str, Any]:
        """The request fields that ask the model for a reasoning effort (none for the model's default)."""
        if level is None:
            return {}
        if self.efforts.get(level):
            return self.efforts[level]
        return {"output_config": {"effort": level}} if self.protocol == "anthropic" else {"reasoning_effort": level}


class DifficultySettings(Settings):
    """How hard a task is, by the run's model (`roles.solver`): the share of its tries
    (`harness.attempts`, `harbor.attempts`) that passed. In SFT mode a task counts once a try passed;
    with `max_pass_rate` set, one the model passes more often does not count (it stays a parent and
    its producer is asked for a harder one) and its verified tries are exported all the same. In RL
    mode a task counts only within `rl_pass_rates`, never when the model passes none or all of its
    tries: it gives the model nothing to learn from."""
    max_pass_rate: float | None = Field(default=None, ge=0, le=1)
    # RL data (`mode: rl`): the pass rates a task must fall within to count, both ends included.
    rl_pass_rates: tuple[float, float] = (0.25, 0.75)

    @model_validator(mode="after")
    def check_band(self) -> DifficultySettings:
        low, high = self.rl_pass_rates
        if not 0 <= low <= high <= 1:
            raise ValueError("difficulty.rl_pass_rates is [low, high] with 0 <= low <= high <= 1")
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
    # Maximum total descendants (all depths combined, accepted + live) a single root parent family
    # may produce before it stops being derived from (null = unlimited). Protects diversity when
    # derivations make smaller incremental edits.
    max_family_descendants: int | None = Field(default=5, ge=1)
    # Derive assignments of a direction ending in a row without an accepted task, since its newest
    # parent: the direction is saturated, derives wait and a build assignment makes a new parent.
    saturation: int = Field(default=3, ge=1)
    # How far a direction may go past its share while others fall short (its `cap`, if the desk sets none).
    over_share: float = Field(default=2.0, ge=1)
    # Salvage unfinished assignments whose last revision already passed oracle (and clean copy checks)
    # with a short fresh-context handoff session instead of discarding hours of sunk work.
    salvage_enabled: bool = True
    salvage_max_revisions: int = Field(default=2, ge=1)
    salvage_backstop_minutes: float = Field(default=60, gt=0)
    # Optional same-environment session reuse: a live Claude Code derive session that finishes its
    # task with context still light may take up to this many tasks in one session (1 = off, fresh
    # session per assignment as before; e.g. 2 or 3 to amortize environment warmup and prefix cache).
    tasks_per_session: int = Field(default=2, ge=1, le=5)
    session_reuse_max_tokens: int = Field(default=150000, ge=20000)

    @model_validator(mode="after")
    def check_timings(self) -> AssignmentSettings:
        if self.remind_minutes > self.backstop_minutes:
            raise ValueError("assignments.remind_minutes must not exceed assignments.backstop_minutes")
        return self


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


class SandboxProviderSettings(Settings):
    """Remote sandbox container settings forwarded to `polar.runtime.RemoteSshRuntime`
    (`third_party/ProRL-Agent-Server` submodule).

    The submodule handles async REST lifecycle (create / poll / ssh_info / stop / delete +
    recreate-on-failure), SSH+PEM disconnect recovery (reverse-tunnel watchdog, tar-stream retry,
    detached `exec()`), and optional `fast_init` reusable container pooling."""
    url: str = ""  # REST API base URL; empty (with no fast_init.containers) keeps Harbor's local Docker
    token: SecretStr | None = None
    image: str = ""  # the image environments are started from, when a task names none
    workdir: str = "/opt/workspace/agent_workdir"  # remote workspace inside the container
    key: str | None = None  # private key (PEM) for reaching containers over ssh
    ssh_user: str = "root"
    ssh_options: list[str] = Field(default_factory=list)
    ssh_keepalive_interval_s: int = Field(default=15, ge=5)
    ssh_keepalive_count_max: int = Field(default=3, ge=1)
    ssh_retries: int = Field(default=5, ge=1)
    ssh_retry_delay_s: float = Field(default=2.0, gt=0)
    reverse_tunnel_enabled: bool = False
    tunnel_remote_port: int = Field(default=18100, ge=1, le=65535)
    gateway_url: str = ""  # optional Polar/TrajEvo gateway URL for SSH -R reverse tunnel
    # Remote scratch root for polar's per-session dirs (exec jobs, logs, artifacts). Empty keeps
    # polar's default /polar/session; non-root sandboxes (e.g. ma-user) must point it at a writable
    # path such as /home/<user>/polar/session.
    remote_session_dir: str = ""
    # Writable scratch root for collected artifacts, verifier outputs and uploaded test harness
    # (defaults to /logs; non-root sandboxes must point it at a writable path such as /home/<user>/logs).
    logs_dir: str = "/logs"
    timeout_s: float = Field(default=30, gt=0)  # one REST API call
    ready_timeout_s: float = Field(default=900, gt=0)  # async create status poll timeout
    destroy_timeout_s: float = Field(default=600, gt=0)  # async stop/delete status poll timeout
    poll_interval_s: float = Field(default=5, gt=0)
    create_retries: int = Field(default=3, ge=1)
    create_fields: dict[str, Any] = Field(default_factory=dict)  # merged into REST create payload
    # Direct pass-through dicts for `polar.runtime.RemoteSshRuntime` (`rest_api`, `ssh`, `fast_init`).
    rest_api: dict[str, Any] = Field(default_factory=dict)
    ssh: dict[str, Any] = Field(default_factory=dict)
    fast_init: dict[str, Any] = Field(default_factory=dict)
    # Commands run in every started environment (e.g. installing the recorded Claude Code version).
    install: list[str] = Field(default_factory=list)


class KernelSettings(Settings):
    """Operator problems imported from a benchmark (`trajevo import`). Their environments come from
    the sandbox provider, on the machines that hold the accelerators: the agent works inside one,
    so what its trajectory records is the build commands an operator developer actually types."""
    agent_timeout_s: float = Field(default=7200, gt=0)  # one solving attempt, builds and runs included
    verifier_timeout_s: float = Field(default=7200, gt=0)  # building the delivered kernel again and measuring it
    skills_dir: str | None = None  # optional host checkout of `cannbot-skills` to provision instead of the bundled archive
    # Target NPU product architecture for pre-sampling task screening and task instructions
    # (e.g. "A2", "A3", "A5", or a specific chip name like "Ascend910B3").
    target_arch: str = "A2"
    screen_enabled: bool = True  # screen operator tasks against `target_arch` with the judge model before sampling
    screen_max_tokens: int = Field(default=2048, ge=256)
    # Fast local PyTorch reference DAG similarity deduplication before LLM hardware screening
    # (0 disables DAG dedup; default 0.85 drops operators with >= 85% structural DAG similarity).
    dag_dedup_enabled: bool = True
    dag_similarity_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    # Maximum total verification test cases per operator (public + private combined).
    max_cases: int = Field(default=30, ge=1)
    # Fraction of the prepared suite kept as the hidden private split. Default 0.0: the public/private
    # split setting stays in place, but every verification case is exposed in the public case file.
    private_case_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    # Performance gate inside the verifier: delivered kernel must beat `torch.compile` by more than
    # this factor (geomean across all normal cases) to score 1. Set to 0 to disable the speedup gate.
    min_speedup: float = Field(default=1.2, ge=0)
    bench_warmup: int = Field(default=30, ge=1)
    bench_iters: int = Field(default=5, ge=1)
    # How the solver is briefed for imported operators.
    #   `oneshot` (default): the single-shot brief — the bench spec, its case rows, the 910B2
    #             knowledge base and two worked examples, in one prompt, with no workflow docs and
    #             no skills, plus the benchmark's accuracy check as a precondition gate and the
    #             compile probe. The agent harness itself is unchanged; only what it is told is.
    #   `agent`:  TrajEvo's own instruction plus the CANNBot workflow docs and skills in the
    #             workspace; the agent explores, reads references and iterates on its build.
    instruction_mode: Literal["agent", "oneshot"] = "oneshot"
    sandbox: SandboxProviderSettings = Field(default_factory=SandboxProviderSettings)


class ExportSettings(Settings):
    max_tokens: int = Field(default=131072, ge=1)  # solver context in tokens; Claude Code compacts at it (100000 at least)
    compaction_markers: list[str] = Field(default_factory=lambda: [
        "Your task is to create a detailed summary of the conversation so far",
    ])
    # A try with an assistant message reasoning longer than this many characters is not exported as
    # training data (sft.jsonl, trajectories.jsonl); RL rollouts keep every try, with its reward.
    max_reasoning_chars: int | None = Field(default=None, ge=1)


class Config(Settings):
    # What the run makes: `sft` trajectories (both tracks), or `rl` tasks, Harbor tasks only, kept
    # when the model's pass rate falls within `difficulty.rl_pass_rates`.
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
    difficulty: DifficultySettings = Field(default_factory=DifficultySettings)
    assignments: AssignmentSettings = Field(default_factory=AssignmentSettings)
    budget: Budget = Field(default_factory=Budget)
    leakage: LeakageConfig = Field(default_factory=LeakageConfig)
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
        low, high = self.difficulty.rl_pass_rates
        tries = self.harbor.attempts
        if self.mode == "rl" and not any(low <= passes / tries <= high for passes in range(1, tries)):
            raise ValueError(f"difficulty.rl_pass_rates {low}-{high} holds no pass rate of {tries} tries between none and all "
                             f"(k/{tries}, 0 < k < {tries}): no task could count; widen it or raise harbor.attempts")
        return self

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
