# TrajEvo

[English](README.en.md)

把"要什么训练数据、基于什么材料"变成经过验证的 agent 轨迹：总控（desk）理解需求、规划方向（direction），出题会话（producer）写任务，`trajevo submit` 在隔离环境里评审和求解，通过的轨迹导出为训练数据。不限定输入数据集。

产出有两条线，按数据要教的能力选择：
- **自建 harness 线**（练特定领域的工具调用：选对工具、参数准确、链式依赖、先查再改、报错恢复、守政策、向客户澄清）：解题 agent 只有系统提示和业务工具，没有终端、文件，长上下文也不压缩，所以题目难在工具怎么用，并且在一段对话内能完成。环境是出题会话写的 MCP 工具服务加业务状态，在运行的测评容器里执行。
- **昇腾 AscendC 算子生成线**使用 `ProRL-Agent-Server` 和 [ascendc-sandbox](packages/ascendc-sandbox/README.md) 采样、归档并独立验证算子，默认要求加速比超过 `torch.compile` 的 1.2 倍。远程 NPU 模式下宿主机无需 Docker 或 Harbor，RL 训练可复用同一套沙箱。

### 算子导入与难度分级

`trajevo import` 在 **1.5 架构筛选之后、构造测试集之前**补齐 L1–L5 等级。已有分级的题沿用原等级，只有缺级且未命中缓存的题才会调用 `judge` 执行 [算子难度分级技能](src/trajevo/resources/skills/operator-difficulty-grading/SKILL.md)。

```mermaid
flowchart TD
    A["1.2 本地 DAG 去重"] --> B["1.5 架构筛选"]
    B -->|保留| C{"1.6 已有等级？"}
    C -->|有| D["沿用原等级"]
    C -->|无| E["查缓存，缺失时按技能补级"]
    D --> F["构造测试集并打包"]
    E --> F
    F --> G["采样、独立验证和导出"]
```

混合题集可用 `--levels-file` 指定转换报告。导入结果含 `level` 和 `level_source`，导出的 `meta.level` 记录算子复杂度，`meta.pass_rate` 记录模型通过率。标签来源、缓存和命令示例见 [算子导入指南](docs/kernel.md#16-算子难度分级)。

### 文档导航

| 文档 | 内容 |
| --- | --- |
| **[docs/kernel.md](docs/kernel.md)** | **昇腾 AscendC 算子生成指南（REST/SSH 沙箱配置、DAG 去重、架构筛选、L1–L5 分级、5 闸验证与纵向流程图）** |
| [packages/ascendc-sandbox/README.md](packages/ascendc-sandbox/README.md) | 独立可安装的算子采样与验证沙箱包（供 SFT 生产与 RL 训练共用） |
| [docs/workflow.md](docs/workflow.md) | 完整运行流程、自建/终端两条线、导出格式与调度规则细节 |
| [docs/architecture.md](docs/architecture.md) | 模块分工、监督进程调度与每个文件的写入方 |
| [docs/environments.md](docs/environments.md) | 容器隔离、自建线环境规范与基础镜像 |
| [docs/internals.md](docs/internals.md) | 进程模型、锁与槽位、网关增量存储、账本、查重、轨迹还原与版本格式 |
| [docs/repository-layout.md](docs/repository-layout.md) | 源码目录划分、继续/分叉/归档与消息线程机制 |
| [configs/README.md](configs/README.md) | 完整配置项说明与可在线调整字段 |

## 安装与配置

> **昇腾 AscendC 算子分支（REST 远程 NPU 沙箱）不需要 Harbor，宿主机也不需要 Docker**：拉取子模块并安装依赖后，直接参考 [docs/kernel.md](docs/kernel.md) 与 [configs/local.example.yaml](configs/local.example.yaml) 运行即可。

```bash
git submodule update --init --recursive
uv pip install -e third_party/ProRL-Agent-Server --no-deps
uv pip install -e packages/ascendc-sandbox --no-deps
uv pip install -e .
cp configs/local.example.yaml configs/local.yaml
```

在 `configs/local.yaml` 填写模型服务地址和 key，然后在项目目录执行一次：

```bash
trajevo setup
```

它构建运行时镜像和网关镜像，并在宿主 Paseo 里准备总控：总控目录 `desk.home`（默认 `~/.trajevo/desk`，必须在 git 仓库之外）、总控专用的常驻模型网关、名为 "TrajEvo" 的 provider（写入 Paseo 的 `config.json`，原文件备份为 `config.json.bak`，然后 `paseo reload`，不重启 daemon）、`trajevo-desk` 项目和第一个 workspace，并在 `~/.claude.json` 里把总控目录标为已信任。可重复执行；升级 TrajEvo 或改了 `desk.*`、`paseo.command/home` 后需要重跑。

默认模型为 `deepseek-v4.1-flash-1017`。desk、producer、solver、user、judge 五个角色可以分别选模型和 endpoint；solver 就是运行的模型，它的尝试就是导出的数据；desk 和 producer 用 Claude Code（或 Codex），自建线的 solver 和模拟用户只用模型和 endpoint，默认走 OpenAI 格式，这样轨迹带上推理内容。完整说明见 [configs](configs/README.md)。

## 使用：和总控对话

```mermaid
flowchart TD
    U([你]) -->|需求和材料| D[总控 desk<br/>Paseo 里的 Claude Code]
    W[(wiki 与项目库<br/>.trajevo/)] -.->|以前学到的和做出来的| D
    D -->|new / references / plan / start| S[监督进程<br/>按负载和份额派单]
    S --> B[build 派单<br/>读参考材料, 建方向的世界, 出父题]
    S --> V[derive 派单<br/>离线, 在通过的题上派生新题]
    S --> R[salvage 派单<br/>离线, 接力抢救已过参考解的半成品]
    S --> A[adopt 派单<br/>离线, 接入项目库里的种子题]
    B -->|trajevo submit| E{提交测评<br/>查重 · 评审 · 参考解 · 空操作 · 模型尝试 N 次}
    V -->|trajevo submit| E
    R -->|trajevo submit| E
    A -->|trajevo submit| E
    E -->|未通过: 报告和转写| B
    E -->|未通过: 报告和转写| V
    E -->|通过| P[(方向的题池)]
    P -->|父题| V
    P --> X[导出<br/>sft.jsonl · trajectories.jsonl · manifest.json]
    S -->|运行概况 每 30 分钟 · 事件| D
    D -->|load / plan / tell| S
    X -->|运行结束| W
```

打开 Paseo，在 `trajevo-desk` 项目里新建对话（`trajevo` 会打印并打开页面）。说清要什么数据、基于什么材料、要多少条，之后总控自主完成：

1. **理解需求**：先看 wiki（以前学到的）和项目库（以前做出来的，见下）；读你点名的材料（大批量时交给子 agent），看工作形态、交互方式、工具、判分方式和分布，把分析写进 `references/analysis.md`。不等全部分析完：想清楚一个方向就先开工，边生产边分析，再陆续加方向。
2. **建运行**（run，每个运行一个 `runs/<run>/` 目录）：`trajevo new` 记录需求和输入；用 task-texts skill 把原题写成查重文本（项目库里已有同一份材料的就直接用），`trajevo references` 冻结；`trajevo plan` 写入总目标 `target` 和方向：每个方向一段自由文本的 brief（读什么、做什么、练什么能力、注意什么）、它在总目标里的份额 `count`、可选的上限 `cap`（默认份额的两倍）和至少要出的父题数 `parents`，可选从项目库起步的 `world`（沿用以前的世界）、`seeds`（以前通过的题作为种子父题）和 `reuse`（以前通过的题或整个世界的题，原样让本运行的模型再做一遍，计入题数并导出）。
3. **生产**：`trajevo start` 启动监督进程（supervisor），按派单（assignment）调度出题会话。每个派单是一个新的会话（Claude Code 或 Codex 在宿主上以 CLI 进程运行，不经过 Paseo，记录在 `trajevo web` 上看），出一道题，最多提交 3 个被评分的版本；用完仍没通过时会话挂起、让出名额，由总控决定再给一版（同一个会话接着改）还是结束，总控没表态时差一点就过的自动再给一版、其余结束。总控和宿主的消息在它工作中途就能送达；同时运行的派单数由负载决定。
   - **build 派单**：和总控一样能读参考材料、能联网收集，负责建或扩展方向的世界（world：自建线是环境，Harbor 线是基础镜像加材料），写 `summary.md`（参考资料的形态摘要，宿主会对照原题检查），再出一道父题。每个方向同一时刻只有一个 build 派单：父题不够 `parents`（在总目标剩余超过 5% 且该方向还有派生余量时）、没有可派生的题，或派生饱和时派出。
   - **derive 派单**：第一道题通过就开始派生，和方向的下一个 build 并行，不等父题出齐；同一道题可以同时被几个派单拿去派生。选父题兼顾家族广度与深度（避免链式单传），且每个根父题家族下所有层级合计最多派生 `assignments.max_family_descendants`（默认 5）道题以保证多样性。离线工作（没有联网工具、不读参考材料），复制一道通过的题和它跑过的世界，做结构化增量改动变成更难或不同的新题；世界不能改。派单页直接带上父题文件、工具清单、紧凑动作摘要 `parent/solver-summary.md`、数据索引 `parent/world-index.md` 和已验证调用示例 `parent/tool-examples.md`。自建线使用 Claude Code 时，一个上下文尚轻的派生会话通过后可在同一冻结环境上直接热复用继续做下一道派生题（`assignments.tasks_per_session`，默认 2）。自建线的派生要说明加了哪种工具调用能力，页面上会列出还没有题用到的工具。
   - **salvage 派单**（抢救）：当先前的 `build`/`derive` 派单未通过结束，但其最后一版已过 `oracle`（且 `nop` 未过、查重干净）时，自动派出一个短周期（默认 60 分钟、2 次修订）的离线干净上下文会话定点修复并沿用原题名提交，减少半成品沉没损耗（`assignments.salvage_enabled`）。
   - **adopt 派单**：每个种子一个，离线把以前通过的题（连同它的环境）在本运行完整测评一次，只改测评要求改的地方；通过后作为父题供派生，不计入题数，也不导出。
   - **重用**（`reuse`）：不需要出题会话。监督进程把项目库里的题原样交上去，和别的题一样查重、评审、跑参考解和空操作，再由本运行的模型做 `attempts` 次；通过的计入题数、导出，也能当父题派生。评审不过或参考解不再通过的，说明这个条目在当前版本下不成立了。
   - **名额跟着产出走**：空位先给没达到份额的方向，再给还能多做的方向。连续几个派生没通过的方向算"饱和"：暂停派生，由 build 出新父题；连续几个 build 没通过的方向"暂停"，等总控处理。它们空出的名额自动给产出好的方向，直到总目标达成。
   出题会话自己决定交互形态、系统提示、工具、难度，`trajevo check` 自测，`trajevo submit` 提交，题通过后会话结束。
4. **测评**：每次提交先查原题（脚本硬性拒绝抄写；Harbor 题连同它用的基础镜像一起查），再查本运行和项目库里早先运行已通过的题（参考解相同或请求大部分重复的拒绝），然后由评审模型审题（默认开启；父题默认有三项会拒题："判分能从描述推出""检查到位""不是原题变体"；派生题去掉最后一项，其余只给反馈，包括"是否符合线别"；评审会看到最相近的几道原题），然后跑参考解、空操作和运行的模型（`attempts` 次，同时进行），报告带每次尝试的完整转写直接回给出题会话，出题会话据此改题，直到通过或提交次数用完。
5. **调整**：生产中每 30 分钟（`desk.review_minutes`）给总控推一份运行概况：各方向这段时间通过和被拒的数量与原因、饱和或暂停、排队等位置的派单数、等它决定的派单；机器的实测情况：空闲内存和 commit 余量（Windows 的内存提交额度，用完后新进程起不来）、出题会话实际占用的内存、CPU、占内存最多的其他程序、测评并发、各角色模型调用的成功数、未评分的提交。另外，新的父题、方向饱和、方向暂停、种子没能接入、派单受阻、运行结束也会单独推送。总控据此调并发（`trajevo load`，这是它的职责）、调份额或增删方向（`trajevo plan`）、指导方向（`trajevo tell`，在跑的派单立即收到，之后的派单都会读到）。你随时可以发话。
6. **沉淀**：运行结束时，宿主把它的原题文本、总控的分析、方向规划和结果、各方向的世界和通过的题加入项目库 `.trajevo/library/`；总控给条目写备注、把不该复用的退役（不删除）。下一次相似的需求就从这里起步；要完全重来，跟总控说一声即可。

总控只在删除、清理这类不可逆操作前问你。它和 build 派单都没有工具限制（derive 和 adopt 派单没有联网工具），但约定不读配置里的 key、不改运行的判分结果、不直接操作别的 Docker 容器或 Paseo 会话；判分结果另有哈希链账本校验（见下）。

`trajevo web` 打开只读进度页（默认 http://127.0.0.1:8787）：
- **总览**：通过题数和总目标（附已导出的轨迹数）、在跑派单和负载、速度（近 2 小时、全程平均和按近期速度估计的剩余时间）、运行耗时；每个方向的份额、上限、父题、在跑、被拒和饱和/暂停；产出细节（方向 → 环境版本 → 题目 → 轨迹概览，以及各项指标的中位、均值、p90、峰值和分布直方图）；最新一份运行概况。
- **题目与会话**：按方向的题目树，派生题挂在它的父题下面，顶部固定筛选栏支持"只看运行中的""只看通过的""隐藏已取消"（默认勾选）；选一道题看它每个版本的结果和被拒原因、出题会话记录（含热复用宿主会话）和消息往来。
- **训练数据与文件**：导出的训练数据（`sft.jsonl`、`trajectories.jsonl` 等，每个附说明），以及整个运行目录的浏览，每个目录注明放的是什么、属于哪一类（参考、导出依据、日志；`private/` 不展示）。
- **监督进程日志**：每个派单何时启动、从哪道题派生、何时结束及原因，等总控决定的派单，调度和导出的错误；可以只看出错和警告。

## 命令

总控和出题会话都用命令行（`trajevo --help`）：

```bash
trajevo new <run> --prompt "<request>" --input <path> ...
trajevo references <run> --texts runs/<run>/references/texts --reason "<what they are>"   # 或 --none --reason "<why there are none>"
trajevo plan <run> plan.json                 # {"target", "directions": [{"id", "title", "brief", "count", "cap", "parents", "world", "seeds", "reuse"}]}，运行中也可以改
trajevo start <run>                          # 启动或继续
trajevo status [<run>]                       # 总目标、方向进度、饱和、工具覆盖、排队、会话、近期结果、机器负载、各角色用量
trajevo events                               # 本对话未读的事件
trajevo tell <run> <direction|assignment> "<message>"   # 运行已停时会把它唤醒；对等待决定的派单是再给一版
trajevo end <run> <assignment> --reason "<reason>" [--drop-parent]   # 结束一个派单；加 --drop-parent 时以后也不再从它的父题派生
trajevo load <run> --producers N --trials N --harbor N
trajevo submit tasks/<name>                  # 出题会话：测评并打印完整报告
trajevo check tasks/<name> [--replay-only|--ablate]   # 不计分自测（默认快跑 replay+nop，--ablate 并发消融）；--environment environment 跑环境自测
trajevo claim "<what it is about>" / trajevo claim --check "<idea>" / trajevo note "<what you learned>"   # 登记题目 / 查重已有登记 / 留经验
trajevo base build                           # build 派单：把方向的 base/ 构建成本运行的 Harbor 基础镜像
trajevo done "<reason>" / trajevo blocked "<question>"
trajevo stop <run> / trajevo fork <run> <new>
trajevo archive <run>                        # 压缩已结束派单的会话事件流、删掉会话 home 和环境；运行结束后整份归档
trajevo merge <name> <run> <run> ...         # 几个运行的导出合成一份数据集，在 exports/<name>/，跨运行重复的题剔除
trajevo wiki show | trajevo wiki lesson <slug> --statement "..."
trajevo library [list|show <id>|add <run>|add-world <dir> <name>|note <id> "<note>"|retire <id> "<reason>"]   # 项目库
```

一个运行同时只能由一个监督进程处理；同时生产的运行数由 `paseo.max_runs` 限制。改模型或 endpoint 要 `fork` 新运行；并发、时长、预算这类限额可以随时改。

## 测评：隔离、留存与续评

- **自建线**：每个运行一个常驻测评容器（运行时镜像）。每个试次通过 `docker exec` 进容器，用独立的用户和目录运行，环境副本和种子数据经 tar 传入，runner 调模型用的网关令牌（按角色和记录 ID 签发，不是上游 key）只经标准输入交给 runner，环境自己的进程拿不到；模型做完之后才把 `tests/` 放进去，由另一个用户运行验证器。并发由 `trajevo load --trials` 控制。
- **Harbor 线**：每个任务照 Harbor 的方式起自己的容器，`harbor lint` 有发现即拒，并发由 `--harbor` 控制。
- 每个阶段（评审、参考解、空操作、模型的每次尝试）的结果单独落盘，评出结论的不再重跑：同一快照再提交直接返回已有结论，没评出来的阶段从断点继续，已经跑完的尝试只重做验证。服务出错自动退避重试，仍失败则报告"未评分"，原样再提交即可续上。
- 每个结论写入运行的 `evidence/ledger.jsonl` 哈希链；计数和 `status` 校验链，用到某个结论时核对它的文件，运行结束时的最终导出逐个核对全部文件，被改过的结论不导出。

## 输出

运行目录按用途分开（每个目录谁写、谁读、导出用不用、能否分享，见 [docs/internals.md](docs/internals.md) 第 2 节）：

```text
runs/<run>/
  run.json        运行状态：格式、请求、配置、派单、会话
  plan/           总控的规划：directions.json（方向和份额）、target.json（总目标）、load.json（并发）
  references/     【参考】原题查重文本 texts/、scope.json、总控的分析 analysis.md
  shared/         【参考】build 派单收集的 materials/（附 sources.md）和可复用的 components/
  work/           【参考】<direction>/ 方向的世界 environment/（自建线）或 base/（Harbor 线）、summary.md、notes.md、
                  claims.md、guidance.md；<direction>/<assignment>/ 派单工作区：assignment.md、CLAUDE.md、tasks/，
                  派生的还有 environment/（副本）和 parent/，接入种子的有 environment/（它自己的）和 earlier/
  evidence/       【导出依据，写入后不改】tasks/、environments/、bases/ 冻结快照；submissions/ 结论；
                  evaluations/ 各阶段证据、报告和 solver 转写；model-calls/ solver、模拟用户和评审的模型调用；
                  ledger.jsonl 结论哈希链
  export/         sft.jsonl、trajectories.jsonl、rollouts.jsonl、tasks/、environments/、bases/（只含用到的）、summary.json、
                  manifest.json（最后写：版本、运行格式、配置指纹、harness 与运行时镜像、每个文件的大小和哈希；没有它说明导出还没写完）
  logs/           【日志】supervisor.log、events.jsonl（推给总控的事件）、threads/（发给会话的消息）、sessions/（会话事件流）、
                  model-calls/（出题会话的模型调用）、jobs/（测评和 Harbor 作业日志）、failed-trials/、builds/、checks/、usage.json
  private/        网关令牌和配置、会话 home 和环境、进程记录、槽位、锁；禁止分享
```

`sft.jsonl` 每行是 `messages`（OpenAI 格式，上游返回推理时 assistant 消息带 `reasoning_content`）和 `tools`，`meta` 记录方向、线别、环境、工具调用数、各类文本的长度（`sizes`）、能判断时含出错工具调用的回合（`failed_call_turns`，供训练时不计 loss），以及这道题让模型用的推理力度（`reasoning_effort`，由出题方在 `task.json` 里按工作需要选，null 是模型默认）。每道题由运行的模型（`roles.solver`）尝试 `attempts` 次，每次通过的尝试都是一条记录（同一道题的几条各自独立，训练时可相应减少 epoch）；它的通过率（`pass_rate`）就是这道题的难度，`counted` 记这道题是否计入份额（`difficulty` 设置了门槛时，太容易的题照样导出但不计入）。一道题只按最新通过的版本计入；种子不导出（它属于做出它的那次运行）。导出目录只保留记录用到的任务和环境。训练上下文来自网关记录，不凭空补写。

项目库在项目根目录的 `.trajevo/library/`：`references/<sha16>/`（原题文本、各次分析 `analyses/`、规划与结果 `plans/`）、`worlds/<run>--<direction>/`（世界的环境或基础镜像，加 summary.md、notes.md）、`tasks/<revision>/`（通过的题、报告和转写）、`environments/`、`bases/`。每个条目的 `item.json` 记录来源运行、TrajEvo 版本和项目库格式；格式不同的条目不能用。

版本号从 1.0.0 起按 [CHANGELOG](CHANGELOG.md) 开头的规则编号；运行格式和项目库格式另有编号，格式不同的运行和项目库条目不能用，见 [docs/internals.md](docs/internals.md) 第 14 节。

## 开发

```bash
uv sync --extra dev
uv run python -m pytest -q
```

`examples/` 有两条线的完整示例题（自建线的环境和两道题、三道 Harbor 题），可以用 `trajevo check` 试跑，见 `examples/README.md`。

Harbor 任务技能的上游出处与许可证位于 `src/trajevo/resources/skills/`；算子判分脚本的位于 `src/trajevo/resources/kernel/eval/`（原样保留，未修改）。
