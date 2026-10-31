"""Configuration of the local side. Relative paths resolve against the invocation directory.
Keep YAML files ASCII-only (some Windows tools read them as GBK).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from trajevo.commands import author_command, claude_command, executor_command

DEFAULT_MODEL = "deepseek-v4.1-flash-1017"
INVOCATION_DIR_ENV = "TRAJEVO_INVOCATION_DIR"


def execution_root() -> Path:
    """Original host command directory, preserved when a worker uses a temporary cwd."""
    return Path(os.environ.get(INVOCATION_DIR_ENV) or Path.cwd()).resolve()

# Environment variables a local agent may see; everything else (API keys, tokens) is withheld.
DEFAULT_ENV_PASSTHROUGH = (
    "PATH", "LANG", "LC_ALL", "TERM", "SHELL", "TZ", "USER", "LOGNAME",
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR", "NUMBER_OF_PROCESSORS",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
)
# Files a harness reads as its own instructions/config when they sit in its cwd: refused in a
# task workspace and left out of a local agent's inputs.
DEFAULT_HARNESS_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude", ".mcp.json", "AGENTS.md", ".codex")
# Raw tool-call text a server failed to parse into tool calls (model-family specific).
DEFAULT_UNPARSED_TOOL_CALL_PATTERNS = (r"^\s*<tool_call>", r"^\s*<\|tool_call",
                                       r'^\s*\{\s*"name"\s*:\s*"[^"]+"\s*,\s*"arguments"')


class ConfigError(ValueError):
    pass


class _Cfg(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CliTemplate(_Cfg):
    """How to invoke a CLI. ``{name}`` placeholders are filled at run time."""

    argv: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    stdin: bool = True  # the prompt goes on stdin


class RoleConfig(_Cfg):
    timeout_s: float = Field(default=1800, gt=0)
    model: str | None = None  # overrides the top-level model for this role (e.g. a different judge)
    skills: list[Path] = Field(default_factory=list)  # skill directories copied into the agent's config dir
    env_passthrough: list[str] = Field(default_factory=list)  # e.g. HTTPS_PROXY for collectors


class AgentsConfig(_Cfg):
    """Skill-driven agents (feedback, optional collection and scenario authoring): one
    CLI, private config dir and HOME per session, so the operator's memory / skills / MCP never
    leak in."""

    command: list[str] = Field(default_factory=lambda: ['claude'], min_length=1)
    config_dir_env: str = "CLAUDE_CONFIG_DIR"
    home_env_vars: list[str] = Field(default_factory=lambda: ["HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"])
    settings: dict = Field(default_factory=dict)  # written as the session's settings.json (base URL …)
    env_passthrough: list[str] = Field(default_factory=list)  # e.g. ANTHROPIC_API_KEY for every role
    roles: dict[str, RoleConfig] = Field(default_factory=dict)
    harness_files: list[str] = Field(default_factory=lambda: list(DEFAULT_HARNESS_FILES))

    def role(self, name: str) -> RoleConfig:
        return self.roles.get(name, RoleConfig())

    @property
    def cli(self) -> CliTemplate:
        return CliTemplate(argv=claude_command(self.command, '{settings}'))


class ExecutorConfig(_Cfg):
    """One built-in backend for attempts, reference solutions and runtime verification."""

    backend: Literal['docker', 'local'] = 'docker'
    config: Path = Field(default_factory=lambda: execution_root() / 'configs/exec.yaml')
    harness: str = "default"
    timeout_s: float = Field(default=7200, gt=0)
    env_passthrough: list[str] = Field(default_factory=list)
    # Private overrides allow tests to inject failing subprocesses without a YAML command DSL.
    _command: list[str] | None = PrivateAttr(default=None)
    _solve_command: list[str] | None = PrivateAttr(default=None)

    @property
    def command(self) -> list[str]:
        return self._command if self._command is not None else executor_command(self.backend, self.config)

    @property
    def solve_command(self) -> list[str]:
        return self._solve_command if self._solve_command is not None else executor_command(self.backend, self.config, 'solve')


class HarnessConfig(_Cfg):
    """Model names of the two kinds of session. The scenario environment collects material
    and writes tasks in one long session: a 1M window (``…[1M]``), so it never compacts.
    Solving a task uses the plain name; its compaction window is the execution side's harness
    setting (claude-code ``autoCompactWindow`` in exec.yaml). Upstream never sees the suffix."""

    author_model: str | None = None  # e.g. "deepseek-v4.1-flash-1017[1M]"; default: model
    solve_model: str | None = None  # e.g. "deepseek-v4.1-flash-1017"; default: model
    author_settings: dict = Field(default_factory=dict)  # merged into the scenario session's settings.json

    def author(self, model: str | None) -> str:
        return self.author_model or model or ""

    def solve(self, model: str | None) -> str:
        return self.solve_model or model or ""


class HubConfig(_Cfg):
    """The per-scenario environments of ``trajevo data``. Each scenario gets one long agent
    session (collect -> write tasks -> calibrate -> rework) that drives itself through the
    ``trajevo-env`` command; the hub serves those requests and runs every container."""

    _env_command: list[str] = PrivateAttr(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)  # extra host variables for the author wrapper
    # Host author sessions have no filesystem isolation
    # (it can read the calibration rounds and edit state.json). Only for tests or trusted runs.
    local_session: bool = False
    target_trajectories: int | None = Field(default=None, ge=1)  # global qualifying SFT records; None uses task count
    # where trajevo-env's service listens: 127.0.0.1 works with Docker Desktop (host.docker.internal
    # reaches the host's loopback); on native Linux use the docker bridge address (e.g. 172.17.0.1)
    bind_host: str = "127.0.0.1"
    scenarios_in_parallel: int = Field(default=2, ge=1)
    max_containers: int = Field(default=4, ge=1)  # executions at once over all scenarios
    scenario_timeout_s: float = Field(default=21600, gt=0)
    session_restarts: int = Field(default=1, ge=0)  # new sessions while the target is not met
    max_rounds: int = Field(default=2, ge=0)  # rework rounds of a task after its first calibration
    bootstrap_tasks: int = Field(default=2, ge=1)  # tasks to calibrate before collecting more
    tasks_per_scenario: int = Field(default=4, ge=1)  # accepted tasks a scenario aims for
    max_tasks_per_scenario: int = Field(default=8, ge=1)  # distinct tasks a scenario may calibrate

    @property
    def env_command(self) -> list[str]:
        return self._env_command


class CalibrateConfig(_Cfg):
    attempts: int = Field(default=4, ge=1)
    low: float = Field(default=0.25, ge=0, le=1)
    high: float = Field(default=0.75, ge=0, le=1)
    parallel: int = Field(default=4, ge=1)

    @model_validator(mode="after")
    def _range(self) -> CalibrateConfig:
        if self.low > self.high:
            raise ValueError("calibrate.low must not exceed calibrate.high")
        return self


class ExecutionConfig(_Cfg):
    infra_retries: int = Field(default=2, ge=0)
    verify_parallel: int = Field(default=4, ge=1)
    # Runs arbitrary verifier commands in the task runtime. The command follows --.
    _runtime_command: list[str] = PrivateAttr(default_factory=list)
    local_verifier: bool = False  # explicit trusted-test escape hatch

    @property
    def runtime_command(self) -> list[str]:
        return self._runtime_command


class LeakageConfig(_Cfg):
    benchmark_labels: list[str] = Field(default_factory=list)  # current dataset names/aliases; no built-in target list
    ngram: int = Field(default=8, ge=2)  # tokens: latin words / single CJK characters
    max_containment: float = Field(default=0.3, ge=0, le=1)
    min_shared_file_bytes: int = Field(default=256, ge=1)
    max_text_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    allow_unchecked_binaries: bool = False
    secret_containment: float = Field(default=0.5, ge=0, le=1)  # tests / solution / user_sim copied into shipped files
    secret_ngram: int = Field(default=6, ge=2)
    secret_min_field_tokens: int = Field(default=4, ge=1)


class ExportConfig(_Cfg):
    max_tokens: int | None = Field(default=131072, ge=256)
    tokenizer: str | None = None  # Hugging Face path of the student tokenizer (needs transformers)
    chars_per_token: float = Field(default=3.0, gt=0)
    compaction_markers: list[str] = Field(default_factory=list)  # phrases of the harness's compaction request
    unparsed_tool_call_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_UNPARSED_TOOL_CALL_PATTERNS))
    # text that only appears when the agent looks at its own harness (gateway route, placeholder key)
    harness_patterns: list[str] = Field(default_factory=lambda: [r"trajevo-placeholder",
                                                                 r"/r/[A-Za-z0-9][A-Za-z0-9_.-]*/(?:agent|sim)/"])
    pairs: bool = False  # preference pairs from passing vs failing attempts of the same task
    max_pairs_per_task: int = Field(default=2, ge=0)


class Config(_Cfg):
    _output_dir: Path | None = PrivateAttr(default=None)
    prompts_dir: Path
    model: str | None = DEFAULT_MODEL  # one model for the whole process (local agents, executor, simulated user)
    results_dir: Path | None = None  # raw evaluation results, for `trajevo feedback`
    sandbox_root: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "trajevo-sandbox")
    sandbox_check: bool = True  # refuse a sandbox below a git repo / CLAUDE.md (claude reads them upwards)
    template_vars: dict[str, str] = Field(default_factory=dict)
    agents: AgentsConfig = AgentsConfig()
    executor: ExecutorConfig = ExecutorConfig()
    runtime: str = ""
    harness: HarnessConfig = HarnessConfig()
    hub: HubConfig = HubConfig()
    calibrate: CalibrateConfig = CalibrateConfig()
    execution: ExecutionConfig = ExecutionConfig()
    leakage: LeakageConfig = LeakageConfig()
    export: ExportConfig = ExportConfig()

    @model_validator(mode="after")
    def _backend_commands(self) -> Config:
        self.execution._runtime_command = (executor_command(self.executor.backend, self.executor.config, 'check')
                                           if self.executor.backend == 'docker' and not self.execution.local_verifier else [])
        self.hub._env_command = (author_command(self.executor.config)
                                 if self.executor.backend == 'docker' and not self.hub.local_session else [])
        return self

    def with_output(self, path: str | Path) -> Config:
        root = Path(path).expanduser().resolve()
        if root.exists() and not root.is_dir():
            raise ConfigError('--out must be a directory')
        scratch = self.sandbox_root.resolve()
        if root == scratch or root in scratch.parents or scratch in root.parents:
            raise ConfigError('sandbox_root must not overlap the --out directory')
        bound = self.model_copy()
        bound._output_dir = root
        return bound

    @property
    def run_root(self) -> Path:
        if self._output_dir is None:
            raise ConfigError('output directory required: pass --out DIR')
        return self._output_dir

    @property
    def feedback(self) -> Path:
        return self.run_root / 'feedback.md'

    @property
    def benchmark_texts_dir(self) -> Path:
        return self.run_root / 'benchmark_texts'

    def require_benchmark_texts(self) -> Path:
        path = self.benchmark_texts_dir
        if not path.is_dir():
            raise ConfigError(f"{path} is missing: prepare inputs with feedback and the same --out directory")
        return path

    def model_for(self, role: str) -> str | None:
        return self.agents.role(role).model or self.model


def _resolve(base: Path, value: object) -> object:
    if value is None:
        return None
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


_PATHS = ("prompts_dir", "results_dir", "sandbox_root")


def load_config(path: str | Path, *, out: str | Path | None = None) -> Config:
    path = Path(path).expanduser().resolve()
    data = dict(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    base = Path.cwd().resolve()
    for key in _PATHS:
        if key in data:
            data[key] = _resolve(base, data[key])
    executor = data.setdefault('executor', {})
    executor['config'] = _resolve(base, executor.get('config', 'configs/exec.yaml'))
    roles = ((data.get("agents") or {}).get("roles") or {})
    for role in roles.values():
        if isinstance(role, dict) and role.get("skills"):
            role["skills"] = [_resolve(base, s) for s in role["skills"]]
    export = data.get("export") or {}
    tokenizer = export.get("tokenizer")
    if tokenizer and (str(tokenizer).startswith((".", "~")) or Path(str(tokenizer)).is_absolute()
                      or (base / str(tokenizer)).exists()):
        export["tokenizer"] = str(_resolve(base, tokenizer))
    data["template_vars"] = {**data.get("template_vars", {}), "invocation_dir": str(base)}
    config = Config.model_validate(data)
    return config.with_output(out) if out is not None else config
