# 架构

按时间顺序的完整流程、两条线的做法和每一步的输出见 [workflow.md](workflow.md)；进程、锁、存储格式和算法见 [internals.md](internals.md)；这里讲模块分工和每个文件的写入方。

操作者只和总控（desk）对话，每个 `trajevo-desk` workspace 是一个独立的总控对话，运行在宿主 Paseo 里。出题会话是宿主上的 Claude Code 或 Codex CLI 进程，不经过 Paseo。build 派单和总控一样能读原始材料、能联网；derive 和 adopt 派单离线工作。宿主代码只封装一个边界：提交测评。

0. **总控**：目录的项目设置指向总控专用的常驻网关，按 `roles.desk.model` 调用模型。它读需求和参考材料，用 `trajevo` 命令建运行、写原题查重文本、规划方向、启动生产、调整负载、指导出题会话，事后汇报；只有删除、清理这类不可逆操作才问操作者。它边分析边开工：想清楚一个方向就 `plan` 并 `start`，再陆续加方向，然后按运行概况持续调整，而不是一次规划完就等待。
1. **计划**（`plan/target.json`、`plan/directions.json`）：运行的总目标 `target`（运行在通过数达到它时完成；第一次 `trajevo plan` 必须给出）和方向。每个方向是 id、标题、自由文本的 brief、它在总目标里的份额 `count`、可选的上限 `cap`（默认份额乘以 `assignments.over_share`，即两倍）、至少要出的父题数 `parents`（默认份额的五分之一），可选地关联 wiki 里的一个 idea（`idea:<slug>`，记录这个方向在尝试哪个想法），可选地从项目库起步：`world`（以前某个方向的世界，`trajevo plan` 时复制进还没有世界的方向）、`seeds`（以前通过的题，作为种子父题，不计入题数；有种子时 `parents` 可以为 0）和 `reuse`（以前通过的题，或一个世界的全部题，原样交给本运行的模型再做，计入题数并导出；`production/reuse.py`）。它是引导，不是规则：交互形态、系统提示、工具、难度都由出题会话决定，并按测评报告调整。线别按数据要教的能力定：自建线练特定领域的工具调用，Harbor 线练需要终端、文件、真实软件或长程的工作。宿主只校验格式。
2. **监督进程**（`trajevo supervise`，由 `trajevo start` 在后台启动，派单逻辑在 `production/assignments.py`）：按 `plan/load.json` 的 `producers` 起满派单，不超过总目标还差的数量。空出的名额先给没达到份额的方向（按已通过加在跑的数量相对份额排序），再给还没到上限的方向，所以停滞方向的名额会流向产出好的方向。每个派单是一个新的出题会话（`agents/local.py`：Claude Code 以 `--input-format stream-json` 常驻，标准输入由一个小的转发进程 `agents/relay.py` 握着，宿主放进会话收件目录的消息会在它工作中途送达；Codex 每一轮一个 `codex exec` 进程。事件流写进 `logs/sessions/<assignment>/`；home 是本会话专用的，环境变量里只有网关令牌；工作区 `work/<direction>/<assignment>/`），出一道题。派单按提交次数结束：最多 `assignments.max_revisions` 个被评分的版本（未评分的不算）；`remind_minutes` 后还没提交会提醒它先交一版；`backstop_minutes` 只是防卡死的硬上限。派单有四种：**adopt** 每个种子一个，最先派出，把项目库里的种子题和它的环境复制进工作区，离线在本运行重新完整测评（只改测评要求改的地方），通过后进父题池，不计入题数、不导出；没接入的种子在总控对这个方向发话后重试；**salvage** 自动接力抢救前序未通过但最后一版已过 `oracle`（且 `nop` 失败、查重干净）的 `build`/`derive` 任务，离线短会话定点修复并沿用原题名；**build** 每个方向同一时刻最多一个，在总目标剩余超过 5% 且方向尚有派生余量而父题少于 `parents`、或没有可派生的题、或派生饱和时派出，建或扩展方向的世界并出一道父题；**derive** 在方向有通过的题后就派出，和 build 并行（方向有可派生的题时先派生，再派 build），按平衡树键 `(家族派生次数, depth + 有效派生次数, depth, submitted_at)` 选父题，受 `assignments.max_depth` 与单家族全层级后代上限 `assignments.max_family_descendants`（默认 5）约束，把冻结包、环境副本和 `parent/` 资料复制进工作区；自建线 Claude Code 派生会话通过后，若未达 `assignments.tasks_per_session`（默认 2）且上下文未超 `session_reuse_max_tokens`（默认 150000），通过宿主工作区的 `.trajevo/current.json` 直接热复用同一进程承接同冻结环境的下一道派生题。方向在最新父题之后连续 `assignments.saturation` 个 derive 派单没交出通过的题，就算**饱和**：暂停派生，等 build 出新父题或总控发话。自建线的 build 和 derive 页面会列出方向世界里哪些工具已有题用到、哪些还没有。会话进程崩溃或模型调用失败后，监督进程请它继续。监督进程投递总控的消息（常驻会话随时送达）、提醒空闲的会话、在模型调用失败后请会话继续、提交次数用完时让派单挂起等总控决定、到硬上限时结束派单、题通过就结束会话；同一方向连续 `budget.unfinished_assignments`（默认 2）个 build 派单没交出通过的题就暂停这个方向，等总控 `tell` 或 `plan`。它不做测评；`reuse` 里的题由它以总控的身份原样交上去，各自在独立的测评进程里评（同时在测的不超过测评并发），还没评出结论的占着方向的份额。
3. **出题会话**：build 读 `assignment.md`、方向的笔记、`summary.md` 和参考材料，自建线写方向的 `environment/`（MCP 工具服务、状态、种子、导出、自测），Harbor 线写方向的 `base/` 并用 `trajevo base build` 构建成本运行的基础镜像，更新 `summary.md`，再在 `tasks/` 出父题；derive 只读工作区和 `assignment.md`（其中附上父题文件、工作区文件清单、工具清单和通过原题查重的 `summary.md`，并在 `parent/` 自动生成 `solver-summary.md`、`world-index.md` 和同环境已验证调用示例 `tool-examples.md`，`production/parent.py`），没有联网工具，在父题副本上做结构化增量改题，自建线的题始终跑在父题的冻结环境上。两种都先 `trajevo claim` 登记做什么；`trajevo check` 不计分自测（Harbor 线用原生 job 跑 oracle 和 nop），`trajevo submit` 提交，报告同步返回；`trajevo note` 给后来的派单留经验。
4. **提交测评**（`production/submit.py`）：`trajevo submit` 先冻结任务（自建线连同环境，修订号取自冻结后的副本），在前台检查格式，然后在独立的后台进程（`trajevo evaluate`）里测评并等它出报告；调用方的命令被中断时测评照常进行，再提交同一任务会接上等待。测评对照原题查重（脚本，硬性），再对照本运行和项目库里早先运行已通过的题（参考解与某道题相同，或请求文本即指令和人设与某道题的包含度超过 `leakage.max_sibling_containment` 就拒；同一道题的修订不算，种子不和它自己在库里的原版比），评审模型按 `resources/harness/review.md` 审题（父题按 `review.required` 的三项拒题，派生题按 `review.required_derived`，不含 `not_a_variant`；其余只反馈；同时给它看最相近的原题），然后跑参考解、空操作和 solver，再检查轨迹记录。每个评出结论的阶段结果单独落盘并写入账本，提交的结论也写一条；同一快照再提交返回已有结论（复用前对照账本：崩溃漏记的补记，被改过的拒用），未评分的阶段从断点继续。
5. **自建线的试次**（`harness/trial.py`、`harness/container.py`、`resources/harness/launch.py`）：每个运行一个常驻测评容器（运行时镜像）。每个试次经 `docker exec` 进容器，用为它保留的独立 uid 和目录运行，结束时（或超时被 `launch.py kill` 结束时）这个 uid 的所有进程一并结束；环境和种子以 tar 传入，规格和网关令牌（按角色和记录 ID 签发，不是上游 key）只经 runner 的标准输入；solver 跑完后才把 `tests/` 传进去，由另一个 uid 运行验证器。`runner.py` 是零依赖的工具调用循环：`tool_calling` 是系统提示加业务工具；`conversation` 再加模拟用户，用户工具只接给用户一侧。不做上下文压缩，靠工具调用上限、用户轮数、单条工具结果截断和调用前的上下文估算（超限以 `context_exhausted` 结束）。并发由 `plan/load.json` 的 `trials` 控制，跨进程用文件锁的槽位。
6. **Harbor 线的试次**（`evaluation/harbor.py`）：`harbor lint` 有发现即拒；每个任务照 Harbor 的方式起自己的容器，oracle、nop、solver 各是一个原生 job，独立验证环境判分；未评分的 verifier 错误用原生 regrade 只重评已有产物。并发由 `harbor` 槽位控制。
7. **导出**（`data/export.py`）：只用和账本一致的结论；一道题按最新通过的版本计入；种子不导出；导出目录只保留记录用到的任务和环境；轨迹来自网关记录（网关把每次请求存成它与同一日志里最近一次请求的差异：相同的字段只记名字，对话只存新增的消息；读取时 `data/compact.py` 原样还原），检查完整性、凭据、来源标签和重复后写成 `sft.jsonl`（OpenAI 格式，assistant 消息保留 `reasoning_content`）。
8. **项目记忆**：`.trajevo/wiki/` 记学到的东西（总控写；已不在项目里的运行记下的知识照样发布）；`.trajevo/library/`（`production/library.py`）记做出来的东西：原题文本和各次分析、规划与结果、方向的世界、通过的题，以及它们用到的环境和基础镜像上下文。运行结束时监督进程把它加进去（`trajevo library add` 补加更早的运行），总控写备注、退役条目，从不删除。每个条目记录项目库格式，格式不同的条目不能用。

事件由监督进程推给发起运行的总控对话：运行概况（生产中每 `desk.review_minutes` 一份，`interfaces/digest.py`：各方向这段时间通过和被拒的数量与原因、饱和或暂停、在跑的派单、排队等位置的派单数、等总控决定的派单、空闲内存与 commit 余量、出题会话实测占用、CPU、占内存最多的其他程序、测评并发、各角色模型调用成功数、未评分的提交）、进展（每 5 道通过的题）、新的父题、方向饱和、种子没能接入、方向达到份额、派单受阻、方向暂停、未评分增多、运行结束（附原因）。总控对话关闭期间的事件记在 `logs/events.jsonl`，回来时用 `trajevo events` 取。

## 每个事实的写入方

| 文件 | 写入方 |
| --- | --- |
| `run.json`（会话、派单、暂停的方向、运行状态） | 监督进程；`trajevo new`、`start`、`stop` 在它不运行时写 |
| `plan/`（`directions.json`、`target.json`、`load.json`）、`references/` | 总控的 `trajevo plan`、`references`、`load` |
| `work/<direction>/environment/`、`base/`、`summary.md` | 方向当前的 build 派单（同一时刻只有一个） |
| `work/<direction>/<assignment>/`（任务） | 出题会话；`assignment.md`、`CLAUDE.md`、技能和派生的初始副本由监督进程写 |
| `shared/materials/`、`shared/components/` | build 派单 |
| `evidence/bases/` | `trajevo base build`（构建日志在 `logs/builds/`） |
| `logs/sessions/<assignment>/` | 会话的 CLI 进程（事件流、进程号） |
| `work/<direction>/notes.md`、`claims.md`、`guidance.md` | 出题会话的 `note`、`claim`；总控的 `tell`（都带锁追加） |
| `evidence/`（`tasks/`、`environments/`、`submissions/`、`evaluations/`、`ledger.jsonl`） | `trajevo submit` 和它启动的 `trajevo evaluate`（每个提交一个锁，账本一个锁；测评进程的输出在 `logs/jobs/`） |
| `evidence/model-calls/`、`logs/model-calls/` | 网关：solver、模拟用户和 judge 的调用进前者，producer 的进后者 |
| `logs/threads/`、`logs/events.jsonl`、`private/outbox/`、`private/desk/` | 监督进程；`trajevo tell` 往线程里追加消息 |
| `export/`、`logs/usage.json` | 监督进程（定期）和导出 |
| `.trajevo/wiki/events.jsonl` | `trajevo wiki`（写入前对照所有运行的原题）；页面由事件和各运行的结果重新生成 |
| `.trajevo/library/` | 运行结束时的监督进程、`trajevo library add`；备注和退役由总控的 `trajevo library note/retire` 写 |
| `references/analysis.md` | 总控 |
| 总控目录 `desk.home`、Paseo `config.json` 的 `trajevo` provider | `trajevo setup` |

判分结论在宿主上没有物理隔离：总控和出题会话能改文件。账本让误改可见（用到一个结论时核对它的文件，最终导出逐个核对全部文件），但拦不住刻意改写整条链。
