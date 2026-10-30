# TrajEvo

从测评反馈到训练轨迹的数据生产流水线：**生成数据 → 获取轨迹 → 验收**。

```
feedback.md + materials/  ──►  生成数据  ──►  获取轨迹  ──►  验收  ──►  sft.jsonl / stats.json
 （skills 产出或人工准备）   场景→细化→任务   执行方的 skill   rubric 判分
```

- **主流程只做三件事**，输入是一份 `feedback.md` 和一个材料目录。
- **feedback 和采集材料是 skills**，按需调用：`skills/feedback`、`skills/collect`，以及按来源取材的 `fetch-github` / `fetch-hf` / `fetch-arxiv`。另有两条命令可以直接产出主流程的输入。
- **执行交给执行方**：代码只把任务按组件整理成交接目录、调用一条配置好的命令、读回结果。构建容器、传输、启动 MCP 由执行方的 skill 负责：`skills/exec-local` 在本机运行，`skills/exec-docker` 每次执行起一个不联网的容器（Ubuntu 24.04 / 22.04）。
- **全程同一个模型**（参考 RSR 的做法）：顶层 `model` 用于本地 agent、执行和模拟用户；角色可单独覆盖（例如 judge 换一个模型族以减少自评偏差）。

## 三个阶段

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

# 2. 主流程（可以分阶段：--only generate / execute / accept）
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
| `exec-docker` | 执行方：每次执行一个容器，`--internal` 网络不联网，经中转容器只能访问记录网关；任务的 Dockerfile 叠在 harness 镜像上 |

## 代码结构

```
src/trajevo/
  pipeline.py    三个阶段的编排：并发、断点续跑、目录约定；feedback / collect 两条命令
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
