"""Configuration of the local side. Relative paths resolve against the config file's directory.
Keep YAML files ASCII-only (some Windows tools read them as GBK).
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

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
STAGES = ("generate", "execute", "accept")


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
    """Local agents (scenarios, refine, builder, judge; feedback and collect on demand): one
    CLI, private config dir and HOME per session, so the operator's memory / skills / MCP never
    leak in."""

    cli: CliTemplate
    config_dir_env: str = "CLAUDE_CONFIG_DIR"
    home_env_vars: list[str] = Field(default_factory=lambda: ["HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"])
    settings: dict = Field(default_factory=dict)  # written as the session's settings.json (base URL …)
    env_passthrough: list[str] = Field(default_factory=list)  # e.g. ANTHROPIC_API_KEY for every role
    roles: dict[str, RoleConfig] = Field(default_factory=dict)
    harness_files: list[str] = Field(default_factory=lambda: list(DEFAULT_HARNESS_FILES))

    def role(self, name: str) -> RoleConfig:
        return self.roles.get(name, RoleConfig())


class ExecutorConfig(_Cfg):
    """The execution side, as one command per attempt: ``{handoff}`` (handoff dir), ``{out}``
    (result dir to fill), ``{harness}``, ``{model}``, ``{handoff_id}``, ``{attempt}``,
    ``{python}``, ``{config_dir}``."""

    command: list[str] = Field(min_length=1)
    harness: str = "default"
    timeout_s: float = Field(default=7200, gt=0)
    env_passthrough: list[str] = Field(default_factory=list)
    # how a reference solution runs in the task's runtime (calibration): {handoff} {out} {solution}
    # {python} {config_dir}; e.g. exec-docker's ``run_docker.py solve``. Empty: tasks are not calibrated.
    solve_command: list[str] = Field(default_factory=list)


class GenerationConfig(_Cfg):
    max_scenarios: int = Field(default=5, ge=1)
    variants_per_scenario: int = Field(default=4, ge=1)
    max_tasks: int = Field(default=20, ge=1)  # over all scenarios
    # the execution environment, told to the scenario / refine / builder agents (base images,
    # network, installed tools); e.g. "ubuntu:24.04 or ubuntu:22.04, no network at run time"
    runtime: str = ""
    min_file_share: float = Field(default=0.5, ge=0, le=1)  # scenarios working on real files (files / mixed)


class CollectConfig(_Cfg):
    max_reference_share: float = Field(default=0.5, ge=0, le=1)  # reference-only materials at most


class HarnessConfig(_Cfg):
    """Model names of the two kinds of session. The direction environment collects material
    and writes tasks in one long session: a 1M window (``…[1M]``), so it never compacts.
    Solving a task uses the plain name; its compaction window is the execution side's harness
    setting (claude-code ``autoCompactWindow`` in exec.yaml). Upstream never sees the suffix."""

    direction_model: str | None = None  # e.g. "deepseek-v4.1-flash-1017[1M]"; default: model
    solve_model: str | None = None  # e.g. "deepseek-v4.1-flash-1017"; default: model
    direction_settings: dict = Field(default_factory=dict)  # merged into the direction session's settings.json

    def direction(self, model: str | None) -> str:
        return self.direction_model or model or ""

    def solve(self, model: str | None) -> str:
        return self.solve_model or model or ""


class HubConfig(_Cfg):
    """The per-direction environments of ``trajevo data``. Each direction gets one long agent
    session (collect -> write tasks -> calibrate -> rework) that drives itself through the
    ``trajevo-env`` command; the hub serves those requests and runs every container."""

    # how a direction session is started (the execution side's job, e.g. skills/exec-env/scripts/run_env.py):
    # {python} {config_dir} {work} {prompt} {model} {service_port} {token} {direction} {skills} {out}
    env_command: list[str] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)  # e.g. the API key the env's gateway injects
    # without env_command the session runs on this machine with agents.cli: no filesystem isolation
    # (it can read the calibration rounds and edit state.json). Only for tests or trusted runs.
    local_session: bool = False
    # where trajevo-env's service listens: 127.0.0.1 works with Docker Desktop (host.docker.internal
    # reaches the host's loopback); on native Linux use the docker bridge address (e.g. 172.17.0.1)
    bind_host: str = "127.0.0.1"
    directions_in_parallel: int = Field(default=2, ge=1)
    max_containers: int = Field(default=4, ge=1)  # executions at once over all directions
    direction_timeout_s: float = Field(default=21600, gt=0)
    session_restarts: int = Field(default=1, ge=0)  # new sessions while the target is not met
    max_rounds: int = Field(default=2, ge=0)  # rework rounds of a task after its first calibration
    bootstrap_tasks: int = Field(default=2, ge=1)  # tasks to calibrate before collecting more
    tasks_per_direction: int = Field(default=4, ge=1)  # accepted tasks a direction aims for
    max_tasks_per_direction: int = Field(default=8, ge=1)  # distinct tasks a direction may calibrate


class CalibrateConfig(_Cfg):
    """A task is kept when its reference solution scores high, an untouched workspace scores
    nothing, and the solver passes some but not all of its runs."""

    attempts: int = Field(default=4, ge=1)  # solver runs per calibration round
    # "pass_rate": share of passed runs (ratio >= grading.pass_ratio); "mean_ratio": mean score
    metric: Literal["pass_rate", "mean_ratio"] = "pass_rate"
    low: float = Field(default=0.25, ge=0, le=1)  # the metric must lie in [low, high]
    high: float = Field(default=0.75, ge=0, le=1)
    std_min: float = Field(default=0.1, ge=0)  # mean_ratio only: spread needed between runs
    oracle_min: float = Field(default=0.8, ge=0, le=1)  # the reference solution must reach this
    nop_max: float = Field(default=0.0, ge=0, le=1)  # an untouched workspace must stay at or below this
    parallel: int = Field(default=4, ge=1)  # executions at once per direction

    @model_validator(mode="after")
    def _range(self) -> CalibrateConfig:
        if self.low > self.high:
            raise ValueError("calibrate.low must not exceed calibrate.high")
        return self


class Concurrency(_Cfg):
    refine: int = Field(default=4, ge=1)
    build: int = Field(default=8, ge=1)
    execute: int = Field(default=16, ge=1)
    judge: int = Field(default=8, ge=1)


class PipelineConfig(_Cfg):
    attempts: int = Field(default=4, ge=1)  # executions per task
    agent_retries: int = Field(default=1, ge=0)  # re-runs of a local agent whose output failed its checks
    infra_retries: int = Field(default=2, ge=0)  # re-executions of an attempt after a serving-side failure
    concurrency: Concurrency = Concurrency()


class GradingConfig(_Cfg):
    pass_ratio: float = Field(default=0.8, ge=0, le=1)  # sum(score) / sum(max_score) needed to pass
    n_judges: int = Field(default=1, ge=1)  # per attempt; scores are combined item by item (median)
    # how a judge runs a command in the task's runtime (the execution side's job), e.g. exec-docker's
    # ``run_docker.py check``: ``{python}``, ``{config_dir}``, and ``{dir}`` (the judge's directory,
    # mounted as the working directory) / ``{dockerfile}`` (the task's Dockerfile or ""); the
    # judge's command follows after ``--``. Empty: judges check with what this machine has.
    runtime_command: list[str] = Field(default_factory=list)


class LeakageConfig(_Cfg):
    ngram: int = Field(default=8, ge=2)  # tokens: latin words / single CJK characters
    max_containment: float = Field(default=0.3, ge=0, le=1)
    min_shared_file_bytes: int = Field(default=256, ge=1)
    max_text_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    allow_unchecked_binaries: bool = False
    secret_containment: float = Field(default=0.5, ge=0, le=1)  # rubric / user_sim copied into shipped files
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
    run_root: Path
    prompts_dir: Path
    model: str | None = None  # one model for the whole process (local agents, executor, simulated user)
    feedback: Path | None = None  # input of the main flow (or --feedback)
    materials_dir: Path | None = None  # input of the main flow (or --materials)
    results_dir: Path | None = None  # raw evaluation results, for `trajevo feedback`
    benchmark_texts_dir: Path | None = None  # benchmark task texts (*.txt) for the leakage check
    sandbox_root: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "trajevo-sandbox")
    sandbox_check: bool = True  # refuse a sandbox below a git repo / CLAUDE.md (claude reads them upwards)
    template_vars: dict[str, str] = Field(default_factory=dict)
    agents: AgentsConfig
    executor: ExecutorConfig
    generation: GenerationConfig = GenerationConfig()
    collect: CollectConfig = CollectConfig()
    harness: HarnessConfig = HarnessConfig()
    hub: HubConfig = HubConfig()
    calibrate: CalibrateConfig = CalibrateConfig()
    pipeline: PipelineConfig = PipelineConfig()
    grading: GradingConfig = GradingConfig()
    leakage: LeakageConfig = LeakageConfig()
    export: ExportConfig = ExportConfig()

    @model_validator(mode="after")
    def _isolation(self) -> Config:
        def overlap(a: Path, b: Path) -> bool:
            a, b = a.resolve(), b.resolve()
            return a == b or a in b.parents or b in a.parents

        if overlap(self.sandbox_root, self.run_root):
            raise ValueError("sandbox_root must not overlap run_root")
        if self.benchmark_texts_dir is not None and overlap(self.benchmark_texts_dir, self.run_root):
            raise ValueError("benchmark_texts_dir must not overlap run_root (agents read run_root)")
        return self

    def require_benchmark_texts(self) -> Path:
        path = self.benchmark_texts_dir
        if path is None or not path.is_dir():
            raise ConfigError("benchmark_texts_dir is missing: the leakage check needs it (skills/task-texts)")
        return path

    def model_for(self, role: str) -> str | None:
        return self.agents.role(role).model or self.model


def _resolve(base: Path, value: object) -> object:
    if value is None:
        return None
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


_PATHS = ("run_root", "prompts_dir", "feedback", "materials_dir", "results_dir", "benchmark_texts_dir", "sandbox_root")


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    data = dict(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    base = path.parent
    for key in _PATHS:
        if key in data:
            data[key] = _resolve(base, data[key])
    roles = ((data.get("agents") or {}).get("roles") or {})
    for role in roles.values():
        if isinstance(role, dict) and role.get("skills"):
            role["skills"] = [_resolve(base, s) for s in role["skills"]]
    data["template_vars"] = {"config_dir": str(base), **data.get("template_vars", {})}
    return Config.model_validate(data)
