# 架构

操作者只和总控（desk）对话，每个 `trajevo-desk` workspace 是一个独立的总控对话，运行在宿主 Paseo 里。出题会话是宿主上的 Claude Code 或 Codex CLI 进程，不经过 Paseo。build 派单和总控一样能读原始材料、能联网；derive 派单离线工作。宿主代码只封装一个边界：提交测评。

0. **总控**：目录的项目设置指向总控专用的常驻网关，按 `roles.desk.model` 调用模型。它读需求和参考材料，用 `trajevo` 命令建运行、写原题查重文本、规划方向、启动生产、调整负载、指导出题会话，事后汇报；只有删除、清理这类不可逆操作才问操作者。
1. **方向**（`directions.json`）：每个方向是 id、标题、自由文本的 brief、题数和可选的父题数 `parents`（默认题数的五分之一），可选地关联一个知识库 idea。它是引导，不是规则：线别、交互形态、系统提示、工具、难度都由出题会话决定，并按测评报告调整。宿主只校验格式。
2. **监督进程**（`trajevo supervise`，由 `trajevo start` 在后台启动，派单逻辑在 `production/assignments.py`）：按 `load.json` 的 `producers` 起满派单，空出的名额先给（已通过加在跑的派单）相对题数最少的方向，每个方向在跑的派单不超过它剩余的题数。每个派单是一个新的出题会话（`agents/local.py`：Claude Code 以 `--input-format stream-json` 常驻，标准输入由一个小的转发进程 `agents/relay.py` 握着，宿主放进会话收件目录的消息会在它工作中途送达；Codex 每一轮一个 `codex exec` 进程。事件流写进 `private/sessions/<派单>/`；home 是本会话专用的，环境变量里只有网关令牌；工作区 `work/<方向>/<派单>/`），出一道题。派单按提交次数结束：最多 `assignments.max_revisions` 个被评分的版本（未评分的不算）；`remind_minutes` 后还没提交会提醒它先交一版；`backstop_minutes` 只是防卡死的硬上限。派单有两种：**build** 在方向还缺父题、且没有别的 build 在跑时派出，建或扩展方向的世界并出一道父题；**derive** 在方向有通过的题后派出，选家族用得最少、本题用得最少、离根最近的那道，派生深度不超过 `assignments.max_depth`，把它的冻结包、它跑过的环境副本和它的报告与 solver 转写复制进工作区。会话进程崩溃或模型调用失败后，监督进程请它继续。监督进程投递总控的消息（常驻会话随时送达）、提醒空闲的会话、在模型调用失败后请会话继续、提交次数用完或到硬上限时结束会话、题通过就结束会话；同一方向连续 `budget.unfinished_assignments` 个派单没交出通过的题就暂停这个方向，等总控 `tell` 或 `plan`。它不做测评。
3. **出题会话**：build 读 `assignment.md`、方向的笔记、`summary.md` 和参考材料，自建线写方向的 `environment/`（MCP 工具服务、状态、种子、导出、自测），Harbor 线写方向的 `base/` 并用 `trajevo base build` 构建成本运行的基础镜像，更新 `summary.md`，再在 `tasks/` 出父题；derive 只读工作区和 `assignment.md`（其中附上通过原题查重的 `summary.md`），没有联网工具，在父题副本上改题，自建线的题始终跑在父题的冻结环境上。两种都先 `trajevo claim` 登记做什么；`trajevo check` 不计分自测（Harbor 线用原生 job 跑 oracle 和 nop），`trajevo submit` 提交，报告同步返回；`trajevo note` 给后来的派单留经验。
4. **提交测评**（`production/submit.py`）：`trajevo submit` 先冻结任务（自建线连同环境，修订号取自冻结后的副本），在前台检查格式，然后在独立的后台进程（`trajevo evaluate`）里测评并等它出报告；调用方的命令被中断时测评照常进行，再提交同一任务会接上等待。测评对照原题查重（脚本，硬性），再对照本运行其他已通过题的请求（指令和人设，包含度超过 `leakage.max_sibling_containment` 就拒，同一道题的修订不算），评审模型按 `resources/harness/review.md` 审题（父题按 `review.required` 的三项拒题，派生题按 `review.required_derived`，不含 `not_a_variant`；其余只反馈；同时给它看最相近的原题），然后跑参考解、空操作和 solver，再检查轨迹记录。每个阶段的结果单独落盘并写入账本；同一快照再提交返回已有结论（复用前对照账本：崩溃漏记的补记，被改过的拒用），未评分的阶段从断点继续。
5. **自建线的试次**（`harness/trial.py`、`harness/container.py`、`resources/harness/launch.py`）：每个运行一个常驻测评容器（运行时镜像）。每个试次经 `docker exec` 进容器，用为它保留的独立 uid 和目录运行，结束时（或超时被 `launch.py kill` 结束时）这个 uid 的所有进程一并结束；环境和种子以 tar 传入，规格和模型 key 只经 runner 的标准输入；solver 跑完后才把 `tests/` 传进去，由另一个 uid 运行验证器。`runner.py` 是零依赖的工具调用循环：`tool_calling` 是系统提示加业务工具；`conversation` 再加模拟用户，用户工具只接给用户一侧。不做上下文压缩，靠工具调用上限、用户轮数、单条工具结果截断和调用前的上下文估算（超限以 `context_exhausted` 结束）。并发由 `load.json` 的 `trials` 控制，跨进程用文件锁的槽位。
6. **Harbor 线的试次**（`evaluation/harbor.py`）：`harbor lint` 有发现即拒；每个任务照 Harbor 的方式起自己的容器，oracle、nop、solver 各是一个原生 job，独立验证环境判分；未评分的 verifier 错误用原生 regrade 只重评已有产物。并发由 `harbor` 槽位控制。
7. **导出**（`data/export.py`）：只用和账本一致的结论；一道题按最新通过的版本计入；轨迹来自网关记录，检查完整性、凭据、来源标签和重复后写成 `sft.jsonl`（OpenAI 格式，assistant 消息保留 `reasoning_content`）。

事件由监督进程推给发起运行的总控对话：进展（每 5 道通过的题）、新的父题、方向完成、派单受阻、方向暂停、未评分增多、运行结束（附原因）。总控对话关闭期间的事件记在 `events.jsonl`，回来时用 `trajevo events` 取。

## 每个事实的写入方

| 文件 | 写入方 |
| --- | --- |
| `run.json`（会话、派单、暂停的方向、运行状态） | 监督进程；`trajevo new`、`start`、`stop` 在它不运行时写 |
| `directions.json`、`references/`、`load.json` | 总控的 `trajevo plan`、`references`、`load` |
| `work/<方向>/environment/`、`base/`、`summary.md` | 方向当前的 build 派单（同一时刻只有一个） |
| `work/<方向>/<派单>/`（任务） | 出题会话；`assignment.md`、`CLAUDE.md`、技能和派生的初始副本由监督进程写 |
| `materials/`、`components/` | build 派单 |
| `bases/` | `trajevo base build` |
| `private/sessions/<派单>/` | 会话的 CLI 进程（事件流、进程号） |
| `work/<方向>/notes.md`、`claims.md`、`guidance.md` | 出题会话的 `note`、`claim`；总控的 `tell`（都带锁追加） |
| `tasks/`、`environments/`、`submissions/`、`evaluations/`、`ledger.jsonl` | `trajevo submit` 和它启动的 `trajevo evaluate`（每个提交一个锁，账本一个锁） |
| `threads/`、`outbox/`、`events.jsonl`、`private/desk-*.json` | 监督进程；`trajevo tell` 往线程里追加消息 |
| `export/`、`reports/usage.json` | 监督进程（定期）和导出 |
| `.trajevo/wiki/events.jsonl` | `trajevo wiki`（写入前对照所有运行的原题）；页面由事件和各运行的结果重新生成 |
| 总控目录 `desk.home`、Paseo `config.json` 的 `trajevo` provider | `trajevo setup` |

判分结论在宿主上没有物理隔离：总控和出题会话能改文件。账本让误改可见（导出和 `status` 逐条校验），但拦不住刻意改写整条链。
