# TrajEvo

从测评反馈到训练轨迹的数据生产流水线。主流程分两个阶段，一条命令跑完：

```
阶段一（可选）            阶段二：trajevo data
feedback  ──►  feedback.md ──►  每个方向一个环境（并行）                         ──►  sft.jsonl / rollouts.jsonl
（测评题/结果）  （方向 + 任务类型）   采集真实文件 → 写题 → 送检 → 校准 → 按报告改题      tasks/（Harbor 格式）
```

- **阶段一 `trajevo feedback`**：基于测评题目（`--benchmarks`）或测评结果写出 feedback.md，每个方向一张任务类型表（单轮/多轮、是否带 skills、是否带 MCP、数据）。`trajevo data` 发现没有 feedback.md 时会先跑它。
- **阶段二 `trajevo data`**：每个方向一个**方向环境**——一个长时间运行的 agent 会话（`prompts/direction.md`，默认 1M 上下文、不压缩），自己实时采集真实文件、按 Harbor 格式写题，通过 `trajevo-env` 命令请求送检和**校准**，再按校准报告改题、补材料，直到这个方向有足够多通过校准的题。会话拿不到 Docker：容器都由 hub 启动。
- **校准**（参考 AutoEnvScaling 的准入）：参考解（`solution/solve.sh`）在任务的运行环境里跑，judge 得分要 ≥ `calibrate.oracle_min`；原样的工作目录要 ≤ `calibrate.nop_max`；被训练的模型做 `calibrate.attempts` 次，通过率要落在 `[low, high]`。不满足就把报告（分数、judge 逐条理由、每次的 transcript）交回方向环境。
- **并发**：方向之间并行（`hub.directions_in_parallel`），每个方向同时最多 `calibrate.parallel` 个执行容器，全局最多 `hub.max_containers` 个。
- **执行交给执行方**：容器、网络隔离、MCP 隔离由执行方的 skill 负责（`exec-docker`：不联网的容器；`exec-env`：方向环境的容器与共享镜像）。
- **轨迹是完整上下文**：从记录网关的日志还原模型真正看到的请求（系统提示、工具、压缩、子 agent），不是 harness 自己的日志格式。
- **全程同一个模型**：顶层 `model`；`harness.direction_model`（例如 `xxx[1M]`）用于方向环境，`harness.solve_model` 用于做题（做题的压缩窗口在执行方的 harness 设置里，例如 claude-code 的 `autoCompactWindow: 128000`）。

旧的场景流水线（`trajevo run`：场景 → 细化 → 任务，材料先由 `trajevo collect` 采好）仍保留，见下文。

## trajevo data

```
<run_root>/iter-NNN/
  data.json                  用了哪份 feedback、跑了哪些方向、每个方向的结果
  directions/<d>/
    work/                    方向环境的工作目录：materials/、tasks/<题>/（Harbor 格式）、reports/
    rounds/<题>/r<k>/        每轮校准的快照、内部格式、交接目录、cal/（oracle、nop、attempts、calibration.json）
    state.json  session/
  export/
    sft.jsonl                通过校准的题里，得分达标且干净的执行轨迹（按段切开的完整上下文）
    rollouts.jsonl           所有判过分的校准执行（主对话），带得分，便于分析与偏好数据
    tasks/<d>-<题>/          通过校准的题，Harbor 格式（tests/ 里是 rubric 转成的 Reward Kit judge）
    stats.json  summary.json
```

题目格式（Harbor 布局 + TrajEvo 的 rubric / 模拟用户剧本），见 `skills/author-task/SKILL.md`：

```
tasks/<题>/
  task.toml        [metadata] mode / max_turns / language / workdir_name / [[data_sources]]（真实文件来自哪份材料、as_is/excerpt）
  instruction.md   rubric.json   user_sim.md（仅多轮）
  environment/     Dockerfile（可选，只装运行环境）、workspace/（真实文件）、skills/、mcp/
  solution/solve.sh  tests/（可选）
```

送检（`trajevo-env check`）会检查：Harbor 布局、内部格式、任务类型与方向一致、`data_sources` 声明的真实文件确实在题里（字节一致或大部分内容来自原文件）、MCP 能启动、与测评题面不雷同。校准在送检通过的快照上进行，方向环境改动工作目录不影响正在进行的校准。

## trajevo run（场景流水线）

| 阶段 | 调模型的部分（并行） | 代码处理 |
|---|---|---|
| **1. 生成数据** | 场景（1 次）→ 细化（每个场景 1 次）→ 任务（每个细化场景 1 次） | 开始前筛掉命中测评题面的材料；每层校验与去重；任务做格式检查和泄漏检查，不过就带着问题重做 |
| **2. 获取轨迹** | 执行（每题 k 次，执行方完成，含多轮的模拟用户） | 交接目录按组件整理（不含 rubric、不含内部编号）；取回后从 gateway 日志还原模型真正看到的上下文，按压缩切段，核对轮次 |
| **3. 验收** | 判分（每次执行 n 个 judge） | 按得分率判通过；导出通过且干净的轨迹；写 stats.json 给下一轮 feedback |

每道题是一条串行链（build → 交接 → k 次执行 → 还原 → 判分），所有题并发；层与层之间没有屏障（一个场景细化完，它的题马上开始搭）。每类调用有自己的并发上限：`pipeline.concurrency: {refine, build, execute, judge}`。产物已存在的步骤会跳过，中断后重跑即可续上。

### 生成的三层

| 层 | 产物 | 字段 |
|---|---|---|
| 场景 | `scenarios.jsonl` | `domain, capability, mode(single/multi), with_skills, with_mcp, substrate(files/tools/mixed), modality, runtime, rationale` |
| 细化 | `variants/<场景>.jsonl` | `situation, persona, materials[{file, use: as_is/excerpt/reference}], challenge, difficulty` |
| 任务 | `tasks/<任务>/` | 完整环境（下节） |

编号由代码分配（`s01`、`s01-v2`）。场景层只看材料索引；细化层选定材料及用法；出题人只拿到它那条情境选中的材料。

**任务的工作对象是采集来的真实文件。** feedback 为每个方向写明任务类型（单轮/多轮、是否带 skills、是否带 MCP、数据类型）；场景继承这些类型，至少一半场景以真实文件为工作对象（`generation.min_file_share`）；细化时标为 `as_is` / `excerpt` 的材料必须原样（或原样截取）进入任务，代码逐份核对（字节一致 / 大部分内容来自原文件），没进入就打回重做，结果记在 `build.json` 和 `stats.json`。具体的 skills 和 MCP 工具由出题人按任务设计；场景要求带的必须有，不要求的不能有。

### 环境格式

```
tasks/<任务>/
  task.json        {"id", "mode": "single"|"multi", "max_turns"(multi), "language", "workdir_name",
                    "data_sources": [{"file", "source", "license", "modified"}], "notes"}
  instruction.md   用户的请求（多轮时是第一轮）；路径相对于工作目录
  rubric.json      {"items": [{"id", "criterion", "max_score": 5, "guide"}]}  只留本地
  Dockerfile       可选：只描述运行环境，不 COPY 任务文件
  workspace/       采集来的真实文件（原样或截取）及其它工作文件 → <prefix>/<workdir_name>/
  skills/<名字>/    可选：装到 harness 的 skills 目录
  mcp/servers.json 可选：执行方先启动服务（{mcp_dir} / {workdir} 占位符）
  user_sim.md      多轮必需：模拟用户的剧本，只给模拟用户
```

- **工作目录映射**：执行方提供前缀 `prefix`，`workspace/` 原样拷到 `<prefix>/<workdir_name>/`，agent 就在这里工作。`workdir_name` 是中性的名字，内部编号不会出现在 agent 能看到的地方。
- **判分**：judge 逐条给 `0..max_score` 的分数和理由；多个 judge 时逐条取中位数；得分率 = Σscore / Σmax_score ≥ `grading.pass_ratio`（默认 0.8）即通过。
- `trajevo check-env <任务>` 检查格式；`trajevo handoff <任务> <目录>` 生成交接目录。

### 交接与执行契约

交接目录：`handoff.json`（组件清单：每个组件放哪里、怎么启动，以及 sha256）+ `instruction.md`、`workspace/`，按需加上 `Dockerfile`、`skills/`、`mcp/`、`user_sim.md`。

`executor.command` 每次执行调用一次，模板变量有 `{handoff}`、`{out}`、`{harness}`、`{model}`、`{handoff_id}`、`{attempt}`、`{python}`、`{config_dir}`。执行方写回：

- `gateway.jsonl`：所有模型调用，由记录网关产生（harness 为 kind `agent`，模拟用户为 `sim`）
- `workspace/`：结束时的工作目录
- `result.json`：`{"status": "ok"|"timeout"|"error", "agent", "turns", "done", "workdir"}`
- `mcp_state/`（任务有 MCP 时）：MCP 目录在执行后的状态（服务存的数据库等），交给评分者核验

`error` 会换新编号重跑（`pipeline.infra_retries`）；但如果日志显示是模型拒绝了 agent 自己的请求（例如上下文超长），记为 `agent_error`，和 `timeout` 一样算作没做出来。instruction.md 和模拟用户的每句话必须原样作为用户轮次发出：代码会逐轮核对，被注入其他内容的轨迹不导出。细节见 `skills/exec-local/SKILL.md`。

### 训练数据

- 从 gateway 日志还原，不依赖 harness 自己的轨迹格式；主对话、压缩后的续段、子 agent 各自成段，模拟用户的调用不进训练数据。
- 只导出通过且干净的尝试：没有截断、空回复、非法工具参数、停在未执行的工具调用上、服务端故障，轮次与来源一致。
- 超过 `export.max_tokens` 的段丢弃（配置 `export.tokenizer` 时精确计数）；`export.pairs` 打开时生成偏好对。
- `stats.json` 按场景和任务给出通过率、得分率、做得差的 rubric 条目，以及 `too_easy` / `unsolved` 标记，供下一轮 feedback 使用。

### 防泄漏

`leakage.py` 是一套纯代码脚本，测评题面不会进入任何 agent 的输入：

- 测评题面的 n-gram 包含率（拉丁词 + 中日韩单字）、相同文件，覆盖 instruction、user_sim、rubric、Dockerfile、workspace、skills、MCP，以及输入的材料。
- rubric 大部分条目、user_sim 大部分内容出现在交给 agent 的文件里，判为泄漏。
- 能读 Office 文档、PDF（安装 `pypdf` 时）和 git 历史（材料里的 git 仓库作为一个整体检查）；图片和数组、音视频、3D 模型等二进制数据直接允许；其他读不了的二进制默认判为不通过。
- feedback.md 和材料清单里的说明文字也要过检查：它们由读过原始测评结果的 agent 写成。

## 使用

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"     # Linux/macOS: .venv/bin/pip

# 1. 准备输入（任选：用 skills 产出，或人工准备）
#    基于测评结果（--results），或者直接基于测评题目（--benchmarks 写明测评名称与仓库，agent 自己取题、读论文）；
#    --texts-out 同时写出防泄漏用的测评题面
trajevo feedback --config configs/default.yaml --benchmarks benchmarks.md --texts-out benchmark-texts \
    --out inputs/feedback.md [--results path/to/results] \
    [--previous-stats runs/iter-001/export/stats.json --previous-feedback inputs/feedback-1.md]
trajevo collect  --config configs/default.yaml --feedback inputs/feedback.md --out inputs/materials --n 4

# 2a. 主流程：每个方向一个环境，实时采集、写题、校准（--directions 1,3 只跑部分方向）
trajevo data --config configs/default.yaml --iter 1 --feedback inputs/feedback.md

# 2b. 旧的场景流水线（材料先采好；可以分阶段：--only generate / execute / accept）
trajevo run --config configs/default.yaml --iter 1 --feedback inputs/feedback.md --materials inputs/materials
```

需要准备：

- `benchmark_texts_dir`：测评题面（每题一个 `.txt`），用 `skills/task-texts` 整理，放在 `run_root` 之外。
- `configs/exec.yaml`：从 `skills/exec-local/exec.example.yaml` 复制修改；或者把 `executor.command` 换成你自己的执行方 skill。
- 模型凭据只通过环境变量传递（`agents.env_passthrough`、`executor.env_passthrough`、记录网关的 `api_key_env`），不写进配置文件。

其他命令：`check-env`、`leakage`、`trace`（分析一次执行的结果目录）、`handoff`。所有命令输出 JSON；退出码 0 通过、1 检查未通过、2 用法或配置错误。

## skills

| skill | 用途 |
|---|---|
| `feedback` | 测评结果 → feedback.md |
| `collect` | feedback.md → 材料目录（manifest.jsonl） |
| `fetch-github` / `fetch-hf` / `fetch-arxiv` | 按来源取材：仓库与 issue、数据集与样本行、论文全文 |
| `task-texts` | 整理测评题面，供泄漏检查 |
| `mcp-template` | 只依赖标准库的 MCP stdio 服务模板，出题人写 MCP 工具时参考 |
| `exec-local` | 执行方示例：本机 claude-code + 记录网关 + 模拟用户；也是写其他执行方 skill 的模板 |
| `exec-docker` | 执行方：每次执行一个容器，`--internal` 网络不联网，经中转容器只能访问记录网关；任务的 Dockerfile 叠在 harness 镜像上 ；`run_docker.py solve` 在任务环境里跑参考解（校准） |
| `exec-env` | 方向环境：共享镜像（办公 / PDF / 媒体工具、Python 数据栈、claude-code、codex）、在容器里启动方向会话的脚本、`trajevo-env` 命令 |
| `author-task` | Harbor 格式出题指南：布局、data_sources、参考解、rubric（空工作区必须 0 分）、校准报告怎么读 |

## 代码结构

```
src/trajevo/
  hub.py         trajevo data：方向并行、方向会话、导出
  service.py     方向环境的宿主服务（trajevo-env 的另一端）：送检、快照、校准任务、报告
  calibrate.py   校准：参考解、空工作区、做题 N 次，判定与报告
  directions.py  feedback.md → 方向与任务类型
  harbor.py      Harbor 布局的题 ↔ 内部格式；导出（task.toml、Dockerfile、Reward Kit judge）
  judging.py     本地 agent 的提示与重试、judge
  pipeline.py    trajevo run（场景流水线）：并发、断点续跑、目录约定；feedback / collect 两条命令
  generate.py    生成数据：三层校验与去重、环境格式、交接
  trajectory.py  获取轨迹：调用执行命令、协议归一化、还原与切段、状态与轮次核对
  accept.py      验收：判分与得分率、导出与长度过滤、统计
  leakage.py     防泄漏脚本
  agent.py       本地 agent 会话：私有配置目录 / HOME、最小环境、进程树管理
  config.py  cli.py  fsutil.py
```

本地 agent 都以 `claude -p --permission-mode bypassPermissions` 运行，每次会话有独立的配置目录、HOME 和临时目录，只带声明的输入和该角色的 skills；`sandbox_root` 不能位于 git 仓库或含 CLAUDE.md 的目录之下（Windows 上默认的临时目录在用户目录下，若存在 `~/.claude/CLAUDE.md` 会被拒绝，请把 `sandbox_root` 设到用户目录之外）。

隔离只靠目录和环境变量：会话仍以当前用户身份运行，能读到用户的其他文件。judge 会运行被评 agent 写的代码，而 `agents.env_passthrough` 里的密钥会传给每个角色——处理不可信任务时，把本地 agent 放进容器或专用用户下运行。

## 测试

```bash
.venv/Scripts/python -m pytest -q --cov=trajevo
```

端到端测试用假模型服务、假 claude 和 `exec-local` 跑完整一轮，不联网；`fetch-*` 脚本用本地假 HTTP 服务测试。
