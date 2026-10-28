"""Configuration: environment facts + defaults + hard validation. Input of every tool.

Relative paths are resolved against the directory of the config file. Keep YAML files
ASCII-only (some Windows tools read them as GBK); put non-ASCII text in referenced files.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

SUPPORTED_ROLLOUT_PROTOCOLS = ("openai_chat", "anthropic")

# Environment variables a spawned CLI may see. Everything else (cloud API keys, the gateway
# admin token, tokens, proxies) is withheld. Extend per role/harness with ``env_passthrough``.
# HOME-like variables (environment.home_env_vars) and TEMP/TMP/TMPDIR are pointed into the
# session's scratch dir by spawn.
DEFAULT_ENV_PASSTHROUGH = (
    "PATH", "LANG", "LC_ALL", "TERM", "SHELL", "TZ", "USER", "LOGNAME",
    # Windows essentials
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR", "NUMBER_OF_PROCESSORS",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
)
LIBRARY_SKILLS = "@library"  # in roles.<role>.skills: every approved library skill
# Files and directories a harness reads as its own instructions or project config when they
# appear in (or below) its cwd. A task workspace must not contain them (they would steer the
# student outside the recorded prompt), and they never come back from a rollout (they would
# reach the judge as instructions). Matched by name, case-insensitively, at any depth.
DEFAULT_HARNESS_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude", ".mcp.json", "AGENTS.md", ".codex")
# Model-protocol paths the gateway forwards (relative to the endpoint's upstream); anything
# else (proxy admin routes, key management …) is refused and logged as blocked.
DEFAULT_ALLOWED_PATHS = ("v1/messages", "v1/messages/count_tokens", "v1/chat/completions")
# Raw tool-call text a server failed to parse into tool calls (model-family specific; env-adapt
# adjusts them for the student model in environment.unparsed_tool_call_patterns).
DEFAULT_UNPARSED_TOOL_CALL_PATTERNS = (r"^\s*<tool_call>", r"^\s*<\|tool_call",
                                       r'^\s*\{\s*"name"\s*:\s*"[^"]+"\s*,\s*"arguments"')


def _default_managed_policy_paths() -> list[Path]:
    """Where claude-code reads machine-wide managed settings / instructions (beat --settings)."""
    if sys.platform == "win32":
        root = Path("C:/Program Files/ClaudeCode")
    elif sys.platform == "darwin":
        root = Path("/Library/Application Support/ClaudeCode")
    else:
        root = Path("/etc/claude-code")
    return [root / name for name in ("managed-settings.json", "managed-mcp.json", "CLAUDE.md")]


class ConfigError(ValueError):
    pass


class _Cfg(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CliTemplate(_Cfg):
    """How to invoke a CLI. ``{name}`` placeholders are filled at run time."""

    argv: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    stdin: bool = True  # prompt on stdin (long / non-ASCII prompts survive any command line)
    protocol: Literal["openai_chat", "anthropic"] = "anthropic"


class EndpointConfig(_Cfg):
    upstream: str  # e.g. http://127.0.0.1:4000 (no trailing /v1)
    model: str
    api_key_env: str | None = None  # the gateway injects this secret; agents never see it


class RoleConfig(_Cfg):
    """A teacher role (any name). Runs with its own claude config dir and assembled skills.

    ``skills`` lists repository skills by name; ``@library`` adds every approved library skill.
    """

    cli: str = "claude"
    endpoint: str = "teacher"
    model: str | None = None  # defaults to the endpoint's model
    timeout_s: float = Field(default=1800, gt=0)
    skills: list[str] = Field(default_factory=lambda: [LIBRARY_SKILLS])
    env_passthrough: list[str] = Field(default_factory=list)
    context_window: int = Field(default=131072, ge=1024)
    compact_at_tokens: int = Field(default=100000, ge=512)
    settings: dict[str, Any] = Field(default_factory=dict)  # merged into settings.json (e.g. permissions)

    @model_validator(mode="after")
    def _compact_below_window(self) -> RoleConfig:
        if self.compact_at_tokens >= self.context_window:
            raise ValueError("compact_at_tokens must be below context_window")
        return self


class HarnessConfig(_Cfg):
    """A rollout harness (student / strong …). Its sessions never get skills."""

    cli: str = "claude"
    resume_cli: str = "claude_resume"
    endpoint: str
    timeout_s: float = Field(default=7200, gt=0)  # budget of a whole (multi-turn) dialogue
    context_window: int = Field(default=131072, ge=1024)
    compact_at_tokens: int = Field(default=100000, ge=512)
    env_passthrough: list[str] = Field(default_factory=list)
    # merged into settings.json. Not a network control: under bypassPermissions
    # permissions.deny is not enforced; offline rollouts need a generation side without egress.
    settings: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _compact_below_window(self) -> HarnessConfig:
        if self.compact_at_tokens >= self.context_window:
            raise ValueError("compact_at_tokens must be below context_window")
        return self


class EnvironmentConfig(_Cfg):
    """Facts about the target environment, written by skills/env-adapt.

    ``compaction_markers`` may start empty (env-adapt finds them by probing with spawn);
    trace and export refuse to run until they are set.
    """

    compaction_markers: list[str] = Field(default_factory=list)
    claude_config_dir_env: str  # env var that points claude-code at a config dir
    home_env_vars: list[str] = Field(min_length=1)  # e.g. HOME, USERPROFILE, APPDATA
    # Extra variables for harness sessions, rendered with {context_window} / {compact_at_tokens};
    # applied both as process env and in settings.json env (whichever the CLI honours).
    compaction_env: dict[str, str] = Field(default_factory=dict)
    unparsed_tool_call_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_UNPARSED_TOOL_CALL_PATTERNS))
    notes: str = ""


class GatewayConfig(_Cfg):
    host: str = "127.0.0.1"
    port: int = 8100
    public_url: str | None = None  # what CLIs connect to; defaults to http://host:port
    admin_url: str | None = None  # what tools register keys with; defaults to public_url
    read_timeout_s: float = Field(default=600, gt=0)
    admin_token_env: str = "TRAJEVO_GATEWAY_TOKEN"
    allowed_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_PATHS), min_length=1)

    @property
    def url(self) -> str:
        return (self.public_url or f"http://{self.host}:{self.port}").rstrip("/")

    @property
    def admin(self) -> str:
        return (self.admin_url or self.url).rstrip("/")


class ExternalEvalConfig(_Cfg):
    results_dir: Path | None = None  # raw results of the external benchmark (any format)
    task_texts_dir: Path | None = None  # benchmark task texts (*.txt), leakage index only


class CorpusConfig(_Cfg):
    dir: Path | None = None


class SkillsConfig(_Cfg):
    repo_dir: Path | None = None  # skills shipped with the repository
    library_root: Path | None = None  # agent-made skills: staging/ and approved/
    max_entries: int = Field(default=200, ge=1)
    max_skill_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)


class RolloutConfig(_Cfg):
    max_turns: int = Field(default=8, ge=1)
    sim_endpoint: str | None = None  # local side only (the simulated user runs there)
    sim_system_file: Path | None = None  # the [DONE] contract text (UTF-8 file)
    sim_done_marker: str = "[DONE]"
    sim_timeout_s: float = Field(default=600, gt=0)


class AuditConfig(_Cfg):
    """A locked, hand-graded anchor set the judge is checked against every iteration."""

    anchors_dir: Path | None = None  # None: no audit (export records "not configured")
    min_agreement: float = Field(default=0.9, ge=0, le=1)  # item-level agreement with the anchors
    mode: Literal["refuse", "warn"] = "refuse"  # what export does when the audit fails


class GradingConfig(_Cfg):
    pass_threshold: float = Field(default=0.8, ge=0, le=1)
    judge_role: str = "judge"  # export only accepts grades from spawn records of this role
    n_judges: int = Field(default=1, ge=1)  # export requires exactly this many grades per rollout
    audit: AuditConfig = AuditConfig()


class ValidationConfig(_Cfg):
    """What export requires of a task before any of its rollouts can become training data."""

    role: str = "validator"  # the review must come from a spawn record of this role
    output: str = "validation/validation.json"  # relative to the task dir; dest = its parent
    require_strong_pass: bool = True  # a rollout of a strong harness passed (recomputed from grades)
    strong_harnesses: list[str] = Field(default_factory=lambda: ["strong"])

    @model_validator(mode="after")
    def _output_inside_task(self) -> ValidationConfig:
        from pathlib import PurePosixPath, PureWindowsPath

        rel = self.output.replace("\\", "/")
        parts = PurePosixPath(rel).parts
        anchored = PurePosixPath(rel).anchor or PureWindowsPath(self.output).anchor or ":" in rel
        if anchored or any(p in ("", ".", "..") for p in parts) or len(parts) < 2:
            raise ValueError("validation.output must be <dir>/<file> inside the task dir")
        return self


class BuildConfig(_Cfg):
    require_blueprint: bool = True  # every task has a valid blueprint.json (``check task``)
    # workspace files larger than this must be written by a generator listed in the blueprint,
    # never typed out by the model
    inline_limit_bytes: int = Field(default=8 * 1024, ge=256)


class LineageConfig(_Cfg):
    max_rounds: int = Field(default=3, ge=1)  # how deep one derivation chain (hardening / easing) may go


class LeakageConfig(_Cfg):
    ngram: int = Field(default=8, ge=2)  # tokens: latin words / single CJK characters
    max_containment: float = Field(default=0.3, ge=0, le=1)
    min_shared_file_bytes: int = Field(default=256, ge=1)
    max_text_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    allow_unchecked_binaries: bool = False  # e.g. PDFs; images are always skipped
    # judging material (rubric / user_sim.md) inside the workspace
    secret_containment: float = Field(default=0.5, ge=0, le=1)
    secret_ngram: int = Field(default=6, ge=2)
    secret_min_field_tokens: int = Field(default=4, ge=1)


class ExportConfig(_Cfg):
    max_tokens: int | None = Field(default=131072, ge=256)
    tokenizer: str | None = None  # Hugging Face path of the student tokenizer (needs transformers)
    chars_per_token: float = Field(default=3.0, gt=0)
    max_pairs_per_task: int = Field(default=2, ge=0)


class Config(_Cfg):
    # local side only: the generation side runs gateway + spawn and needs neither
    run_root: Path | None = None
    pool_path: Path | None = None
    sandbox_root: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "trajevo-sandbox")
    sandbox_max_age_h: float = Field(default=24, gt=0)
    # Refuse a sandbox below a git repo or CLAUDE.md files (claude-code reads them upwards).
    # Only tests whose temp dirs live under HOME switch this off.
    sandbox_check: bool = True
    harness_files: list[str] = Field(default_factory=lambda: list(DEFAULT_HARNESS_FILES))
    managed_policy_paths: list[Path] = Field(default_factory=_default_managed_policy_paths)
    seed_directions: Path | None = None
    template_vars: dict[str, str] = Field(default_factory=dict)
    environment: EnvironmentConfig | None = None
    cli_templates: dict[str, CliTemplate]
    endpoints: dict[str, EndpointConfig]
    roles: dict[str, RoleConfig] = Field(default_factory=dict)
    harnesses: dict[str, HarnessConfig] = Field(default_factory=dict)
    gateway: GatewayConfig = GatewayConfig()
    external_eval: ExternalEvalConfig = ExternalEvalConfig()
    corpus: CorpusConfig = CorpusConfig()
    skills: SkillsConfig = SkillsConfig()
    rollout: RolloutConfig = RolloutConfig()
    grading: GradingConfig = GradingConfig()
    validation: ValidationConfig = ValidationConfig()
    build: BuildConfig = BuildConfig()
    lineage: LineageConfig = LineageConfig()
    leakage: LeakageConfig = LeakageConfig()
    export: ExportConfig = ExportConfig()

    @model_validator(mode="after")
    def _check_references(self) -> Config:
        for name, role in self.roles.items():
            if role.cli not in self.cli_templates:
                raise ValueError(f"roles.{name}: unknown cli {role.cli!r}")
            if role.endpoint not in self.endpoints:
                raise ValueError(f"roles.{name}: unknown endpoint {role.endpoint!r}")
        for name, harness in self.harnesses.items():
            for key in (harness.cli, harness.resume_cli):
                template = self.cli_templates.get(key)
                if template is None:
                    raise ValueError(f"harnesses.{name}: unknown cli {key!r}")
                if template.protocol not in SUPPORTED_ROLLOUT_PROTOCOLS:
                    raise ValueError(f"harnesses.{name}: cli {key!r} speaks unsupported {template.protocol!r}")
            resume = self.cli_templates[harness.resume_cli]
            if not any("{session_id}" in arg for arg in resume.argv):
                raise ValueError(f"harnesses.{name}: resume cli {harness.resume_cli!r} must pass {{session_id}}")
            if harness.endpoint not in self.endpoints:
                raise ValueError(f"harnesses.{name}: unknown endpoint {harness.endpoint!r}")
        if self.rollout.sim_endpoint is not None and self.rollout.sim_endpoint not in self.endpoints:
            raise ValueError(f"rollout.sim_endpoint: unknown endpoint {self.rollout.sim_endpoint!r}")
        return self

    @model_validator(mode="after")
    def _check_secrets_stay_out(self) -> Config:
        """The admin token and the upstream credentials must never reach a session."""
        # names compare case-insensitively, like the passthrough itself (Windows env is too)
        secrets = {n.upper() for n in (self.gateway.admin_token_env,
                                       *(e.api_key_env for e in self.endpoints.values() if e.api_key_env))}
        sessions = {**{f"roles.{n}": r.env_passthrough for n, r in self.roles.items()},
                    **{f"harnesses.{n}": h.env_passthrough for n, h in self.harnesses.items()}}
        for label, names in sessions.items():
            leaked = sorted(n for n in names if n.upper() in secrets)
            if leaked:
                raise ValueError(f"{label}.env_passthrough must not pass secrets {leaked}")
        return self

    @model_validator(mode="after")
    def _check_sandbox_age(self) -> Config:
        longest = max([r.timeout_s for r in self.roles.values()] + [h.timeout_s for h in self.harnesses.values()],
                      default=0)
        if self.sandbox_max_age_h * 3600 < longest + 3600:
            raise ValueError("sandbox_max_age_h must exceed the longest role/harness timeout by an hour "
                             "(older scratch dirs are swept as abandoned)")
        return self

    @model_validator(mode="after")
    def _check_isolation(self) -> Config:
        def overlap(a: Path, b: Path) -> bool:
            a, b = a.resolve(), b.resolve()
            return a == b or a in b.parents or b in a.parents

        run_root = self.run_root
        for name, path in {"sandbox_root": self.sandbox_root, "skills.library_root": self.skills.library_root}.items():
            if path is not None and run_root is not None and overlap(path, run_root):
                raise ValueError(f"{name} ({path}) must not overlap run_root ({self.run_root})")
        for name, path in {"skills.repo_dir": self.skills.repo_dir, "skills.library_root": self.skills.library_root}.items():
            if path is not None and overlap(path, self.sandbox_root):
                raise ValueError(f"{name} ({path}) must not overlap sandbox_root (scratch dirs are swept)")
        repo, library = self.skills.repo_dir, self.skills.library_root
        if repo is not None and library is not None and overlap(repo, library):
            raise ValueError("skills.repo_dir must not overlap skills.library_root (unreviewed skills live there)")
        anchors = self.grading.audit.anchors_dir
        if anchors is not None and run_root is not None and overlap(anchors, run_root):
            raise ValueError("grading.audit.anchors_dir must not overlap run_root (anchors never become data)")
        if anchors is not None and overlap(anchors, self.sandbox_root):
            raise ValueError("grading.audit.anchors_dir must not overlap sandbox_root")
        texts = self.external_eval.task_texts_dir
        if texts is not None and run_root is not None and overlap(texts, run_root):
            raise ValueError("external_eval.task_texts_dir must not overlap run_root")
        if texts is not None and overlap(texts, self.sandbox_root):
            raise ValueError("external_eval.task_texts_dir must not overlap sandbox_root")
        return self

    # --- hard requirements, checked where a tool needs them --------------------
    def require_environment(self) -> EnvironmentConfig:
        if self.environment is None:
            raise ConfigError("config has no `environment` section: run skills/env-adapt first")
        return self.environment

    def require_compaction_markers(self) -> list[str]:
        markers = self.require_environment().compaction_markers
        if not markers:
            raise ConfigError("environment.compaction_markers is empty: finish skills/env-adapt (item 2) first")
        return markers

    def require_run_root(self) -> Path:
        if self.run_root is None:
            raise ConfigError("run_root is not set (needed on the local side)")
        return self.run_root

    def require_pool_path(self) -> Path:
        if self.pool_path is None:
            raise ConfigError("pool_path is not set (needed by export on the local side)")
        return self.pool_path

    def require_sim_endpoint(self) -> str:
        if self.rollout.sim_endpoint is None:
            raise ConfigError("rollout.sim_endpoint is not set (needed by `trajevo sim` on the local side)")
        return self.rollout.sim_endpoint

    def require_task_texts(self) -> Path:
        path = self.external_eval.task_texts_dir
        if path is None or not path.is_dir():
            raise ConfigError(
                "external_eval.task_texts_dir is missing or not a directory: the leakage index needs it "
                "(run skills/task-texts first)"
            )
        return path

    def side_endpoints(self, side: str) -> list[str]:
        """Endpoints a side serves: the generation side only runs the rollout harnesses."""
        if side == "generation":
            return sorted({h.endpoint for h in self.harnesses.values()})
        return sorted(self.endpoints)

    def require_role(self, name: str) -> RoleConfig:
        if name not in self.roles:
            raise ConfigError(f"unknown role {name!r}; configured: {sorted(self.roles)}")
        return self.roles[name]

    def require_harness(self, name: str) -> HarnessConfig:
        if name not in self.harnesses:
            raise ConfigError(f"unknown harness {name!r}; configured: {sorted(self.harnesses)}")
        return self.harnesses[name]


_PATH_FIELDS = ("run_root", "pool_path", "sandbox_root", "seed_directions")
_PATH_LISTS = ("managed_policy_paths",)
_NESTED_PATHS = {
    "external_eval": ("results_dir", "task_texts_dir"),
    "corpus": ("dir",),
    "skills": ("repo_dir", "library_root"),
    "rollout": ("sim_system_file",),
}


def _resolve(base: Path, value: object) -> object:
    if value is None:
        return None
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    base = path.parent
    data = dict(raw)
    for key in _PATH_FIELDS:
        if key in data:
            data[key] = _resolve(base, data[key])
    for key in _PATH_LISTS:
        if key in data:
            data[key] = [_resolve(base, v) for v in data[key] or []]
    for section, keys in _NESTED_PATHS.items():
        if section in data and isinstance(data[section], dict):
            data[section] = {k: (_resolve(base, v) if k in keys else v) for k, v in data[section].items()}
    audit = (data.get("grading") or {}).get("audit")
    if isinstance(audit, dict) and audit.get("anchors_dir") is not None:
        data["grading"] = {**data["grading"], "audit": {**audit, "anchors_dir": _resolve(base, audit["anchors_dir"])}}
    data["template_vars"] = {"config_dir": str(base), **data.get("template_vars", {})}
    return Config.model_validate(data)
