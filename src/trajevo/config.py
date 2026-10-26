"""Pipeline configuration loaded from YAML.

Relative paths are resolved against the directory of the config file.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

TEACHER_ROLES = ("feedback", "designer", "env_builder", "validator", "judge")
HARNESSES = ("student", "strong")
SUPPORTED_ROLLOUT_PROTOCOLS = ("openai_chat",)

# Environment variables a rollout CLI / setup.sh may see. Everything else (cloud API keys,
# tokens, proxies) is withheld from the student. Extend per harness with ``env_passthrough``.
DEFAULT_ENV_PASSTHROUGH = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "SHELL", "TMPDIR", "TZ",
    # Windows essentials (local tests / dry runs)
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "NUMBER_OF_PROCESSORS",
)
# setup.sh may need the network (pip/npm/git); the agent itself does not get these.
DEFAULT_SETUP_ENV_PASSTHROUGH = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL",
    "PIP_TRUSTED_HOST", "NPM_CONFIG_REGISTRY", "UV_INDEX_URL",
)


class _Cfg(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CliTemplate(_Cfg):
    """One way of invoking a CLI. ``{name}`` placeholders are filled at run time."""

    argv: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    stdin: bool = False  # send the prompt on stdin instead of via a ``{prompt}`` argv slot
    # Wire protocol a rollout template speaks; v1 can only extract trajectories from openai_chat.
    protocol: Literal["openai_chat", "anthropic", "openai_responses"] = "openai_chat"


class CliDefinition(_Cfg):
    teacher: CliTemplate | None = None
    rollout: CliTemplate | None = None


class RoleConfig(_Cfg):
    cli: str
    timeout_s: float = 1800
    concurrency: int = Field(default=4, ge=1)
    max_attempts: int = Field(default=2, ge=1)


class EndpointConfig(_Cfg):
    upstream: str  # e.g. http://a2-host:8000 (no trailing /v1)
    model: str
    api_key_env: str | None = None


class HarnessConfig(_Cfg):
    cli: str
    endpoint: str
    timeout_s: float = 3600
    concurrency: int = Field(default=8, ge=1)
    # Keep every segment inside the training window: serve the model with
    # --max-model-len = context_window and let the harness compact at compact_at_tokens.
    context_window: int = Field(default=32768, ge=1024)
    compact_at_tokens: int = Field(default=24000, ge=512)
    env_passthrough: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _compact_below_window(self) -> HarnessConfig:
        if self.compact_at_tokens >= self.context_window:
            raise ValueError("compact_at_tokens must be below context_window")
        return self


class GatewayConfig(_Cfg):
    host: str = "127.0.0.1"
    port: int = 8100
    public_url: str | None = None  # what CLIs connect to; defaults to http://host:port
    read_timeout_s: float = Field(default=600, gt=0)  # max silence on an upstream stream

    @property
    def url(self) -> str:
        return (self.public_url or f"http://{self.host}:{self.port}").rstrip("/")


class EvalConfig(_Cfg):
    diagnostic_dir: Path | None = None
    heldout_dir: Path | None = None
    # Where held-out rollouts, transcripts and grades are written. Must be outside run_root;
    # defaults to "<heldout_dir>_runs" next to the (secured) held-out set.
    heldout_out_dir: Path | None = None
    k: int = Field(default=1, ge=1)

    @property
    def heldout_runs(self) -> Path | None:
        if self.heldout_out_dir is not None:
            return self.heldout_out_dir
        if self.heldout_dir is None:
            return None
        return self.heldout_dir.with_name(f"{self.heldout_dir.name}_runs")


class RolloutConfig(_Cfg):
    k_student: int = Field(default=4, ge=1)
    k_strong: int = Field(default=2, ge=1)
    setup_timeout_s: float = 600
    # infra_error / setup_failed attempts are re-run on later invocations at most this many
    # times; after that the attempt is "abandoned" (excluded from pass rates, not an error).
    max_retries: int = Field(default=2, ge=0)
    setup_env_passthrough: list[str] = Field(default_factory=lambda: list(DEFAULT_SETUP_ENV_PASSTHROUGH))


class GradingConfig(_Cfg):
    pass_threshold: float = Field(default=0.8, ge=0, le=1)
    judge_votes: int = Field(default=1, ge=1)


class CurationConfig(_Cfg):
    cap_per_task: int = Field(default=2, ge=1)
    drop_too_easy: bool = True


class LeakageConfig(_Cfg):
    ngram: int = Field(default=8, ge=2)  # word shingles
    # Reject a task if this fraction of an eval task's shingles appears in it.
    max_containment: float = Field(default=0.3, ge=0, le=1)
    min_shared_file_bytes: int = Field(default=256, ge=1)  # identical files at least this big leak


class DesignConfig(_Cfg):
    max_tasks_per_iter: int = Field(default=50, ge=1)


class ExportConfig(_Cfg):
    # Drop segments longer than the training window. With ``tokenizer`` (a Hugging Face model
    # path, needs ``transformers``) the chat template is applied exactly; without it the length
    # is estimated from characters.
    max_tokens: int | None = Field(default=None, ge=256)
    tokenizer: str | None = None
    chars_per_token: float = Field(default=3.0, gt=0)


class TrajectoryConfig(_Cfg):
    # Lower-cased substrings of a *newly added* user message that mark a compaction request.
    # Calibrate in Phase 0 against real harness logs; avoid single generic words.
    compaction_markers: list[str] = Field(
        default_factory=lambda: ["summarize the conversation", "summary of the conversation"]
    )


class HooksConfig(_Cfg):
    # string.Template placeholders: $sft_path $pool_path $iter $next_iter (shell-quoted).
    train_cmd: str | None = None


class Config(_Cfg):
    run_root: Path
    pool_path: Path
    # Scratch space for rollouts and teacher attempts; must be outside run_root and the eval
    # sets. Its subdirectories are not listable (POSIX) and scratch names carry a random token.
    sandbox_root: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "trajevo-sandbox")
    sandbox_max_age_h: float = Field(default=24, gt=0)  # stale scratch (e.g. after a crash) is swept
    prompts_dir: Path | None = None
    seed_directions: Path | None = None
    max_error_ratio: float = Field(default=0.1, ge=0, le=1)  # per stage, before it counts as failed
    template_vars: dict[str, str] = Field(default_factory=dict)
    cli_templates: dict[str, CliDefinition]
    endpoints: dict[str, EndpointConfig]
    roles: dict[str, RoleConfig]
    harnesses: dict[str, HarnessConfig]
    gateway: GatewayConfig = GatewayConfig()
    eval: EvalConfig = EvalConfig()
    rollout: RolloutConfig = RolloutConfig()
    grading: GradingConfig = GradingConfig()
    curation: CurationConfig = CurationConfig()
    leakage: LeakageConfig = LeakageConfig()
    design: DesignConfig = DesignConfig()
    export: ExportConfig = ExportConfig()
    trajectory: TrajectoryConfig = TrajectoryConfig()
    hooks: HooksConfig = HooksConfig()

    @model_validator(mode="after")
    def _check_references(self) -> Config:
        for role in TEACHER_ROLES:
            if role not in self.roles:
                raise ValueError(f"roles.{role} is required")
            cli = self.roles[role].cli
            if cli not in self.cli_templates or self.cli_templates[cli].teacher is None:
                raise ValueError(f"roles.{role}: cli {cli!r} has no teacher template")
        for name in HARNESSES:
            if name not in self.harnesses:
                raise ValueError(f"harnesses.{name} is required")
            harness = self.harnesses[name]
            template = self.cli_templates.get(harness.cli)
            if template is None or template.rollout is None:
                raise ValueError(f"harnesses.{name}: cli {harness.cli!r} has no rollout template")
            if template.rollout.protocol not in SUPPORTED_ROLLOUT_PROTOCOLS:
                raise ValueError(
                    f"harnesses.{name}: cli {harness.cli!r} speaks {template.rollout.protocol!r}; "
                    f"v1 can only extract trajectories from {SUPPORTED_ROLLOUT_PROTOCOLS} (see README Phase 0)"
                )
            if harness.endpoint not in self.endpoints:
                raise ValueError(f"harnesses.{name}: unknown endpoint {harness.endpoint!r}")
        return self

    @model_validator(mode="after")
    def _check_isolation(self) -> Config:
        def overlap(a: Path, b: Path) -> bool:
            a, b = a.resolve(), b.resolve()
            return a == b or a in b.parents or b in a.parents

        run_root = self.run_root
        for name, path in {"sandbox_root": self.sandbox_root, "eval.heldout_out_dir": self.eval.heldout_runs}.items():
            if path is not None and overlap(path, run_root):
                raise ValueError(f"{name} ({path}) must not overlap run_root ({run_root})")
        heldout = self.eval.heldout_dir
        if heldout is not None and (heldout.resolve() == run_root.resolve() or run_root.resolve() in heldout.resolve().parents):
            raise ValueError("eval.heldout_dir must not be inside run_root")
        for name, path in {"eval.heldout_dir": heldout, "eval.heldout_out_dir": self.eval.heldout_runs}.items():
            if path is not None and overlap(path, self.sandbox_root):
                raise ValueError(f"sandbox_root must not overlap {name} ({path})")
        return self


_PATH_FIELDS = ("run_root", "pool_path", "sandbox_root", "prompts_dir", "seed_directions")
_EVAL_PATH_FIELDS = ("diagnostic_dir", "heldout_dir", "heldout_out_dir")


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
    if "eval" in data:
        data["eval"] = {
            k: (_resolve(base, v) if k in _EVAL_PATH_FIELDS else v) for k, v in data["eval"].items()
        }
    data["template_vars"] = {"config_dir": str(base), **data.get("template_vars", {})}
    return Config.model_validate(data)
