# `ascendc-sandbox`

独立的 Ascend C 算子采样与验证沙箱包，底层完全基于 `ProRL-Agent-Server` (`polar.runtime`)，**不依赖 TrajEvo，也不依赖 Harbor**。

TrajEvo（SFT 数据生产）与 RL 训练框架（如 `vime-ascendc` / Polar）直接共用这同一个包，确保容器启动、工作区初始化、极简 `CLAUDE.md` + `.cannbot/` 分级文档、Claude Code 采样、纯源码收集与独立验证器判分 100% 对齐。

## 安装（RL 训练侧独立使用）

```bash
# 1. 安装 ProRL-Agent-Server (polar.runtime)
pip install -e /path/to/trajevo/third_party/ProRL-Agent-Server

# 2. 安装 ascendc-sandbox
pip install -e /path/to/trajevo/packages/ascendc-sandbox
```

## 快速示例（RL rollout 调用）

```python
import asyncio
from pathlib import Path
from ascendc_sandbox import KernelSandbox, ModelEndpoint, RuntimeConfig

async def main() -> None:
    sandbox = KernelSandbox(
        RuntimeConfig(
            backend="remote_ssh",
            image="vime-a2-sandbox:1.0.0",
            workdir="/home/ma-user/trajevo-work",
            logs_dir="/home/ma-user/trajevo-logs",   # 非 root 沙箱必须指向可写目录
            rest_api={
                "base_url": "https://your-provider/api",
                "auth_token": "<TOKEN>",
                "start_timeout_sec": 900.0,
                "stop_timeout_sec": 600.0,
                "delete_timeout_sec": 600.0,
                "create_max_attempts": 3,
            },
            ssh={
                "pem_path": "/path/to/env.pem",
                "user": "ma-user",
                "session_dir": "/home/ma-user/polar/session",
                "reverse_tunnel_enabled": True,
                "tunnel_remote_port": 18100,
                "exec_detached": True,
            },
            # 可选：开启复用容器池，避免每次 5-10 分钟重建
            fast_init={
                "enabled": True,
                "pool_size": 4,
                "acquire_timeout_sec": 7200.0,
            },
            skills_source=Path("/path/to/trajevo/src/trajevo/resources/kernel/cannbot/skills.tar.gz"),
            install_commands=("npm install -g @anthropic-ai/claude-code@2.1.153",),
        )
    )

    episode = await sandbox.run_episode(
        task_or_dir=Path("/path/to/tasks/10_Relu"),
        session_id="rl-step001-relu-g0",
        work_dir=Path("/tmp/rl_episodes/relu_g0"),
        model=ModelEndpoint(
            model_name="qwen3-coder",
            base_url="http://127.0.0.1:8200",  # 指向 RL 推理代理 / Polar Gateway
            api_key="rl-token",
            harness="claude-code",
        ),
    )

    print("graded:", episode.graded, "passed:", episode.passed, "score:", episode.verify.score)
    print("performance:", episode.verify.performance)
    print("native claude logs:", episode.agent.claude_sessions)

asyncio.run(main())
```

## 分步原子接口（供 RL 异步调度）

除了 `run_episode()`，也可以按阶段单独调用：

1. `runtime, workdir = await sandbox.start_env(task, session_id=..., session_dir=..., role="agent")`
2. `agent_res = await sandbox.run_agent(runtime, workdir, task, mode="agent", model=endpoint)`
3. `artifacts_dir, logs_dir, sessions = await sandbox.collect_artifacts(runtime, workdir, task, work_dir)`
4. `await runtime.stop()`
5. `verify_res = await sandbox.verify(task, artifacts_dir, session_id=..., work_dir=...)`
