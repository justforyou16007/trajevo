> 历史设计记录：已由 0.8 重构替代。当前目标仅为 tau2-bench 和 AutomationBench；参见 implementation-0.8.md。

# TrajEvo 0.7：计划、参考、数据格式与代码

> 状态（2026-10-31）：代码已完成并在本地提交（`836e16f`，0.7.0，未推送），测试 125 项全部通过（含 Docker 测试）。真实流程尚未运行；试点配置已就绪，等待确认后启动。

## 1. 目标与问题

TrajEvo 是一条从测评反馈到训练轨迹的数据流水线，目标是给被训练模型 **Qwen3.5-35B-A3B** 生产 agent 训练数据（SFT 轨迹为主）。全流程统一使用 **deepseek-v4.1-flash-1017**：出题、做题、判分、模拟用户都用它。

前两轮用旧流程（`trajevo run`：场景 → 细化 → 任务）实跑，暴露了三个问题：

| 轮次 | 结果 | 问题 |
|---|---|---|
| 第一轮 | 4 题 8 次执行全部通过，全部 `too_easy` | 数据是出题人用脚本合成的 JSON，采集的真实材料一份都没进题 |
| 第二轮 | 已改为真实文件进题（0.6.0）；6 题 11 条轨迹，得分 0.98–1.0，全部 `too_easy` | 出题后没有任何环节会因为"太简单"把题打回；rubric 能否区分好坏解从未被验证；流程由人逐段驱动，材料一次性采齐（195 份里真正进题的只有十几份） |

0.7.0 针对这三点重做了主流程：

- **难度闭环**：做题结果回流给出题方，太简单、太难都要改。
- **判分先验证**：用参考解和空做检验 rubric。
- **流程自动驱动**：一条命令跑完，材料按需采集。

## 2. 参考的论文与项目

| 来源 | 链接 | 借鉴了什么 |
|---|---|---|
| **AutoEnvScaling**（Automating the Data Flywheel with Terminal Agents） | https://arxiv.org/abs/2610.14163 | 把"设计环境"做成 agent 在 sandbox 里的任务；准入 = 验证（参考解满分、空解失败）+ 校准（solver 均值在 [0.25, 0.75]）；按 solver 的失败轨迹回炉，最多改 2 次。本项目的校准阈值和回炉轮数直接取自这里 |
| **Harbor**（Terminal-Bench 团队的评测框架） | https://github.com/harbor-framework/harbor | 任务格式（`task.toml` / `instruction.md` / `environment/` / `solution/solve.sh` / `tests/`）；`create-task` skill 的出题流程（oracle 跑参考解必须 1.0）；Reward Kit（程序化检查 + judge 混合判分）；模拟用户用 `chat` 命令与被测 agent 通信（本项目的 `trajevo-env` 参考了这种"薄 CLI"做法） |
| **Recursive Self-Rewrite (RSR)** | https://arxiv.org/abs/2610.02826 | 全程同一个模型；训练数据不能带 harness 特有的控制逻辑；私有指导（runbook）不进训练数据。本项目对应：轨迹从网关日志还原完整上下文、检查 harness 泄漏、rubric 和模拟用户剧本不进训练数据 |
| **SkillsBench** | https://github.com/benchflow-ai/skillsbench（arXiv 2602.12670） | 本地数据集 `D:\Docker\Sessions\Skillsbench\...\skillsbench-1.1-v2-cc`（87 题）：每题带真实文件和 skills；`task.toml` 标注 modality / skill_type。真实文件进 workspace、feedback 写明任务类型都来自这里 |
| **τ²-bench / τ²-bench-Verified** | https://github.com/sierra-research/tau2-bench，https://github.com/amazon-agi/tau2-bench-verified | 目标测评之一：多轮、政策约束、MCP 式工具、模拟用户 |
| **AutomationBench** | https://github.com/zapier/AutomationBench | 目标测评之一：单轮跨应用自动化，终态断言、大量否定断言 |
| Trace2Env | https://arxiv.org/abs/2610.06100 | 背景阅读（用 agent 模拟环境），未直接采用 |
| MLExpert | https://arxiv.org/abs/2610.22344 | 背景阅读（长程 MLE agent 的训练），未直接采用 |

## 3. 现在的流程

```
阶段一（可选）trajevo feedback
  benchmarks.md / 测评结果 / 上一轮 stats.json  ──►  feedback.md（每个方向一张任务类型表）
                                                     + benchmark-texts/（防泄漏用的测评题面）

阶段二 trajevo data --iter N [--directions 2]
  hub：解析 feedback.md 的方向，每个方向起一个方向环境（并行，hub.directions_in_parallel）
  │
  ├─ 方向环境（容器，skills/exec-env；一个长 agent 会话，deepseek…[1M]，不压缩）
  │    采集少量真实文件 → 按 Harbor 格式写题 → trajevo-env check → trajevo-env calibrate
  │    → 读报告 → 改题 / 补材料 / 出新题 → …… 直到通过 hub.tasks_per_direction 道题
  │    （只能通过 trajevo-env 请求宿主，拿不到 Docker）
  │
  ├─ 宿主服务（service.py；每个方向一个 token）
  │    check：Harbor 布局、内部格式、任务类型与方向一致、真实文件确实进了题、MCP 能启动、与测评题不雷同
  │    calibrate：先给题拍快照，再做三项检查（见下表）；写报告到 reports/<题>/r<k>.md
  │
  └─ 导出：sft.jsonl、rollouts.jsonl、tasks/（Harbor 格式）、stats.json、summary.json
```

**校准**（每道题每一轮）：

| 检查 | 做法 | 通过条件（默认） |
|---|---|---|
| 参考解 | `solution/solve.sh` 在任务运行环境里离线运行（`run_docker.py solve`），judge 按 rubric 打分 | 得分率 ≥ 0.8 |
| 空做 | 原样的工作目录交给 judge | 得分率 ≤ 0 |
| 做题 | deepseek 在离线容器里做 4 次（128K 压缩），每次 judge 打分 | 通过率（得分率 ≥ 0.8 的次数占比）∈ [0.25, 0.75] |

- 判定结果有六种：`accepted` / `too_easy` / `too_hard` / `oracle_failed` / `nop_nonzero` / `broken`。
- 每道题最多 3 轮（`hub.max_rounds = 2` 次返工）。
- 如果有执行因基础设施失败或判分失败而缺证据，这一轮不出判定、不计轮数。

**并发**：每个方向最多 4 个执行容器（`calibrate.parallel`），全局最多 4 个（`hub.max_containers`，受本机 8 GB Docker VM 限制）；judge 共享 `pipeline.concurrency.judge`。

**模型与上下文**：

- **方向环境**：`deepseek-v4.1-flash-1017[1M]`，claude-code 按 1M 计算，不压缩。
- **做题**：`deepseek-v4.1-flash-1017`，claude-code 设置 `autoCompactWindow: 128000`。
- **codex（备选 harness）**：`-c model_context_window=128000 -c model_auto_compact_token_limit=128000`，`wire_api = "responses"`。
- 上游收到的模型名不带后缀（relay 不认 `[1M]`）。

## 4. 数据格式

### 4.1 feedback.md（阶段一产物）

自由 markdown。每个环境方向写成 `### 方向 N：标题`，下面一张任务类型表，字段固定，内容自由：

| 字段 | 内容 |
|---|---|
| 交互 | 单轮 / 多轮（多轮时写明模拟用户的角色） |
| 是否带 skills | 是 / 否 + 原因 |
| 是否带 MCP | 是 / 否 + 原因 |
| 数据 | 模态与文件格式、真实数据的来源类型 |
| 运行环境 | 需要的软件、是否联网 |

feedback 只决定任务类型；具体的 skills 和 MCP 由出题时设计。代码会校验"交互 / skills / MCP"三项必须能解析成明确值。

### 4.2 材料（方向环境的工作目录 `materials/`）

`materials/manifest.jsonl`，每份材料一行：

```json
{"file": "finance/ledger_2024q3.xlsx", "kind": "data", "format": "xlsx", "source": "https://…", "license": "OGL-UK-3.0", "notes": "…"}
```

- `kind` 取 `data` / `document` / `code` / `media` / `reference`，其中 `reference` 不超过一半。
- 不收 LLM 对话数据集和合成数据集。

### 4.3 题目（Harbor 布局 + TrajEvo 扩展）

```
tasks/<题名>/                         小写字母、数字、-
  task.toml
    [task]      name, description
    [metadata]  mode = "single"|"multi", max_turns（多轮）, language, workdir_name, difficulty, modality
    [[metadata.data_sources]]  file（相对 environment/）, material（相对 materials/）,
                               use = "as_is"|"excerpt"|"generated", source, license, modified
    [agent]     timeout_sec
  instruction.md     用户请求（多轮时为第一句）
  rubric.json        {"items": [{"id", "criterion", "max_score", "guide"}]}，judge 用，agent 看不到
  user_sim.md        仅多轮：模拟用户剧本，agent 看不到
  environment/
    Dockerfile       可选，只装运行环境（FROM ubuntu:24.04 | 22.04）
    workspace/       agent 的工作目录（真实文件），拷到 /workspace/<workdir_name>/
    skills/<名>/SKILL.md (+ scripts/)
    mcp/servers.json + 服务 + 数据    agent 只能经工具访问（mcp 用户、权限 700）
  solution/solve.sh  参考解；可用 $WORKDIR / $MCP_DIR / $SOLUTION_DIR
  tests/             可选：确定性检查脚本
```

### 4.4 校准报告（`reports/<题>/r<k>.md` 与 `.json`）

报告包含以下内容，方向环境按它改题：

- 判定与原因；
- 参考解得分与 judge 逐条理由，以及 solve.sh 的输出；
- 空做时得分不为 0 的条目；
- 每次做题的得分、是否通过、transcript；
- 薄弱的 rubric 条目。

### 4.5 导出（`runs/iter-NNN/export/`）

**`sft.jsonl`**：只收通过校准的题里得分达标且干净的执行，按压缩切段。每行一段：

```json
{"messages": [{"role": "system", "content": "…"},
              {"role": "user", "content": "…"},
              {"role": "assistant", "content": "…", "tool_calls": [{"id": "…", "type": "function",
                "function": {"name": "Read", "arguments": "{\"file_path\": \"…\"}"}}]},
              {"role": "tool", "tool_call_id": "…", "content": "…"}],
 "tools": [{"type": "function", "function": {"name": "…", "description": "…", "parameters": {…}}}],
 "meta": {"iter": 3, "task_id": "d02-xxx", "direction": "d02", "task": "xxx", "round": 0, "verdict": "accepted",
          "attempt": "a0", "mode": "single", "ratio": 1.0, "turns": 1, "segment": 0,
          "chain_type": "main|continuation|compaction|subagent", "compacted": false, "n_tokens": 46618}}
```

- 消息是从记录网关日志还原的、模型实际收到的完整请求（系统提示、工具定义、全部历史），不是 harness 自己的日志，也不转 ATIF。
- 模拟用户的调用和 harness 辅助调用不进训练数据。
- 超过 `export.max_tokens`（131072）的段丢弃。

**`rollouts.jsonl`**：所有判过分的校准执行（主对话），meta 里带 `ratio` / `passed` / `clean` / `round_verdict`，用于分析或构造偏好数据。

**`tasks/<方向>-<题>/`**：通过校准的题，Harbor 格式：
- `environment/Dockerfile` 负责把 workspace、skills、mcp 放到位；
- `[[environment.mcp_servers]]` 写好 MCP 配置；
- `tests/test.sh` + `tests/rubric.toml`：rubric 转成 Reward Kit 的 agent judge（每条 numeric 0..max_score，按 max_score 加权）；
- `DATA_SOURCES.md` 列出数据来源。

已用 harbor 0.25 的 `Task` 和 harbor-rewardkit 0.2 的 judge 模型验证过格式。

**`stats.json` / `summary.json`**：每个方向、每道题的轮次与判定、参考解和空做得分、薄弱条目、真实文件，供下一轮 feedback 使用。

## 5. 代码

仓库 `D:\lessons\trajevo`（GitHub 私有库 fyf3/trajevo，分支 main）。

```
src/trajevo/
  hub.py         trajevo data：方向并行、方向会话（容器或本机）、导出
  service.py     宿主服务（trajevo-env 的另一端）：check、快照、校准任务、报告；token、拒绝链接
  calibrate.py   校准：参考解 / 空做 / 做题 N 次，判定，缺证据不出判定
  directions.py  feedback.md → 方向与任务类型
  harbor.py      Harbor 布局 ↔ 内部格式；导出（task.toml、Dockerfile、Reward Kit judge）
  judging.py     本地 agent 的提示与重试；judge
  generate.py    任务格式校验、真实文件核对、MCP 冒烟检查（在任务运行环境里执行）、交接目录
  trajectory.py  调用执行方；从网关日志还原上下文、切段、状态与轮次核对
  accept.py      判分汇总与导出（SFT 收集器）
  leakage.py     防泄漏（8-gram 比对，读得懂 Office/PDF/压缩包/二进制）
  agent.py       本地 agent 会话（私有配置目录/HOME、最小环境、进程树管理）
  pipeline.py    trajevo run（旧的场景流水线，保留）；feedback / collect 命令
  config.py  cli.py  fsutil.py

skills/
  exec-env/      方向环境：images/env.Dockerfile（共享镜像）、scripts/run_env.py、scripts/trajevo_env.py
  exec-docker/   执行方：每次执行一个不联网的容器；run_docker.py solve（参考解）、check（judge 用）
  exec-local/    本机执行方示例、记录网关（gateway.py）、模拟用户
  author-task/   出题指南（Harbor 格式、data_sources、参考解、rubric 写法、报告解读）
  feedback/  collect/  fetch-github/  fetch-hf/  fetch-arxiv/  task-texts/  mcp-template/

prompts/
  direction.md   方向环境的工作循环
  judge.md       judge 的打分规则
  scenarios.md  refine.md  builder.md   旧流水线
```

**安全边界**：

- 方向环境拿不到 Docker 权限。
- 出题人写的 MCP 代码在任务运行环境里离线执行，不在宿主机上带凭据运行。
- 模型密钥只在记录网关里，agent 只看到占位符。
- 在本机直接运行方向会话需要显式设置 `hub.local_session: true`。

**测试**：`.venv/Scripts/python -m pytest -q`，125 项。端到端测试用假模型、假 claude 和真实的服务、`trajevo-env`、`run.py solve` 跑完整的 `trajevo data`；Docker 测试在本机 Docker Desktop 上运行。

**变更记录**：`CHANGELOG.md` 的 0.7.0 条目（功能、设计理由、评审修复、注意事项）。

## 6. 试点（待启动）

| 项 | 值 |
|---|---|
| 配置 | `D:\lessons\trajevo-data\config-003.yaml`、`exec-003.yaml` |
| 命令 | `trajevo data --config config-003.yaml --iter 3 --directions 2` |
| 方向 | 方向 2：表格建模与金融经济分析（单轮，带 skills，不带 MCP；xlsx 公式、透视表、官方统计数据） |
| 目标 | 2 道题通过校准；每方向最多 4 道题，每题最多 3 轮 |
| 资源 | 方向容器 1 CPU / 1.5 GB；执行容器 2 CPU / 1.5 GB；全局最多 4 个 |

要观察的点：

1. 方向会话是否按"先少量、再按报告补"的节奏采集；
2. 校准报告能否驱动有效的改题；
3. 参考解与空做两道门是否过严；
4. 通过的题里，执行轨迹的质量；
5. 实际成本。

## 7. 风险与待定

- **判分偏差**：出题、做题、判分是同一个模型。校准能拦住"太简单"，拦不住 judge 自身的偏差；需要时可用 `agents.roles.judge.model` 单独换 judge。
- **成本**：deepseek 实测一次简单会话约 1–2 美元；每题包含出题、参考解、空做、4 次做题和各次判分，粗估 10–20 美元，外加方向会话本身。
- **空做必须 0 分偏严**：rubric 不能有"文件存在"这类本来就成立的条目，返工率可能偏高；必要时调高 `calibrate.nop_max`。
- **本机资源**：8 核 / Docker VM 8 GB，全局并发只能到 4。
- **原生 Linux 部署**：Docker 下要把 `hub.bind_host` 设成网桥地址（Docker Desktop 下默认值可用）。
