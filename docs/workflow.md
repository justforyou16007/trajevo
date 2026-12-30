# 主要流程、两条线与输出

这篇按时间顺序讲一次运行从需求到训练数据的全过程：每一步谁来做、做什么、留下什么文件。自建 harness 线和 Harbor 线在"世界"和"测评"两步不同，分别细讲。模块分工和每个文件的写入方见 [architecture.md](architecture.md)，目录与恢复见 [repository-layout.md](repository-layout.md)，容器与环境的规则见 [environments.md](environments.md)。

```text
操作者 ──需求和材料──▶ 总控 desk ──new / references / plan / start──▶ 监督进程 supervisor
                         ▲                                              │ 按负载和份额派单
                         │ 运行概况（每 30 分钟）和事件                   ▼
                         └──────────────── 派单 build / derive / salvage / adopt（出题会话）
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
5. **规划**：`trajevo plan <run> plan.json` 写入总目标 `target` 和方向。每个方向一段 brief（读什么、做什么、练什么能力、注意什么）、份额 `count`、可选上限 `cap`、至少要出的父题数 `parents`，可选从项目库起步的 `world`、`seeds` 和 `reuse`（项目库里通过的题，或一个世界的全部题，原样再做一遍并计入）。线别按数据要教的能力定：练某个领域的工具调用走自建线；需要终端、文件、真实软件或长程工作走 Harbor 线。
6. **开工**：`trajevo start <run>` 启动监督进程，`trajevo load` 设并发。

| 输出 | 内容 |
| --- | --- |
| `runs/<run>/run.json` | 需求原文、输入、运行状态、派单和会话的记录（监督进程维护） |
| `references/texts/`、`scope.json` | 原题查重文本及其哈希；`analysis.md` 是总控的分析 |
| `plan/directions.json`、`plan/target.json` | 方向和总目标 |
| `plan/load.json` | 并发：出题会话数 `producers`、自建线试次 `trials`、Harbor 作业 `harbor` |

## 2. 生产：监督进程和派单

监督进程在后台循环：按 `producers` 起满派单，空位先给没达到份额的方向，再给还没到上限的方向。每个派单是宿主上一个新的出题会话（Claude Code 或 Codex 的 CLI 进程），只出一道题。会话的 home 是它专用的，环境变量里只有网关令牌。

四种派单：

| 派单 | 何时派出 | 做什么 | 联网 |
| --- | --- | --- | --- |
| **build** | 每个方向同一时刻最多一个：在总目标剩余超过 5% 且该方向还有派生余量时父题不够 `parents`；或没有可派生的题；或派生饱和时 | 读参考材料，建或扩展方向的世界，写 `summary.md`，出一道父题 | 能 |
| **derive** | 方向有通过的题就派，和 build 并行；同一道题可同时被多个派单派生，受 `max_depth` 和根家族上限 `max_family_descendants`（默认 5）约束 | 复制一道通过的题和它跑过的世界，做增量改动变成更难或不同的新题；世界不能改。自建线 Claude Code 会话上下文尚轻时可在同环境热复用连续做最多 `tasks_per_session`（默认 2）道派生题 | 不能 |
| **salvage** | 前序未通过的 `build`/`derive` 派单其最后一版已过 `oracle`（且 `nop` 失败、查重干净）时，开启 `salvage_enabled` 时自动优先派出 | 短周期（默认 60 分钟、2 版）离线干净上下文接力定点修复，并沿用原题名提交 | 不能 |
| **adopt** | 方向的每个种子一个，最先派出 | 把项目库里的种子题连同它的环境在本运行重新完整测评，只改测评要求改的地方；通过后当父题，不计入题数、不导出 | 不能 |

`reuse` 里的题不派单、没有出题会话：监督进程把项目库里的题复制到 `work/.reuse/<direction>/<name>/`，以总控的身份交上去，和别的题一样测评（查原题、查已通过的题时不和它自己在库里的原版比、评审、参考解、空操作、模型的 `attempts` 次尝试），同时在测的个数不超过测评并发。通过的计入方向的份额并导出（`meta.reused`），也能当父题派生；还没评出结论的占着方向的份额，派单不会去补。交不上去的（环境不再能加载、工具变了）记为 refused；测评因服务或 Docker 故障没评出结论的，隔 10 分钟起、逐次加倍到一小时再测，一直占着份额，不放弃（Docker 一时不响应也不算交不上去）；结果都记在 `run.json` 的 `reuse` 里，一个方向的重用题全部评完时推送给总控。运行结束时重用的题不再加入项目库（它已经在里面了）。

一个派单最多提交 `max_revisions`（默认 3）个被评分的版本，未评分的不算。用完仍没通过时，派单暂停、让出名额，由总控决定：`trajevo tell` 让同一个会话再交一版，`trajevo end` 结束它（`--drop-parent` 同时不再从它的父题派生）。总控没表态时，差一点就过的（只是 solver 没过，部分分不低于 0.8，或工具调用次数用完）自动再给一版，其余结束。

方向的调度信号：最新父题之后连续 `saturation` 个 derive 没通过，方向**饱和**，暂停派生、由 build 出新父题；连续 `unfinished_assignments` 个 build 没通过，方向**暂停**，等总控处理。因模型或进程故障结束的派单记为取消，不计入这两项。

出题会话的工作方式：`trajevo claim` 登记要做什么（会打印别人的登记，避免撞题）；`trajevo check` 不计分自测；`trajevo submit` 提交并同步拿到报告；按报告修改再提交；`trajevo note` 给后来的派单留经验。总控的 `trajevo tell` 能在会话工作中途送达。

| 输出 | 内容 |
| --- | --- |
| `work/<direction>/` | 方向共用：世界（自建线 `environment/`，Harbor 线 `base/`）、`summary.md`（参考材料的形态摘要，派生派单靠它了解参考材料）、`notes.md`、`claims.md`、`guidance.md`（总控的指导） |
| `work/<direction>/<assignment>/` | 派单的工作区：`assignment.md`（派单页）、`CLAUDE.md`/`AGENTS.md`（角色）、`tasks/<name>/`；derive 还有世界的副本和 `parent/`（父题的报告和 solver 转写），adopt 有 `earlier/` |
| `shared/materials/`、`shared/components/` | build 派单收集的材料（`sources.md` 记来源和许可）和可复用组件 |
| `logs/threads/<assignment>.jsonl` | 宿主和总控发给会话的每条消息及送达状态 |
| `logs/sessions/<assignment>/` | 会话的事件流 |
| `logs/model-calls/` | 出题会话的每次模型调用，增量存储 |
| `logs/events.jsonl` | 推给总控的事件；运行概况每 30 分钟一份 |

## 3. 提交测评（两条线共用的流程）

`trajevo submit tasks/<name>` 在前台冻结题目、检查格式，然后在独立的后台进程里测评：会话的命令被打断，测评照常继续；再提交同一道题会接着等结果。各阶段按顺序进行，前一步没过就不跑后面的：

1. **冻结**：题目复制到 `evidence/tasks/<revision>/`，自建线连同环境冻结到 `evidence/environments/<digest>/`。修订号由内容算出，同样的内容就是同一个修订。之后测评只读冻结的副本。
2. **格式**：自建线检查 `task.json`、列出环境里的工具、核对 `tools` 设置；Harbor 线跑 `harbor lint`，有发现就拒。格式问题当场报给会话，不计次数。
3. **查原题**（脚本，硬性）：和原题查重文本比对，照抄的直接拒（规则见第 8 节）。翻译、改写、换名字数字这类变体脚本查不出，由下一步评审的"不是原题变体"判断。Harbor 题连同它用到的基础镜像上下文一起查。
4. **查已通过的题**：和本运行以及项目库里早先运行已通过的题比对，参考解相同或需求大部分重合就拒。
5. **评审**：评审模型按 `resources/harness/review.md` 审题，同时能看到最相近的几道原题。拒题项：父题是"判分能从描述推出""检查到位""不是原题变体"，派生题不含最后一项；其余项（负向检查有边界、需要真的做事、参考解是推出来的、材料真实、语言、符合线别）只作反馈。
6. **参考解（oracle）**：必须通过。
7. **空操作（nop）**：什么都不做，必须不通过。
8. **运行的模型（solver）**：只有一个模型的概念，就是配置的 `roles.solver`。它对这道题尝试 `attempts` 次（默认 1，几次同时进行，受 `trajevo load --trials` 限制），每次通过的尝试还要检查轨迹记录是否完整、能否训练。它的通过率就是这道题的难度：SFT 模式默认只作标签（导出记录的 `meta.pass_rate`）；配置了 `difficulty.max_pass_rate` 时，通过率更高的题算太容易，仍算通过、可以当父题，但不计入份额，报告会要求出题会话在同一个题名下改难（改难后通过的修订替换它），它通过验证的轨迹照样导出，标明没有计入。`mode: rl` 时通过率要落在 `difficulty.rl_pass_rates`（默认 [0.25, 0.75]）里才计入，一次都没过或全部通过的题无论区间怎么设都不计入、不导出，因为模型从中学不到东西；太简单的要求改难，太难的要求改容易。RL 运行只收 Harbor 线的题，`harbor.attempts` 至少 2。
9. **结论**：参考解通过、空操作不通过、至少一次尝试通过且轨迹干净，就是 **accepted**；否则 **rejected**；服务或容器故障导致某阶段没评出来是 **unscored**，再提交会从断点继续，已经评出结论的阶段不重跑（见第 8 节）。

`trajevo check` 默认快跑参考解（`replay`）与空操作（`nop`），支持 `--replay-only` 仅看参考解与状态差异；加上 `--ablate` 时在参考解通过、空操作不通过之后，以有界并发逐步删掉参考解的每一步重放：删掉后导出状态不变的（只读步骤）和后续步骤依赖它而重放失败的跳过；状态变了而验证器仍然通过的，在 `advice` 里提醒出题会话检查验证器是否该要求这一步。建议首次 `submit` 前跑一次 `--ablate`，提交测评本身不跑消融。

每个阶段的结果单独落盘；每个评出结论的阶段和每个提交的结论，都在哈希链账本 `evidence/ledger.jsonl` 里记一条。计数时校验链，用到一个结论时核对它的文件，最终导出逐个核对全部文件，被改过的结论不导出。报告（附每次尝试的完整转写）同步打印给会话。

| 输出 | 内容 |
| --- | --- |
以下都在 `evidence/` 里，写入后不再改，计数和导出只认它们：

| 输出 | 内容 |
| --- | --- |
| `tasks/<revision>/` | 冻结的题目 |
| `environments/<digest>/`、`bases/<digest>/` | 冻结的自建线环境、Harbor 基础镜像构建上下文 |
| `submissions/<revision>.json` | 这次提交的结论和每个阶段的摘要 |
| `evaluations/<revision>/` | 证据：`handed.json`（谁交的）、`review.json`、各阶段的结果和产物、`solver-001.md`（转写）、`report.json`（完整报告） |
| `model-calls/` | 网关记下的评审、solver、模拟用户的每次模型调用，增量存储；轨迹从这里还原 |
| `ledger.jsonl` | 结论哈希链 |

测评进程自己的输出在 `logs/jobs/evaluate-<revision>.log`，Harbor 作业的日志也在 `logs/jobs/`。

## 4. 自建 harness 线

练的是某个领域的工具调用：选对工具、参数准确、链式调用、先查再改、报错后改正、遵守政策、向客户澄清。某次运行要侧重练什么，由总控写进方向的 brief，不写进技能。解题 agent 只有系统提示和业务工具：没有终端、没有文件，长上下文也不压缩，所以一道题要在一段对话里做完。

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

环境可以和参考同类型：同样的接入方式（逐操作的工具、对文档化端点的通用请求、先搜索再调用的目录）、同样的工具名、参数和错误约定，一个世界也可以提供不止一种接入方式。记录、文档和题目要自己做，不能带原题的数据或题面：提交时环境的文本和题目一样对照原题查重，所以原题查重文本只写原题的请求、目标、输入和评分（task-texts skill），不写工具定义，否则复现同名接口会被误判为抄写。

### 题目

```text
tasks/<name>/
  task.json        {"mode": "tool_calling" | "conversation", 可选: tools, max_tool_calls, max_user_turns, reasoning, reasoning_effort（模型尝试时的推理力度，取 `harness.efforts` 里的档位，默认 low/high/max；不写用模型默认）, skills, end_tools, difficulty, language}
  instruction.md   给 agent 的需求（tool_calling）
  persona.md       模拟用户的身份和目标（conversation；agent 看不到）
  system.md        可选：本题自己的系统提示，替换环境共用的那份
  seed/            本题的初始数据
  solution.json    参考解：按顺序的工具调用（side: user 是模拟用户的操作）和最终答复
  tests/verify.py  验证器：先判状态，必要时用 actions() 判调用，用 replies() 判对用户说了什么
```

派生题能改题目目录里的一切，不能改环境：它固定跑在父题冻结的那个环境版本上。

### 一次试次的过程

每个运行一个常驻测评容器（运行时镜像 `trajevo-runtime:24.04`），所有试次都在里面，并发由 `trials` 控制：

1. 宿主把冻结的环境和题目的种子打包传进容器，每个试次用为它保留的独立 uid 和目录；规格和调模型用的网关令牌（按角色和记录 ID 签发，不是上游 key）只经 runner 的标准输入传入，环境自己的进程拿不到。
2. `runner.py` 先运行 `seed.py`，再按模式执行：
   - `replay`（参考解）：照 `solution.json` 调工具，不用模型；
   - `nop`（空操作）：什么都不做；
   - `tool_calling`：系统提示加需求，agent 调工具直到给出答复；
   - `conversation`：再加一个模拟用户（按 `persona.md` 扮演，有自己一侧的工具），直到用户结束对话。
3. 结束原因（`stop_reason`）：`answered`、`user_stopped`、`tool_budget`、`turn_budget`、`ended_by_tool` 之后照常验证；`context_exhausted`（对话超出上下文）和 `environment_error`（题目的种子、参考解或工具跑不通）直接判为失败，是出题会话要改的；只有 `model_error`（模型服务故障）记为没评出来。
4. 运行 `export.py`，把状态和 `result.json`（答复、对用户说的每句话、按顺序的工具调用）写到 `out/`。
5. solver 跑完后才把 `tests/` 传进去，由另一个 uid 运行验证器，写 `verdict/reward.json`（`task_completed_correctly` 为 0 或 1，可选 `partial_credit`）和 `details.json`。验证器自己出错时记为未评分，不算 solver 失败。

模型调用都经过运行的网关：solver 和模拟用户默认走 OpenAI 格式，所以推理内容（`reasoning_content`）会被记下来。

### 自建线的证据

```text
evidence/evaluations/<revision>/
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

`work/<direction>/base/` 是一个 `FROM trajevo-runtime:24.04` 的 Dockerfile 加上要复制进去的真实材料，由 build 派单编写。`trajevo base build` 把它冻结到 `evidence/bases/<digest>/`（构建日志在 `logs/builds/`），并构建成 `trajevo-base-<run-id>-<direction>:<digest>`。本运行的基础镜像自动算作已批准的镜像；缺失时，提交前会从冻结的上下文重新构建。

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

### 一次作业的过程

参考解、空操作、每次 solver 各是一个原生 Harbor job（`harbor run --config ...`），并发由 `harbor` 槽位控制：

1. Harbor 为这道题构建并启动容器（加上 compose 里声明的服务），运行 agent：参考解跑 `solution/`，空操作什么都不做，solver 用配置的 harness 和模型。solver 的模型调用经过运行的网关，按 `export.max_tokens` 做上下文压缩，所以一次长运行可能拆成多段。
2. 收集声明的产物，在独立的验证环境里判分：程序检查，或由 judge 模型按 rubric 打分。
3. 验证器出错（不是 solver 的问题）时，用原生 regrade 对已有产物重新判分，不重跑 solver；同一个修订的同一个阶段（比如 `solver-001`）累计最多重评 `harbor.retries` 次，每次再提交额外允许一次。
4. 已经有结论的作业永远复用；没结论的作业在提交内的重试或再提交时续上或重跑，重跑会重新调用模型（见第 8 节）。

运行时镜像里的 Claude Code 和 Codex 版本是固定的，写在 `resources/images/runtime.Dockerfile`，TrajEvo 让 Harbor 安装同一版本。

### Harbor 线的证据

```text
evidence/evaluations/<revision>/
  handed.json  review.json  report.json
  oracle.json  nop.json  solver-001.json   各阶段的结论摘要
  oracle/  nop/  solver-001/               原生 job 目录：result.json、每个 trial 的子目录（config、日志、产物、验证结果）
  <stage>-regrade-001/                     验证器重评（有的话）
  solver-001.md                            solver 的转写
```

## 5b. 原题直采：算子题

配置和一步步怎么跑见 [kernel.md](kernel.md)。

有些方向的题不是出出来的，是现成的。算子 benchmark 已经有上千道题，运行的价值在于解它们的轨迹，而不是题本身。这样的方向在 `plan.json` 里写 `"source": "import"`：它**不派出题会话**（下个版本会给它自己的 build 和 derive 派单），题由 `trajevo import` 从种子目录机械地打包进来。

```bash
trajevo import <run> <direction> --from <种子算子目录> [--image <kernel 基础镜像>] [--only 10_Relu,13_Elu] [--limit N] [--levels-file <分级报告.json>]
```

在构造测试集前，宿主机依次完成 DAG 去重、1.5 架构筛选和 [1.6 算子难度分级](kernel.md#16-算子难度分级)。已有 L1–L5 标签的算子直接沿用原等级，缺级的算子先查项目缓存，未命中时由 `judge` 按分级技能判定。导出时可同时查看算子复杂度 `meta.level` 和模型通过率 `meta.pass_rate`。`--screen-only` 在架构筛选后返回，`--skip-screen` 只跳过架构筛选。

种子目录里一道题是并排的两个文件：`<id>_<Name>.py`（PyTorch 参考实现，`Model` 和 `get_input_groups()` 定义了这个算子要做什么）和 `<id>_<Name>.json`（要支持的 shape 和 dtype）。导入阶段会按 CANN Bench 规则扩展出 1D～5D 非对齐尾块（自动保留 `chunk(k)` 等整除轴约束）和 7 类值域分布作为完整评测集，固化到 `.trajevo/kernel_cases/<op>/` 随算子复用；公开/私有拆分设置仍保留（`kernel.private_case_ratio`），默认 `0.0` 即私有集比例为 0、全部评测用例放入公开集。每道题打成一个原生 Harbor 任务包，逐个提交，一道题解不出来不影响其余的。

**agent 跑在环境里面**，也就是那台有卡的机器上，所以它的 Bash 调用就是 `cmake`、`make`、`bash evaluate_ascendc.sh`——和真正写算子的人敲的一样。环境由外部 provider 按镜像起（REST API 要、ssh 连），初始化时清空工作区、装上这次运行记录的那个 Claude Code 版本，并挂载 `cannbot-skills` 与 `ascendc-testcase-design` 技能包。判分脚本随任务包走，所以镜像不用预先准备什么。

参考实现与用例**分公开/私有两份**，是有意的。默认 `private_case_ratio=0.0` 时 solver 拿到 `model.py` 和全部公开用例（与 prepared 集一致，上限 30 条），一眼看懂接口契约即可直接进入设计与实现（不再设 Phase 2/Phase 6 自构测试集或精简阶段，提升蒸馏效率）；验证器那份在 `tests/` 下，附带完整的公开+（按比例拆出的）私有测试集，agent 碰不到——一份它能改的参考等于让它自己定自己的分。

### 这种题跳过什么，不跳过什么

- **不跑参考解**：没有人手里有一千个算子的正确 AscendC kernel，把它们做出来正是这次运行的目的。
- **不和同运行的题查重**：一个 benchmark 的题天然彼此相似，那条"请求重复了另一道题"的检查会在第一道之后拒掉整个 benchmark。
- **空操作必须仍然不过**：参考解不跑了之后，它就是证明判分没有白送分的那一条，照常执行。
- **solver 必须仍然通过且轨迹干净**：这才是这里"题通过了"的含义。

### 怎么判

判分分两步：先跑上游 `validate_ascendc_impl.py`（`resources/kernel/eval/`，出处和许可见其中的 `upstream.json`）查实现有没有退化成 torch 兜底——这种实现数值上会完美通过，测它等于教模型糊弄，所以它一票决定要不要往下编译；再跑 `measure.py` + `cases.py` + `compare.py`，从源码重编译并在 NPU 上逐个 case 独立 `try` 对比，浮点采用 cann-bench 对齐判定（整体 `MERE < τ` 且 `MARE < 10τ`，失败后走 normal/small/cancel 区域兜底，NaN 位置一致、单侧 Inf 饱和），整数/布尔逐位一致，拒绝空张量混过关。

退化检测读**退出码**不读输出，精度比对由独立进程输出结构化结果；验证器在**另一个新起的环境**里，从收集到的源码**重新编译**。所以 agent 干活时装过什么、留下什么构建产物，都不是被测的对象（`kernel/build` 在产物收集时就被排除）。答案错记 0 分；环境起不来、provider 够不到、判分脚本不在，都不写 reward 而留作未评分——记错了会把基础设施问题写成"agent 写不出 kernel"。

## 6. 导出

监督进程每两分钟和运行结束时导出一次（`data/export.py`）：

1. 只取结论和账本一致、状态为 accepted 的提交；一道题只取它最新通过的修订；种子题不导出（它属于做出它的那次运行）。
2. 每次通过的尝试（一道题有几次就是几条）从网关记录还原完整的模型上下文（增量记录按原样还原），切成段：主对话 `main`，压缩后的续段 `continuation` 和压缩调用 `compaction`，子 agent `subagent`；模拟用户自己的调用不进训练数据。
3. 丢掉有问题的：记录不完整或在测评后被改动、上下文里有凭据或来源标签、有一条回复的推理超过 `export.max_reasoning_chars`（配置了时）、和已导出的轨迹完全重复。被丢掉的按原因计数，写进 `summary.json` 的 `filtered`。
4. 写出文件，最后写 `manifest.json`。没有 manifest，或文件和 manifest 对不上，说明导出还没写完。

```text
export/
  sft.jsonl            每行一段：{"messages", "tools", "meta"}，OpenAI 格式，assistant 消息带 reasoning_content；主会话、子会话、压缩后的续段各一条
  summaries.jsonl      每次摘要生成一条，保留该次请求、工具定义和模型输出，不混入 sft.jsonl
  sessions.jsonl       每次通过且有回放记录的尝试一行，保留全局调用顺序和各段的关系
  trajectories.jsonl   每行一条轨迹：{"id", "meta", "segments": [{"index", "kind", "messages", "tools", ...}]}
  rollouts.jsonl       被导出的题（accepted 的最新修订）的每次 solver 尝试一行，包括其中没通过的：结束原因、调用次数、得分、用时、转写路径
  tasks/<revision>/    记录用到的题目
  environments/<digest>/  自建线题目用到的环境
  bases/               Harbor 题目用到的基础镜像上下文
  summary.json         计入的题数和轨迹数、没计入的轨迹数、轨迹的平均长度（`sizes`）、各方向的数量、过滤原因、账本问题
  manifest.json        TrajEvo 版本、运行格式、运行和配置指纹、harness 与运行时镜像、每个文件的大小和哈希
```

`meta` 里有：`task`（修订号）、`direction`、`track`、`environment`、`assignment`、`parent`（派生自哪道题）、`reused`（重用的项目库题，有时）、`counted`、`pass_rate`（模型在这道题上的通过率）、`attempt`、`model`、`tool_calls`、`user_turns`，sft 记录另有 `trajectory_id`、`segment`、`kind`、`sizes`，能判断时还有 `failed_call_turns`。

`mode: rl` 的运行导出所有计入的题（不管 solver 轨迹能不能当 SFT 数据导出），另外写两个文件：`rl_tasks.jsonl`（每道导出的 Harbor 题一行：路径 `tasks/<revision>`、方向、模型、尝试次数、通过次数和通过率）和 `rl_rollouts.jsonl`（模型的每次尝试一行：奖励 0/1、得分、结束原因、工具调用数，以及能从录制还原时的完整上下文 `segments`；上下文里有凭据或来源标签的那次尝试只留奖励和原因，`segments` 为空）。`trajevo merge` 也会合并这两个文件，每行加上 `run`。题目本身就是原生 Harbor 格式，连同用到的基础镜像上下文一起在 `tasks/` 和 `bases/` 里，可以直接交给按 Harbor 跑 rollout 的训练框架。

几个运行要合成一份数据集时用 `trajevo merge <name> <run> <run> ...`：输出在 `exports/<name>/`，结构同上；每条记录的 `meta.run` 标明来源运行，跨运行重复的题被剔除并列在 `summary.json` 里，manifest 记下每个来源导出的 manifest 哈希。

## 7. 运行结束

- 达到总目标时运行完成，还在跑的派单记为取消。没有派单能继续时运行结束为 `incomplete`，事件里附原因。
- 监督进程把这次运行的原题文本、总控的分析、方向规划和结果、各方向的世界和通过的题加入项目库 `.trajevo/library/`，供下一次运行起步；总控给条目写备注，把不该复用的退役（不删除）。
- `trajevo archive <run>` 压缩运行目录：出题会话的模型记录改写成增量形式，会话事件流 gzip，删掉会话 home 和环境文件；导出要用的输入、测评证据、账本和 solver 记录原样保留。

## 8. 规则细节

前面各节讲流程，这一节把调度、测评和导出的具体规则写全。

### 派单的状态

| 状态 | 什么时候 | 占名额 |
| --- | --- | --- |
| running | 会话在工作 | 占 |
| blocked | 会话用 `trajevo blocked` 提了问题，或提交次数用完、等总控决定（运行概况里列为"等你决定"） | 不占 |
| evaluating | 会话已结束，但它交的版本还在测评 | 不占 |
| accepted | 它交的题通过了 | — |
| unfinished | 版本用完且没有再给、到硬上限、会话自己放弃、提醒用完仍空闲、总控 `end` | — |
| cancelled | 运行达到目标或方向到了上限、会话连续 3 次因模型服务或进程故障结束、启动失败 | — |

- 等决定的派单：总控 `tell` 后同一个会话 `--resume` 接着做，再给一个版本；这个版本也没通过时再次挂起等决定，直到一共追加了 `extra_revisions` 个版本，之后用完就直接结束为 unfinished，不再等。每次挂起都重新计 `decide_minutes`，到时没有决定按默认处理（差一点就过的再给一版，其余 unfinished）。
- `trajevo end` 只结束这一个派单；加 `--drop-parent` 时，以后不再从它的父题派生，已经在跑的、从这道父题派生的派单不受影响。
- 硬上限 `backstop_minutes`：到时先提醒，宽限 `grace_minutes` 后结束。它只防会话卡死；正常情况下派单按版本数结束。
- "差一点就过"的精确条件：看这个派单最后一个被评分的版本，查原题、查已通过的题、评审、参考解都通过且空操作判为不通过（也就是只有 solver 没过），并且满足下面任一条：所有尝试里最高的部分分不低于 0.8；有一次尝试是因为工具调用次数用完而结束。

### 方向的饱和与暂停

- 只数结束为 accepted 或 unfinished 的派单，按结束时间排序；cancelled 不算。
- **饱和**：最新父题通过之后（或总控最近一次对这个方向发话之后，取较晚的），连续 `assignments.saturation` 个 derive 结束为 unfinished。饱和时不派 derive，派 build 出新父题；新父题通过后重新计数。已经在跑的 derive 继续。
- **暂停**：总控最近一次对这个方向发话之后，连续 `budget.unfinished_assignments` 个 build 结束为 unfinished。题已通过、只是因模型的通过率不计入的 build 不算在内：它做出了能派生的父题。暂停时这个方向不派新派单，已在跑的继续。
- 题已通过但不计入的派单，版本用完时同样等总控决定；总控不表态时默认再给一版，并按模型的通过率要求改难或改容易。
- "对方向发话"指 `trajevo tell <run> <direction>`（写进方向的 `guidance.md`）或 `trajevo plan`（改 `plan/directions.json`）；对单个派单的 `tell` 不算。

### 派生的父题选择

父题指被 derive 选来派生的题；方向的 `parents` 数的只是本运行 build 派单做出的第 0 代题，不含种子。

- 可选的父题：方向里已通过的题（包括通过的种子），派生代数小于 `assignments.max_depth`（默认 3），没被 `--drop-parent` 排除，且它所属第 0 代根父题家族下所有层级合计的已通过后代与在跑/已排队派生数未达到 `assignments.max_family_descendants`（默认 5，`null` 不限）。build 和 adopt 出的题是第 0 代，从它派生的是第 1 代；某家族满额后退出可派生池，若方向已无其他可派生家族则自动触发 build 出新父题。
- 排序：先选"家族"（有同一个第 0 代祖先的题）被派生次数最少的，再按 `depth + 已被派生次数 + 未完成派生罚分 + 臃肿验证器(>35 KB)罚分` 升序，再选代数小的，最后选最早通过的。这样可以先把根节点展开为平衡多分支树再逐层生长，避免退化成 1→1→1 链式单传。
- 同一道题可以同时被几个派单派生（在家族总上限内）。

### 预算

- `budget.evaluations`：一个运行最多评出结论的提交数（默认不限）。数的是结论为 accepted 或 rejected 的修订，unscored 不算。到了上限，新的修订开始测评时被拒；已经在测评或再提交续上的修订照常评完。
- `budget.seconds`：生产时间上限，到了运行结束为 budget_exhausted。
- 这两项和 `assignments.max_revisions` 是不同层面的限制：后者限制一个派单能交几个被评分的版本。

### 测评结论的合成

- 各阶段按顺序：查原题、查已通过的题、评审、参考解；参考解通过才跑空操作；空操作判为不通过才跑 solver。
- solver 按配置的次数全部跑完（不会因为第一次通过就停）。只要有一个阶段没评出来（服务或容器故障），结论就是 unscored，即使另一次尝试通过了；再提交时只补没评出来的阶段。
- 全部评出来以后：参考解通过、空操作不通过、至少一次尝试通过且轨迹能训练，是 accepted；否则 rejected。
- 一次提交内，没评出来的阶段会退避重试（30 秒起，每次翻倍，共 `budget.infrastructure_retries` 次）。**重试会把这个阶段从头再跑一遍**：比如模型的一次尝试中途服务故障，重试就是把这次尝试从头再跑，模型调用要重新花费。已经评出结论（不论通过与否）的阶段永远不重跑。

### 原题查重（脚本）

题目里 agent 能看到的文字（需求、人设、系统提示、种子数据和其他文件；Harbor 题还有用到的基础镜像上下文）合在一起，和原题查重文本比对，下面任何一条都拒：

- 某道原题的 8-gram（`leakage.ngram`）有超过 30%（`leakage.max_containment`）出现在题目里；
- 有一段很长的文字和原题逐字相同；
- 有文件原样复用了原题的文件；
- 出现了 `leakage.source_labels` 里配置的基准名字或别名；
- 有读不出文字、没法检查的二进制文件（`leakage.allow_unchecked_binaries` 关闭时）；
- 不该给 agent 看的内容（人设、参考解、验证器里的文字）漏进了 agent 能看到的文件。

这一步只能查出照抄。翻译、改写和换名字数字的变体，由评审的"不是原题变体"判（父题默认拒题，派生题不判，因为派生派单看不到原题）。

### 已通过题的查重

- 比对对象：本运行其他已通过的题，和项目库里早先运行通过的题（退役的不算）。同一道题的其他修订不算；adopt 交的种子和重用的题不和它自己在库里的原版比，但和其他题照常比。
- 两项判定：参考解相同（自建线比 `solution.json` 的步骤，Harbor 线比 `solution/` 目录的内容哈希），或请求文本（`instruction.md` 加 `persona.md`）与某道题的包含度超过 `leakage.max_sibling_containment`（默认 0.6，按 n-gram 计算，两个方向都算）。
- 两个修订同时在测评时，可能都先通过查重；先得出 accepted 的那个算数，后一个在定结论前会再查一次，被拒。

### 凭据流向

上游 key 只在网关里；总控、出题会话、solver 和验证端拿到的都是网关令牌。

- 上游 key 只写进网关的配置。网关给每个角色、每条记录（每个出题会话、每个试次）签一个令牌，只能写这条记录。
- 出题会话的环境变量里只有自己的令牌。自建线试次的令牌经 runner 的标准输入传入，runner 起环境的工具进程时去掉 `*_KEY`、`*_TOKEN`、`*_BASE_URL` 变量。Harbor 线的 solver 和验证端由 Harbor 按作业配置拿到各自的令牌。
- 提交时宿主检查题目和环境的每个文件，含有本运行任何凭据（上游 key 或令牌）的直接拒绝。导出时上下文里出现凭据的轨迹被过滤。

### 模型调用的失败与重试

由内到外有三层：

1. **网关**只在两种确定没有被上游处理的情况下重发：复用的连接已被上游关闭（请求还没发出去，最多 2 次）；上游明确拒绝、换一条路由就能服务的特定 400（"must be passed back" 一类，最多 3 次）。其他失败（超时、5xx、连不上）原样返回 502，不重发。
2. **调用方**：自建线的 runner 对 408、409、429、5xx 等重试 4 次（1、2、4、8 秒）；出题会话和 Harbor solver 用的 Claude Code、Codex 按它们自己的规则重试。这些重发是新的上游调用，上游是否对失败的那次计费由上游决定，TrajEvo 不能保证。
3. **测评**：试次最终失败（`model_error`）记为没评出来，按上面"测评结论的合成"重试或留待再提交。

一个试次重跑时，失败那次的模型记录另存为 `<job>.abandoned-<时间>.jsonl`（仍计入用量），重跑的写进新记录，所以导出的轨迹只含最后完整跑完的那次。自建线一个记录里只认最后一段对话；两条线都不训练"以失败调用结束、后面又开始了新对话"的那一段。

### Harbor 作业的恢复

- 作业目录里已经有结论的，直接复用。
- 进程中途死掉、目录里还没有试次的，用 `harbor jobs resume` 续上；已经有试次但没跑完的，归档旧目录后重跑。
- 试次以基础设施错误结束的，在提交内重试和再提交时用 `jobs resume -f <错误类型>` 重跑这个试次。
- 验证器或判分出错的，用原生 regrade 只重判已有产物：同一个修订的同一个阶段累计最多 `harbor.retries` 次（重评目录 `<stage>-regrade-NNN` 留在证据里，跨重启累计），每次再提交额外允许一次。

### 运行的结束状态

- **completed**：通过的题达到 `target`。还在跑的派单记为 cancelled；它们已经交出去的测评在各自进程里继续，结论照常写进账本。完成时的导出和加入项目库已经做了，这些迟到的结论要等下次导出才会进去：对已完成的运行再执行 `trajevo start`，监督进程会立即判定已完成并重新导出、再加一次项目库。
- **incomplete**：所有会话都空闲且没有待发消息、没有方向能派新派单（都暂停、饱和而没有 build 可派、到了上限、或在等总控回答）、也没有在测评的提交。等总控决定的派单在 `decide_minutes` 内让运行保持在跑；总控的 `tell` 会唤醒停下的运行。
- 不论以哪种状态结束（包括 stopped 和中断），监督进程退出前都会导出一次并把运行加入项目库。加入是幂等的：已有的题不重复加，世界的条目更新内容但保留备注和退役状态。
- **budget_exhausted**：生产时间到了 `budget.seconds`（调高后才能继续）。**stopped**：`trajevo stop`。stopped 和 incomplete 都可以用 `trajevo start` 继续，incomplete 通常要先 `tell` 或 `plan` 给方向新的指引。

### 合并导出

- 至少两个不同的运行；每个运行都必须有完整的导出（`manifest.json` 存在，且每个文件的大小和哈希与它一致），否则拒绝，提示重新导出。不检查各运行的配置或版本是否相同，manifest 里记下了每个来源的版本和配置指纹。
- 按命令行里运行的顺序处理：后面运行里的题，只要和前面运行保留下来的某道题参考解相同或请求包含度超过阈值，就连同它的所有记录一起剔除，列进 `summary.json` 的 `left_out`。所以排在前面的运行优先保留。
- 输出目录已存在时整个重写。合并后如果有轨迹 ID 重复，报错。

### 归档与继续

归档删掉会话 home（CLI 自己保存的对话历史在里面）和会话的环境文件，所以继续运行时，没结束的派单无法接上原来的对话；归档前最好让运行先结束或停下。导出、测评证据、账本和 solver 记录不受影响，归档后照样能导出和合并。

### 导出的数据格式

- `sft.jsonl` 每行：`messages`（OpenAI 格式的列表，assistant 消息可能带 `reasoning_content`，取决于上游是否返回）、`tools`（这一段可用的工具定义）、`meta`。
- `meta`：`pass_rate`（模型在这道题上的通过率）、`counted`（这道题是否计入份额；太容易的题不计入，轨迹照样导出）、`task`（修订号，字符串）、`direction`、`track`（`harness` 或 `harbor`）、`environment`（自建线是环境 digest，Harbor 线为 null）、`assignment`、`parent`（派生题的父题修订号，非派生为 null）、`reused`（重用的项目库题 id，只有重用的题有）、`attempt`（第几次尝试，从 0 起）、`model`（solver 模型名）、`tool_calls`、`user_turns`；sft 每行另有 `trajectory_id`、`segment`（段序号）、`kind`（`main`、`continuation`、`compaction`、`subagent`）；合并后另有 `run`。
- 每段有独立的 `trajectory_id`，同次尝试共享 `root_trajectory_id`。`parent_trajectory_id` 指向发起子任务、生成摘要之前或提供摘要的那一段。并发时按 `events[].seq` 看调用先后，不要拼接各段。
- `tool_calls`、`user_turns` 是整次尝试的数，不是这一段的。
- `sizes` 是这一段的字符数：`reasoning_chars`、`content_chars`、`tool_argument_chars`（模型写的）、`tool_result_chars`（模型读的），以及 `assistant_turns`、`tool_calls`。
- `failed_call_turns` 是这一段 `messages` 里含有返回错误的工具调用的 assistant 消息下标，供训练时决定是否不计 loss；消息本身不改。自建线来自 runner 记下的出错调用（1.1.0 起的试次），Anthropic 协议的记录来自 `is_error`；判断不了时（例如 Codex 的记录）没有这个字段。

### 从导出文件还原一次会话

从训练行 `meta.root_trajectory_id` 取 ID，执行以下命令（也可直接调用 `trajevo.data.session.restore_session(path, root_trajectory_id)`）：

```bash
python -m trajevo.data.session export/sessions.jsonl <root_trajectory_id> > replay.json
```

`events` 按网关请求开始顺序排列，`request.messages`、`request.tools` 已展开，`response` 是该次模型回复。`segment` 对应 `segments` 下标；没有进入训练的旁路调用可以为 null。`spawn_seq` 和 `spawn_tool_call_id` 定位父回复中的具体子任务，`agent_id` 跨压缩保持不变。找到 `kind=compaction` 的段，按 `call_seqs` 查看生成摘要的输入和输出，再看以它为父段的 `continuation` 实际收到了什么。`link` 说明关系依据；缺少明确的父调用 ID 时按提示或上下文匹配，有歧义标 `unresolved`。这是网关可见内容的回放，不执行工具，也不能恢复未上报的客户端内部操作。旧记录缺少可校验的原始日志时不伪造事件，见 `summary.json` 的 `missing_sessions`。

每次压缩的完整摘要生成对话单独写入 `summaries.jsonl`，压缩前后的普通任务段仍写入 `sft.jsonl`。导出不添加消息权重或损失掩码，哪些回复参与训练由下游框架决定。`root_success` 只代表整次尝试通过，子任务没有独立结论时 `agent_status=unknown`，已知调用失败时为 `failed`。

## 输出总表

| 位置 | 什么时候产生 | 用途 |
| --- | --- | --- |
| `plan/` | 规划和调整时 | 调度的输入：方向、总目标、并发 |
| `references/` | 建运行时 | 【参考】查重的依据、总控的分析 |
| `shared/` | 生产中 | 【参考】build 派单收集的材料和可复用组件 |
| `work/<direction>/` | 生产中 | 【参考】方向的世界和共享笔记；派单工作区 |
| `evidence/` | 每次提交和测评 | 【导出依据】冻结的题目和世界、结论、证据、试次的模型调用、防篡改账本；写入后不改 |
| `export/` | 生产中定期、结束时 | 训练数据 |
| `logs/` | 生产中 | 【日志】监督进程日志、给总控的事件、给会话的消息、会话事件流、出题会话的模型调用、作业日志、用量 |
| `private/` | 生产中 | 令牌和网关配置、会话 home、进程记录和锁；不要分享 |
| `exports/<name>/` | `trajevo merge` | 多个运行合成的数据集 |
| `.trajevo/library/`、`.trajevo/wiki/` | 运行结束、总控记录时 | 跨运行的积累 |
