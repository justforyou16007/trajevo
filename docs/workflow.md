# 主要流程、两条线与输出

这篇按时间顺序讲一次运行从需求到训练数据的全过程：每一步谁来做、做什么、留下什么文件。自建 harness 线和 Harbor 线在"世界"和"测评"两步不同，分别细讲。模块分工和每个文件的写入方见 [architecture.md](architecture.md)，目录与恢复见 [repository-layout.md](repository-layout.md)，容器与环境的规则见 [environments.md](environments.md)。

```text
操作者 ──需求和材料──▶ 总控 desk ──new / references / plan / start──▶ 监督进程 supervisor
                         ▲                                              │ 按负载和份额派单
                         │ 运行概况（每 30 分钟）和事件                   ▼
                         └──────────────── 派单 build / derive / adopt（各一个出题会话）
                                                                        │ trajevo submit
                                                                        ▼
                         查原题 → 查已通过的题 → 评审 → 参考解 → 空操作 → solver → 轨迹检查
                                                                        │ 通过
                                                                        ▼
                                  方向的题池 ──父题──▶ derive    导出 export/ ──运行结束──▶ 项目库
```

## 1. 理解需求、建运行（总控）

总控是 Paseo 里的一个 Claude Code 对话。操作者告诉它要什么数据、基于什么材料、要多少条。

1. **读以前的积累**：`trajevo wiki show`（以前学到的）和 `trajevo library`（以前做出来的：原题文本、分析、各方向的世界、通过的题）。
2. **读材料**：工作形态、交互方式、工具、判分方式、分布、难点；大批量交给子 agent 分头读。分析写进 `runs/<run>/references/analysis.md`。不等全部读完：一个方向想清楚就开工。
3. **建运行**：`trajevo new <run> --prompt ... --input ...`。
4. **原题查重文本**：每道原题写成一个 `.txt`（task-texts skill），`trajevo references <run> --texts ...` 冻结；没有原题时 `--none`。之后每次提交都要和它们比对。
5. **规划**：`trajevo plan <run> plan.json` 写入总目标 `target` 和方向。每个方向一段 brief（读什么、做什么、练什么能力、注意什么）、份额 `count`、可选上限 `cap`、至少要出的父题数 `parents`，可选从项目库起步的 `world` 和 `seeds`。线别按数据要教的能力定：练某个领域的工具调用走自建线；需要终端、文件、真实软件或长程工作走 Harbor 线。
6. **开工**：`trajevo start <run>` 启动监督进程，`trajevo load` 设并发。

| 输出 | 内容 |
| --- | --- |
| `runs/<run>/run.json` | 需求原文、输入、运行状态、派单和会话的记录（监督进程维护） |
| `references/texts/`、`scope.json` | 原题查重文本及其哈希；`analysis.md` 是总控的分析 |
| `directions.json`、`target.json` | 方向和总目标 |
| `load.json` | 并发：出题会话数 `producers`、自建线试次 `trials`、Harbor 作业 `harbor` |

## 2. 生产：监督进程和派单

监督进程在后台循环：按 `producers` 起满派单，空位先给没达到份额的方向，再给还没到上限的方向。每个派单是宿主上一个新的出题会话（Claude Code 或 Codex 的 CLI 进程），只出一道题。会话的 home 是它专用的，环境变量里只有网关令牌。

三种派单：

| 派单 | 何时派出 | 做什么 | 联网 |
| --- | --- | --- | --- |
| **build** | 每个方向同一时刻最多一个：父题不够 `parents`、没有可派生的题，或派生饱和时 | 读参考材料，建或扩展方向的世界，写 `summary.md`，出一道父题 | 能 |
| **derive** | 方向有通过的题就派，和 build 并行；同一道题可以同时被几个派单派生，最多派生 `max_depth` 代 | 复制一道通过的题和它跑过的世界，出一道更难或不同的新题；世界不能改 | 不能 |
| **adopt** | 方向的每个种子一个，最先派出 | 把项目库里的种子题连同它的环境更新到当前格式，重新完整测评；通过后当父题，不计入题数、不导出 | 不能 |

一个派单最多提交 `max_revisions`（默认 3）个被评分的版本，未评分的不算。用完仍没通过时，派单暂停、让出名额，由总控决定：`trajevo tell` 让同一个会话再交一版，`trajevo end` 结束它（`--drop-parent` 同时不再从它的父题派生）。总控没表态时，差一点就过的（只是 solver 没过，部分分不低于 0.8，或工具调用次数用完）自动再给一版，其余结束。

方向的调度信号：最新父题之后连续 `saturation` 个 derive 没通过，方向**饱和**，暂停派生、由 build 出新父题；连续 `unfinished_assignments` 个 build 没通过，方向**暂停**，等总控处理。因模型或进程故障结束的派单记为取消，不计入这两项。

出题会话的工作方式：`trajevo claim` 登记要做什么（会打印别人的登记，避免撞题）；`trajevo check` 不计分自测；`trajevo submit` 提交并同步拿到报告；按报告修改再提交；`trajevo note` 给后来的派单留经验。总控的 `trajevo tell` 能在会话工作中途送达。

| 输出 | 内容 |
| --- | --- |
| `work/<direction>/` | 方向共用：世界（自建线 `environment/`，Harbor 线 `base/`）、`summary.md`（参考材料的形态摘要，派生派单靠它了解参考材料）、`notes.md`、`claims.md`、`guidance.md`（总控的指导） |
| `work/<direction>/<assignment>/` | 派单的工作区：`assignment.md`（派单页）、`CLAUDE.md`/`AGENTS.md`（角色）、`tasks/<name>/`；derive 还有世界的副本和 `parent/`（父题的报告和 solver 转写），adopt 有 `earlier/` |
| `materials/`、`components/` | build 派单收集的材料（`materials/sources.md` 记来源和许可）和可复用组件 |
| `threads/<assignment>.jsonl` | 宿主和总控发给会话的每条消息及送达状态 |
| `private/sessions/<assignment>/` | 会话的事件流 |
| `events.jsonl` | 推给总控的事件；运行概况每 30 分钟一份 |

## 3. 提交测评（两条线共用的流程）

`trajevo submit tasks/<name>` 在前台冻结题目、检查格式，然后在独立的后台进程里测评：会话的命令被打断，测评照常继续；再提交同一道题会接着等结果。各阶段按顺序进行，前一步没过就不买后面的：

1. **冻结**：题目复制到 `tasks/<revision>/`，自建线连同环境冻结到 `environments/<digest>/`。修订号由内容算出，同样的内容就是同一个修订。之后测评只读冻结的副本。
2. **格式**：自建线检查 `task.json`、列出环境里的工具、核对 `tools` 设置；Harbor 线跑 `harbor lint`，有发现就拒。格式问题当场报给会话，不计次数。
3. **查原题**（脚本，硬性）：和原题查重文本比对，抄写、翻译、换数字之类的直接拒。Harbor 题连同它用到的基础镜像上下文一起查。
4. **查已通过的题**：和本运行以及项目库里早先运行已通过的题比对，参考解相同或需求大部分重合就拒。
5. **评审**：评审模型按 `resources/harness/review.md` 审题，同时能看到最相近的几道原题。拒题项：父题是"判分能从描述推出""检查到位""不是原题变体"，派生题不含最后一项；其余项（负向检查有边界、需要真的做事、参考解是推出来的、材料真实、语言、符合线别）只作反馈。
6. **参考解（oracle）**：必须通过。
7. **空操作（nop）**：什么都不做，必须不通过。
8. **solver**：用配置的模型解题，采样 `attempts` 次（默认 1）。通过的那次还要检查轨迹记录是否完整、能否训练。
9. **结论**：参考解通过、空操作不通过、至少一次 solver 通过且轨迹干净，就是 **accepted**；否则 **rejected**；服务或容器故障导致某阶段没评出来是 **unscored**，再提交会从断点继续，已经付费的阶段不重买。

每个阶段的结果单独落盘，结论写进哈希链账本 `ledger.jsonl`。导出和 `status` 都会逐条校验，被改过的结论不计入。报告（附 solver 的完整转写）同步打印给会话。

| 输出 | 内容 |
| --- | --- |
| `tasks/<revision>/` | 冻结的题目，不可变 |
| `environments/<digest>/`、`bases/<digest>/` | 冻结的自建线环境、Harbor 基础镜像构建上下文 |
| `submissions/<revision>.json` | 这次提交的结论和每个阶段的摘要 |
| `evaluations/<revision>/` | 证据：`handed.json`（谁交的）、`review.json`、各阶段的结果和产物、`solver-001.md`（转写）、`report.json`（完整报告） |
| `ledger.jsonl` | 结论哈希链 |
| `private/records/` | 网关记下的每次模型调用（出题会话、评审、solver、模拟用户），增量存储 |

## 4. 自建 harness 线

练的是某个领域的工具调用：选对工具、参数准确、链式调用、先查再改、报错后改正、遵守政策、向客户澄清；也包括正确结果不是照做的情况（不允许、做不到、该交给别人、只能做一部分）。解题 agent 只有系统提示和业务工具：没有终端、没有文件，长上下文也不压缩，所以一道题要在一段对话里做完。

### 世界：方向的环境

`work/<direction>/environment/` 由 build 派单编写，同一时刻只有一个 build，扩展时必须保证已有题目用到的工具继续能用：

```text
environment/
  environment.json   工具服务（side: agent 或 user）、seed、export、支持的 modes
  servers/<app>.py   每个应用一个 stdio MCP 服务（只用 Python 标准库）
  seed.py            把题目的 seed/ 载入 state/（拿到 TRAJEVO_TASK）
  export.py          把验证器要判的状态写出来（拿到 TRAJEVO_OUT）
  system.md          共用的系统提示
  provided/          验证器可以导入的辅助代码（可选）
  selftest/<case>/   环境自测：seed/、solution.json、tests/verify.py
  data/ 等           环境自己的数据（政策、费率……）
```

工具像真实系统那样设计：名字和参数像真实 API，列表和搜索有过滤和分页，失败时返回 agent 能据此改正的错误；规则和例外写在工具返回的数据里，由 agent 去发现。同样的状态和调用总得到同样的结果。`trajevo check --environment environment` 列出宿主看到的工具，并把每个自测的参考解跑两遍。

### 题目

```text
tasks/<name>/
  task.json        {"mode": "tool_calling" | "conversation", 可选: tools, max_tool_calls, max_user_turns, reasoning, skills, end_tools, difficulty, language}
  instruction.md   给 agent 的需求（tool_calling）
  persona.md       模拟用户的身份和目标（conversation；agent 看不到）
  system.md        可选：本题自己的系统提示，替换环境共用的那份
  seed/            本题的初始数据
  solution.json    参考解：按顺序的工具调用（side: user 是模拟用户的操作）和最终答复
  tests/verify.py  验证器：先判状态，必要时用 actions() 判调用，用 replies() 判对用户说了什么
```

派生题能改题目目录里的一切，不能改环境：它固定跑在父题冻结的那个环境版本上。

### 一次试次怎么跑

每个运行一个常驻测评容器（运行时镜像 `trajevo-runtime:24.04`），所有试次都在里面，并发由 `trials` 控制：

1. 宿主把冻结的环境和题目的种子打包传进容器，每个试次用为它保留的独立 uid 和目录；规格和模型 key 只经 runner 的标准输入传入，环境自己的进程拿不到。
2. `runner.py` 先运行 `seed.py`，再按模式执行：
   - `replay`（参考解）：照 `solution.json` 调工具，不用模型；
   - `nop`（空操作）：什么都不做；
   - `tool_calling`：系统提示加需求，agent 调工具直到给出答复；
   - `conversation`：再加一个模拟用户（按 `persona.md` 扮演，有自己一侧的工具），直到用户结束对话。
3. 结束原因（`stop_reason`）：`answered`、`user_stopped`、`tool_budget`、`turn_budget`、`context_exhausted`、`ended_by_tool`；`model_error` 和 `environment_error` 属于故障，记为未评分。
4. 运行 `export.py`，把状态和 `result.json`（答复、对用户说的每句话、按顺序的工具调用）写到 `out/`。
5. solver 跑完后才把 `tests/` 传进去，由另一个 uid 运行验证器，写 `verdict/reward.json`（`task_completed_correctly` 为 0 或 1，可选 `partial_credit`）和 `details.json`。验证器自己出错时记为未评分，不算 solver 失败。

模型调用都经过运行的网关：solver 和模拟用户默认走 OpenAI 格式，所以推理内容（`reasoning_content`）会被记下来。

### 自建线的证据

```text
evaluations/<revision>/
  handed.json  review.json  report.json
  oracle.json  nop.json  solver-001.json   各阶段的结论
  <stage>.spec.json                         发给 runner 的规格（不含 key）
  <stage>.ran.json  <stage>.verify.json     运行和验证的摘要
  <stage>/out/                              环境导出的状态和 result.json
  <stage>/verdict/                          reward.json、details.json
  <stage>/runner.log  verifier.log
  solver-001.md                             solver 的转写
```

## 5. Harbor 线

练的是需要终端、文件、真实软件或长程工作的任务。solver 用配置的 harness（Claude Code 或 Codex）在任务容器里工作，Harbor 负责每道题的容器、参考解、空操作和独立验证。

### 世界：方向的基础镜像

`work/<direction>/base/` 是一个 `FROM trajevo-runtime:24.04` 的 Dockerfile 加上要复制进去的真实材料，由 build 派单编写。`trajevo base build` 把它冻结到 `bases/<digest>/`，并构建成 `trajevo-base-<run-id>-<direction>:<digest>`。本运行的基础镜像自动算作已批准的镜像；缺失时，提交前会从冻结的上下文重新构建。

### 题目

Harbor 原生格式：

```text
tasks/<name>/
  task.toml        元数据、各阶段时限、资源；需要时声明 MCP 服务和 [[verifier.collect]]
  instruction.md   给 solver 的说明
  environment/     Dockerfile（FROM 方向的基础镜像）、本题的文件、可选的 compose 旁路服务
  solution/        参考解（solve.sh）
  tests/           验证器：程序检查（test.sh、check.py）或 RewardKit rubric（criteria/*.toml）
```

公开材料放进 solver 能看到的镜像；测试和答案只在验证阶段出现。solver 运行后的状态要通过 `[[verifier.collect]]` 和 `artifacts` 交给独立验证器，验证器不继承 solver 的文件系统。派生题保留 `FROM` 行，可以改题目目录里的其他内容。

### 一次作业怎么跑

参考解、空操作、每次 solver 各是一个原生 Harbor job（`harbor run --config ...`），并发由 `harbor` 槽位控制：

1. Harbor 为这道题构建并启动容器（加上 compose 里声明的服务），运行 agent：参考解跑 `solution/`，空操作什么都不做，solver 用配置的 harness 和模型。solver 的模型调用经过运行的网关，按 `export.max_tokens` 做上下文压缩，所以一次长运行可能拆成多段。
2. 收集声明的产物，在独立的验证环境里判分：程序检查，或由 judge 模型按 rubric 打分。
3. 验证器出错（不是 solver 的问题）时，用原生 regrade 只重新评一次已有产物，不重跑 solver。
4. 中断的作业在再提交时续上；不会在没有明确再提交的情况下重复购买。

运行时镜像里的 Claude Code 和 Codex 版本是固定的，写在 `resources/images/runtime.Dockerfile`，TrajEvo 让 Harbor 安装同一版本。

### Harbor 线的证据

```text
evaluations/<revision>/
  handed.json  review.json  report.json
  oracle.json  nop.json  solver-001.json   各阶段的结论摘要
  oracle/  nop/  solver-001/               原生 job 目录：result.json、每个 trial 的子目录（config、日志、产物、验证结果）
  <stage>-regrade-001/                     验证器重评（有的话）
  solver-001.md                            solver 的转写
```

## 6. 导出

监督进程每两分钟和运行结束时导出一次（`data/export.py`）：

1. 只取结论和账本一致、状态为 accepted 的提交；一道题只取它最新通过的修订；种子题不导出（它属于做出它的那次运行）。
2. 每次通过的 solver 尝试从网关记录还原完整的模型上下文（增量记录按原样还原），切成段：主对话 `main`，Harbor 线压缩后的续段 `continuation` 和压缩调用 `compaction`，子 agent `subagent`；模拟用户自己的调用不进训练数据。
3. 丢掉有问题的：记录不完整或在测评后被改动、上下文里有凭据或来源标签、超出配置的长度（配置了 tokenizer 时）、和已导出的轨迹完全重复。被丢掉的按原因计数，写进 `summary.json` 的 `filtered`。
4. 写出文件，最后写 `manifest.json`。没有 manifest，或文件和 manifest 对不上，说明导出还没写完。

```text
export/
  sft.jsonl            每行一段：{"messages", "tools", "meta"}，OpenAI 格式，assistant 消息带 reasoning_content
  trajectories.jsonl   每行一条轨迹：{"id", "meta", "segments": [{"index", "kind", "messages", "tools", ...}]}
  rollouts.jsonl       每次 solver 尝试一行（包括没通过的）：结束原因、调用次数、得分、用时、转写路径
  tasks/<revision>/    记录用到的题目
  environments/<digest>/  自建线题目用到的环境
  bases/               Harbor 题目用到的基础镜像上下文
  summary.json         题数和轨迹数、各方向的数量、过滤原因、账本问题
  manifest.json        TrajEvo 版本、运行和配置指纹、harness 与运行时镜像、每个文件的大小和哈希
```

`meta` 里有：`task`（修订号）、`direction`、`track`、`environment`、`assignment`、`parent`（派生自哪道题）、`attempt`、`model`、`tool_calls`、`user_turns`，sft 记录另有 `trajectory_id`、`segment`、`kind`。

几个运行要合成一份数据集时用 `trajevo merge <name> <run> <run> ...`：输出在 `exports/<name>/`，结构同上；每条记录的 `meta.run` 标明来源运行，跨运行重复的题被剔除并列在 `summary.json` 里，manifest 记下每个来源导出的 manifest 哈希。

## 7. 运行结束

- 达到总目标时运行完成，还在跑的派单记为取消。没有派单能继续时运行结束为 `incomplete`，事件里附原因。
- 监督进程把这次运行的原题文本、总控的分析、方向规划和结果、各方向的世界和通过的题加入项目库 `.trajevo/library/`，供下一次运行起步；总控给条目写备注，把不该复用的退役（不删除）。
- `trajevo archive <run>` 压缩运行目录：出题会话的模型记录改写成增量形式，会话事件流 gzip，删掉会话 home 和环境文件；导出要用的输入、测评证据、账本和 solver 记录原样保留。

## 输出总表

| 位置 | 什么时候产生 | 用途 |
| --- | --- | --- |
| `references/` | 建运行时 | 查重的依据、总控的分析 |
| `directions.json`、`target.json`、`load.json` | 规划和调整时 | 调度的输入 |
| `work/<direction>/` | 生产中 | 方向的世界和共享笔记；派单工作区 |
| `tasks/`、`environments/`、`bases/` | 每次提交 | 冻结的题目和世界，测评和导出只读它们 |
| `submissions/`、`evaluations/`、`ledger.jsonl` | 每次测评 | 结论、证据和防篡改账本 |
| `events.jsonl`、`threads/` | 生产中 | 给总控的事件、给会话的消息 |
| `private/` | 生产中 | 模型调用记录、会话事件流、key；不要公开分享 |
| `export/` | 生产中定期、结束时 | 训练数据 |
| `exports/<name>/` | `trajevo merge` | 多个运行合成的数据集 |
| `.trajevo/library/`、`.trajevo/wiki/` | 运行结束、总控记录时 | 跨运行的积累 |
