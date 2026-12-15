"""Data models for `ascendc_sandbox` — shared identically by TrajEvo (SFT) and RL trainers."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ModelEndpoint:
    """Model serving endpoint passed into the containerised agent.

    - In SFT data production (TrajEvo), points at TrajEvo's Model Gateway (which records raw HTTP
      exchanges for trajectory reconstruction).
    - In RL training (vime / Polar), points at the trainer's vLLM proxy / Polar Gateway (which
      captures token IDs & logprobs directly). When SSH reverse tunneling is enabled, Polar's
      `runtime.gateway_url_override` automatically rewrites the in-container base URL to
      `http://127.0.0.1:<tunnel_remote_port>`.
    """

    model_name: str
    base_url: str
    api_key: str = ""
    api_format: str = "anthropic_messages"  # "anthropic_messages" | "openai_chat" | "openai_responses"
    harness: str = "claude-code"  # "claude-code" | "codex"
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeConfig:
    """Backend runtime configuration delegated directly to `polar.runtime.create_runtime`.

    - `backend="remote_ssh"` uses `third_party/ProRL-Agent-Server`'s `RemoteSshRuntime`
      (async REST lifecycle + SSH/PEM disconnect recovery + reverse tunnel + optional `fast_init`
      container pool).
    - `backend="docker"` uses `polar.runtime.DockerRuntime` (local Docker + optional Ascend mount).
    """

    backend: str = "remote_ssh"  # "remote_ssh" | "docker"
    image: str = ""
    workdir: str = "/opt/workspace/agent_workdir"
    # Writable scratch root for collected artifacts (`<logs_dir>/artifacts`), verifier outputs
    # (`<logs_dir>/verifier`) and uploaded test harness (`<logs_dir>/tests`). Defaults to `/logs`;
    # non-root sandboxes (e.g. ma-user) must point it at a writable path such as `/home/<user>/logs`.
    logs_dir: str = "/logs"
    rest_api: dict[str, Any] = field(default_factory=dict)
    ssh: dict[str, Any] = field(default_factory=dict)
    fast_init: dict[str, Any] = field(default_factory=dict)
    ascend: dict[str, Any] = field(default_factory=dict)
    gateway_url: str = ""
    install_commands: tuple[str, ...] = ()
    skills_source: Path | None = None
    prepare_timeout_sec: float = 180.0
    extra_kwargs: dict[str, Any] = field(default_factory=dict)

    def to_polar_kwargs(self, *, gateway_url_override: str | None = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = dict(self.extra_kwargs)
        if self.backend == "remote_ssh":
            kwargs["rest_api"] = dict(self.rest_api)
            kwargs["ssh"] = dict(self.ssh)
            if self.fast_init:
                kwargs["fast_init"] = dict(self.fast_init)
            gw = gateway_url_override or self.gateway_url
            if gw:
                kwargs["gateway_url"] = gw
        elif self.ascend:
            kwargs["ascend"] = dict(self.ascend)
        return kwargs


@dataclass(frozen=True)
class TaskPackage:
    """Task directory consumed by `KernelSandbox` (matches TrajEvo's native task layout)."""

    root: Path
    name: str
    instruction: str
    environment_dir: Path
    tests_dir: Path
    solution_dir: Path | None = None
    docker_image: str = ""
    verifier_image: str = ""
    agent_timeout_sec: float = 7200.0
    verifier_timeout_sec: float = 7200.0
    separate_verifier: bool = True
    collect_commands: tuple[tuple[str, float], ...] = ()
    artifacts: tuple[Any, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentRunResult:
    """Result of executing the agent (or `nop` / `oracle`) inside the sampling container."""

    mode: str  # "agent" | "nop" | "oracle"
    return_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    elapsed_sec: float = 0.0
    artifacts_dir: Path | None = None
    collected_files: list[str] = field(default_factory=list)
    collect_error: str = ""
    agent_logs_dir: Path | None = None
    claude_sessions: list[Path] = field(default_factory=list)
    error: str = ""


@dataclass
class VerifyResult:
    """Structured verifier verdict suitable for both SFT (binary `passed`) and RL (rich reward
    shaping from `compiled`, `correctness_passed`, `geomean_speedup`, and `performance`)."""

    graded: bool
    passed: bool
    score: float
    rewards: dict[str, float] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    performance: dict[str, Any] | None = None
    reason: str = ""
    infra_error: bool = False
    return_code: int = 0
    stdout: str = ""
    stderr: str = ""
    elapsed_sec: float = 0.0


@dataclass
class EpisodeResult:
    """End-to-end result of one sampling + verification episode."""

    session_id: str
    task_name: str
    mode: str
    agent: AgentRunResult
    verify: VerifyResult
    work_dir: Path
    elapsed_sec: float = 0.0
    exception_type: str | None = None
    exception_message: str | None = None

    @property
    def passed(self) -> bool:
        return self.verify.graded and self.verify.passed

    @property
    def graded(self) -> bool:
        return self.verify.graded
