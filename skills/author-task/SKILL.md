---
name: author-task
description: How to write one TrajEvo training task in the Harbor layout (task.toml, instruction.md, rubric.json, environment/ with the real files, skills and MCP, solution/solve.sh) so that it passes the checks and calibration - reference solution scores high, an untouched workspace scores zero, the model under training solves it only sometimes. Use when writing or reworking a task in a direction environment.
---

# author-task：写一道题（Harbor 格式）

一道题 = 一个目录 `tasks/<名字>/`（小写字母、数字、`-`）。格式参照 Harbor（terminal-bench / SkillsBench 的题目格式），外加 TrajEvo 的 rubric 和模拟用户剧本。

```
tasks/<名字>/
  task.toml        元数据（见下）
  instruction.md   用户发给 agent 的请求（多轮任务里是第一句）
  rubric.json      评分标准（judge 用；agent 看不到）
  user_sim.md      仅多轮：模拟用户的剧本（agent 看不到）
  environment/
    Dockerfile     可选：只描述运行环境（FROM ubuntu:24.04 或 ubuntu:22.04；RUN apt/pip 安装）
    workspace/     agent 的工作目录：放采集来的真实文件
    skills/<名>/SKILL.md (+ scripts/)    本方向要求带 skills 时必须有
    mcp/servers.json + 服务脚本 + 数据   本方向要求带 MCP 时必须有
  solution/
    solve.sh       参考解（必须有）
    transcript.md  可选（多轮任务）：参考解对应的对话要点，供 judge 理解
  tests/           可选：确定性检查脚本（judge 会在任务的运行环境里执行）
  README.md        可选：给人看的说明
```

## task.toml

```toml
[task]
name = "trajevo/q3-reconciliation"
description = "一句话说明"

[metadata]
mode = "single"                 # 或 "multi"，必须与方向的交互类型一致
# max_turns = 6                 # 多轮必填（agent 最多被请求几轮，一般 3–8）
language = "en"                 # 题面语言，与目标测评一致
workdir_name = "q3-reconciliation"   # agent 看到的工作目录名：中性、像真实项目，不含 task/test/benchmark
difficulty = "hard"
modality = ["spreadsheet", "pdf"]

[[metadata.data_sources]]       # environment/ 里每个文件一条
file = "workspace/data/ledger_2024q3.xlsx"       # 相对 environment/
material = "finance/ledger_2024q3.xlsx"          # 相对 materials/：它来自哪份采集的材料
use = "as_is"                                     # as_is 原样 | excerpt 截取一部分（内容不改） | generated 补充构造
source = "https://…"
license = "OGL-UK-3.0"
modified = false                                  # 改过就写 true，并在 notes 里说明改了什么

[agent]
timeout_sec = 1800
```

- 至少一个文件是 `as_is` 或 `excerpt` 的真实材料：代码会核对——`as_is` 的文件必须与材料逐字节一致（忽略换行差异），`excerpt` 的文件内容必须大部分来自材料。
- `generated` 只用于补充（例如为了出题注入的诱饵记录），不能替代真实文件。

## environment/workspace/

- 原样放真实文件（xlsx、pdf、docx、csv、代码仓库、日志、科学数据、媒体……），不要转写成 JSON；格式本身就是任务的一部分。
- 执行侧把它拷到 `<前缀>/<workdir_name>/`，instruction 里的路径都相对于它。
- 不能有 `CLAUDE.md`、`AGENTS.md`、`.claude/`、`.codex/`、`.mcp.json`；只放普通文件；不放答案。

## instruction.md

真实用户怎么说就怎么写：要什么、交到哪里（相对路径），不列评分细则，**不点破难点**。

## rubric.json

```json
{"items": [
  {"id": "r1", "criterion": "output/reconciliation.csv 列出全部 7 笔不一致的分录（含 2 笔跨月冲销）", "max_score": 5,
   "guide": "5 = 7 笔全对；3 = 漏 1–2 笔；0 = 文件不存在或大部分错"},
  {"id": "r2", "criterion": "差异总额为 12,480.55（与原始数据核对）", "max_score": 3}
]}
```

- 每条要求 agent **产出或改变**某样东西：空工作区（什么都不做）必须每条都得 0 分。不要写"文件存在""没有改坏原文件"这类本来就成立的条目。
- 期望值要能从 instruction + workspace（+ 模拟用户会给的信息）推出，并且你的参考解能做到。
- 能在最终工作目录里核验的条目优先；需要软件核验的（LibreOffice 重算、跑测试），把检查写进 `tests/`，在 `guide` 里说明怎么用。

## solution/solve.sh

参考解，在任务的运行环境（与 agent 相同的镜像、不联网）里运行：

- 当前目录 = agent 的工作目录（也在 `$WORKDIR`）；MCP 目录在 `$MCP_DIR`（参考解可以直接读写，模拟"通过工具完成"后的状态）；本目录在 `$SOLUTION_DIR`（辅助脚本放这里）。
- 它必须真的把题做出来，让 rubric 每条拿到满分或接近满分。只依赖运行环境里有的软件（需要的写进 Dockerfile）。
- 多轮任务：参考解直接产生最终状态；在 `solution/transcript.md` 写清它对应的对话（用户给了哪些信息、agent 该说什么），让 judge 能按 rubric 评分。

## skills/（方向要求带时）

参照 SkillsBench：领域方法、文件格式知识、辅助脚本。skill 是可复用的方法，不包含本题答案。可以放一两个部分相关或无关的 skill，练习判断哪个适用。

## mcp/（方向要求带时）

按 mcp-template skill：标准库 Python 服务，`mcp/servers.json` 注册（`{mcp_dir}`、`{workdir}` 会替换成绝对路径），服务名不要用 `workspace`。服务的数据尽量来自真实文件（放 `mcp/files/`）或真实数据集做种子；可变状态存成 `mcp/` 下的文件，执行后交给 judge。agent 只能通过工具访问 `mcp/`。

## user_sim.md（仅多轮）

模拟用户的剧本：身份、目标、哪些信息被问到才说、看到结果后怎么反应、何时满意、说话风格。不写 rubric 措辞和答案。

## 校准报告怎么读

`reports/<名字>/r<轮>.md`：参考解得分、空工作区得分、每次做题的得分和 transcript、judge 对每条 rubric 的理由。改题的方向见 direction 提示里的列表。
